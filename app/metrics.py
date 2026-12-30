"""Process-local Prometheus metrics and webhook alerts.

`/metrics` is scraped with the same bearer as the dashboard. Counters reset
when the process starts. A webhook is off until ``AI_MEMORY_ALERT_WEBHOOK_URL``
is set; the scrape endpoint does not need it.

Alerts are ``search_slow``, ``abstain_rate``, ``queue_backlog``,
``backup_failure``, ``qdrant_snapshot_failure``, ``rerank_timeout``,
``graph_circuit``, and ``eval_regression``. Each name waits out
``AI_MEMORY_ALERT_COOLDOWN_S`` (default 900) before it can fire again.
The body is a JSON envelope with no memory text. A secret adds
``X-AI-Memory-Signature: sha256=<HMAC-SHA256>``, same as the audit webhook.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.url_display import display_url

logger = logging.getLogger("ai-memory-mcp")

_BUCKETS = ("0.05", "0.1", "0.25", "0.5", "1", "2.5", "5", "10")
_RESULTS = ("ok", "abstain", "error")
_WINDOW = 50
_CHECK_S = 30.0

_lock = threading.Lock()
_bucket_counts = [0] * len(_BUCKETS)
_duration_sum = 0.0
_duration_count = 0
_results = {name: 0 for name in _RESULTS}
_backup_failures = 0
_qdrant_snapshot_failures = 0
_abstain_window: deque[int] = deque(maxlen=_WINDOW)
_onnx_requests: dict[tuple[str, str, tuple[tuple[str, str], ...]], int] = {}
_onnx_duration: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = {}
_onnx_flagged: dict[tuple[str, str], int] = {}
_brief_requests: dict[str, int] = {}
_brief_duration = [0.0, 0.0]
_brief_cache: dict[str, int] = {"hit": 0, "miss": 0}
_brief_items = 0
_small_llm_requests: dict[tuple[str, str], int] = {}
_small_llm_fallbacks: dict[str, int] = {}
_llm_requests: dict[tuple[str, str], int] = {}
_llm_duration: dict[str, list[float]] = {}
_llm_tokens: dict[tuple[str, str], int] = {}
_llm_fallbacks: dict[tuple[str, str], int] = {}
_eval_regressions: dict[str, int] = {}

_alerter: _Alerter | None = None


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s is not an integer; using %s", name, default)
        return default
    if value < low or value > high:
        logger.warning("%s=%s is outside %s-%s; using %s", name, value, low, high, default)
        return default
    return value


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s is not a number; using %s", name, default)
        return default
    if value < low or value > high:
        logger.warning("%s=%s is outside %s-%s; using %s", name, value, low, high, default)
        return default
    return value


class _Alerter:
    """Posts one JSON alert per firing, from a single daemon thread."""

    def __init__(
        self,
        url: str,
        *,
        secret: str,
        search_ms: int,
        abstain_min: int,
        abstain_ratio: float,
        queue_depth: int,
        cooldown: float,
    ) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"AI_MEMORY_ALERT_WEBHOOK_URL must be an http(s) URL: {url!r}")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            logger.warning("alert webhook uses plain HTTP; use HTTPS off-host")
        self.display_url = display_url(url)
        self._url = url
        self._secret = secret.encode("utf-8")
        self.search_ms = search_ms
        self.abstain_min = abstain_min
        self.abstain_ratio = abstain_ratio
        self.queue_depth = queue_depth
        self._cooldown = cooldown
        self._next: dict[str, float] = {}
        self._seen_circuit: dict[str, bool] = {}
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ai-memory-alerts", daemon=True)
        self._thread.start()

    def reconfigure(
        self,
        url: str,
        *,
        secret: str,
        search_ms: int,
        abstain_min: int,
        abstain_ratio: float,
        queue_depth: int,
        cooldown: float,
    ) -> None:
        """Apply a saved alert profile. An empty URL stops new posts; the thread stays."""
        if url:
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"AI_MEMORY_ALERT_WEBHOOK_URL must be an http(s) URL: {url!r}")
            if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                logger.warning("alert webhook uses plain HTTP; use HTTPS off-host")
            self.display_url = display_url(url)
            self._url = url
        else:
            self.display_url = ""
            self._url = ""
        self._secret = secret.encode("utf-8")
        self.search_ms = search_ms
        self.abstain_min = abstain_min
        self.abstain_ratio = abstain_ratio
        self.queue_depth = queue_depth
        self._cooldown = cooldown

    def _allow(self, name: str) -> bool:
        now = time.monotonic()
        with _lock:
            if now < self._next.get(name, 0.0):
                return False
            self._next[name] = now + self._cooldown
            return True

    def submit(self, name: str, **fields: Any) -> None:
        # Empty string means the page turned the webhook off. A missing attribute
        # is an alerter built without __init__ (tests call submit directly).
        if getattr(self, "_url", None) == "":
            return
        if not self._allow(name):
            return
        payload = {
            "type": "alert",
            "name": name.split(":", 1)[0],
            "sent_at": datetime.now(UTC).isoformat(timespec="seconds"),
            **fields,
        }
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            logger.warning("alert webhook queue full; dropped %s", name)

    def consider_search(
        self,
        elapsed_ms: float,
        *,
        abstain_ratio: float | None,
        samples: int,
    ) -> None:
        if elapsed_ms >= self.search_ms:
            self.submit(
                "search_slow",
                severity="warning",
                value=round(elapsed_ms, 1),
                threshold=self.search_ms,
            )
        if (
            abstain_ratio is not None
            and samples >= self.abstain_min
            and abstain_ratio >= self.abstain_ratio
        ):
            self.submit(
                "abstain_rate",
                severity="warning",
                value=round(abstain_ratio, 3),
                threshold=self.abstain_ratio,
                samples=samples,
            )

    def consider_gauges(self, gauges: Mapping[str, float]) -> None:
        for queue_name in ("distill", "review", "graphiti"):
            depth = gauges.get(queue_name)
            if depth is not None and depth >= self.queue_depth:
                self.submit(
                    f"queue_backlog:{queue_name}",
                    severity="warning",
                    queue=queue_name,
                    value=depth,
                    threshold=self.queue_depth,
                )
        for graph_name in ("graphiti", "projection"):
            open_now = gauges.get(f"{graph_name}_circuit", 0.0) >= 1.0
            was = self._seen_circuit.get(graph_name)
            self._seen_circuit[graph_name] = open_now
            if open_now and was is not True:
                self.submit(
                    f"graph_circuit:{graph_name}",
                    severity="critical",
                    graph=graph_name,
                    value=1,
                )

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=_CHECK_S)
            except queue.Empty:
                item = None
            if item is None and self._stop.is_set():
                return
            if item is not None:
                self._post(item)
            try:
                self.consider_gauges(collect_gauges())
            except Exception:
                logger.warning("alert gauge check failed", exc_info=True)

    def _post(self, payload: Mapping[str, Any]) -> None:
        if not getattr(self, "_url", None):
            return
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "ai-memory-alert/1"}
        if self._secret:
            signature = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
            headers["X-AI-Memory-Signature"] = f"sha256={signature}"
        for attempt in range(1, 4):
            request = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
            try:
                # nosemgrep
                with urllib.request.urlopen(request, timeout=5.0) as response:
                    response.read(256)
                    status = int(response.status or 0)
            except urllib.error.HTTPError as error:
                status = int(error.code)
            except Exception:
                status = 0
            if 200 <= status < 300:
                return
            if 400 <= status < 500 and status not in {408, 429}:
                logger.warning("alert webhook rejected %s status=%s", payload.get("name"), status)
                return
            if attempt >= 3:
                logger.warning(
                    "alert webhook delivery failed name=%s status=%s",
                    payload.get("name"),
                    status,
                )
                return
            if self._stop.wait(float(attempt)):
                return


def _alert_settings() -> tuple[str, str, dict[str, Any]]:
    url = os.getenv("AI_MEMORY_ALERT_WEBHOOK_URL", "").strip()
    secret = os.getenv("AI_MEMORY_ALERT_WEBHOOK_SECRET", "").strip()
    settings = {
        "search_ms": _env_int("AI_MEMORY_ALERT_SEARCH_MS", 5000, low=1, high=600_000),
        "abstain_min": _env_int("AI_MEMORY_ALERT_ABSTAIN_MIN", 20, low=1, high=_WINDOW),
        "abstain_ratio": _env_float("AI_MEMORY_ALERT_ABSTAIN_RATIO", 0.5, low=0.0, high=1.0),
        "queue_depth": _env_int("AI_MEMORY_ALERT_QUEUE_DEPTH", 100, low=1, high=1_000_000),
        "cooldown": float(_env_int("AI_MEMORY_ALERT_COOLDOWN_S", 900, low=0, high=86_400)),
    }
    return url, secret, settings


def start() -> str:
    """Start the alert thread when a webhook URL is configured. Empty means off."""
    global _alerter
    url, secret, settings = _alert_settings()
    if not url or _alerter is not None:
        return _alerter.display_url if _alerter is not None else ""
    try:
        _alerter = _Alerter(url, secret=secret, **settings)
    except ValueError:
        logger.warning("alert webhook disabled", exc_info=True)
        return ""
    return _alerter.display_url


def reload() -> str:
    """Apply the alert profile now. Starts the thread on the first URL, or stops posting."""
    global _alerter
    url, secret, settings = _alert_settings()
    if _alerter is None:
        if not url:
            return ""
        _alerter = _Alerter(url, secret=secret, **settings)
        return _alerter.display_url
    _alerter.reconfigure(url, secret=secret, **settings)
    return _alerter.display_url


def record_search(elapsed_ms: float, *, note: str, ok: bool) -> None:
    """Count one memory_search. Abstain is ``note=no_relevant_match`` on success."""
    seconds = max(0.0, float(elapsed_ms)) / 1000.0
    if not ok:
        result = "error"
    elif note == "no_relevant_match":
        result = "abstain"
    else:
        result = "ok"
    ratio: float | None = None
    samples = 0
    with _lock:
        global _duration_sum, _duration_count
        _duration_sum += seconds
        _duration_count += 1
        for index, edge in enumerate(_BUCKETS):
            if seconds <= float(edge):
                _bucket_counts[index] += 1
        _results[result] += 1
        if ok:
            _abstain_window.append(1 if result == "abstain" else 0)
            samples = len(_abstain_window)
            ratio = sum(_abstain_window) / samples
    alerter = _alerter
    if alerter is not None:
        alerter.consider_search(elapsed_ms, abstain_ratio=ratio, samples=samples)


def record_backup_failure() -> None:
    with _lock:
        global _backup_failures
        _backup_failures += 1
    alerter = _alerter
    if alerter is not None:
        alerter.submit("backup_failure", severity="critical", value=1)


def record_qdrant_snapshot_failure() -> None:
    with _lock:
        global _qdrant_snapshot_failures
        _qdrant_snapshot_failures += 1
    alerter = _alerter
    if alerter is not None:
        alerter.submit("qdrant_snapshot_failure", severity="critical", value=1)


def record_onnx(
    kind: str,
    outcome: str,
    elapsed_ms: float,
    *,
    tags: Mapping[str, str] | None = None,
) -> None:
    """Count one local ONNX call and its latency; labels stay bounded."""
    clean_tags = tuple(
        sorted(
            (str(key)[:32], str(value)[:32]) for key, value in (tags or {}).items() if str(value)
        )
    )
    seconds = max(0.0, float(elapsed_ms)) / 1000.0
    with _lock:
        request_key = (str(kind)[:32], str(outcome)[:32], clean_tags)
        _onnx_requests[request_key] = _onnx_requests.get(request_key, 0) + 1
        duration_key = (str(kind)[:32], clean_tags)
        bucket = _onnx_duration.setdefault(duration_key, [0.0, 0.0])
        bucket[0] += seconds
        bucket[1] += 1
    if str(kind) == "rerank" and str(outcome) == "timeout":
        alerter = _alerter
        if alerter is not None:
            alerter.submit(
                "rerank_timeout", severity="warning", value=round(max(0.0, float(elapsed_ms)), 1)
            )


def record_onnx_flagged(stage: str, risk: str) -> None:
    """Count an injected-risk mark by stage and risk level."""
    key = (str(stage)[:32], str(risk)[:32])
    with _lock:
        _onnx_flagged[key] = _onnx_flagged.get(key, 0) + 1


def record_brief_compress(outcome: str, elapsed_ms: float) -> None:
    """Count one brief compression call and its latency."""
    key = str(outcome)[:32]
    seconds = max(0.0, float(elapsed_ms)) / 1000.0
    with _lock:
        _brief_requests[key] = _brief_requests.get(key, 0) + 1
        _brief_duration[0] += seconds
        _brief_duration[1] += 1


def record_brief_compress_cache(hit: bool) -> None:
    key = "hit" if hit else "miss"
    with _lock:
        _brief_cache[key] = _brief_cache.get(key, 0) + 1


def record_brief_compressed_items(count: int) -> None:
    global _brief_items
    with _lock:
        _brief_items += max(0, int(count))


def record_small_llm(task: str, outcome: str) -> None:
    key = (str(task)[:32], str(outcome)[:32])
    with _lock:
        _small_llm_requests[key] = _small_llm_requests.get(key, 0) + 1


def record_small_llm_fallback(task: str) -> None:
    key = str(task)[:32]
    with _lock:
        _small_llm_fallbacks[key] = _small_llm_fallbacks.get(key, 0) + 1


def record_llm_request(task: str, outcome: str, elapsed_ms: float) -> None:
    """Count one non-small-model background LLM call and its latency."""
    task_key = str(task or "unknown")[:32]
    outcome_key = str(outcome or "error")[:32]
    seconds = max(0.0, float(elapsed_ms)) / 1000.0
    with _lock:
        key = (task_key, outcome_key)
        _llm_requests[key] = _llm_requests.get(key, 0) + 1
        bucket = _llm_duration.setdefault(task_key, [0.0, 0.0])
        bucket[0] += seconds
        bucket[1] += 1


def record_llm_tokens(
    task: str,
    *,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
) -> None:
    """Add token usage when the provider returns it."""
    task_key = str(task or "unknown")[:32]
    with _lock:
        for name, value in (
            ("prompt", int(prompt_tokens or 0)),
            ("completion", int(completion_tokens or 0)),
            ("total", int(total_tokens or 0)),
        ):
            if value > 0:
                key = (task_key, name)
                _llm_tokens[key] = _llm_tokens.get(key, 0) + value


def record_llm_fallback(task: str, reason: str = "small_llm") -> None:
    key = (str(task or "unknown")[:32], str(reason or "fallback")[:32])
    with _lock:
        _llm_fallbacks[key] = _llm_fallbacks.get(key, 0) + 1


def record_eval_regression(kind: str, issues: list[dict[str, Any]]) -> None:
    """Count an evaluation regression and forward it to the existing alert webhook."""
    name = str(kind or "eval")[:32]
    with _lock:
        _eval_regressions[name] = _eval_regressions.get(name, 0) + 1
    alerter = _alerter
    if alerter is None or not issues:
        return
    safe = [
        {
            key: issue.get(key)
            for key in ("kind", "metric", "previous", "current", "delta", "threshold")
            if key in issue
        }
        for issue in issues[:10]
        if isinstance(issue, dict)
    ]
    alerter.submit(
        f"eval_regression:{name}",
        severity="warning",
        evaluation=name,
        count=len(issues),
        issues=safe,
    )


def llm_snapshot() -> dict[str, Any]:
    """Current non-small-model LLM counters for memory_health."""
    with _lock:
        requests_raw = dict(_llm_requests)
        duration_raw = {key: list(value) for key, value in _llm_duration.items()}
        tokens_raw = dict(_llm_tokens)
        fallbacks_raw = dict(_llm_fallbacks)
    requests: dict[str, dict[str, int]] = {}
    for (task, outcome), count in requests_raw.items():
        requests.setdefault(task, {})[outcome] = count
    duration: dict[str, dict[str, float]] = {}
    for task, (seconds_sum, seconds_count) in duration_raw.items():
        duration[task] = {
            "count": int(seconds_count),
            "total_ms": round(seconds_sum * 1000.0, 1),
            "avg_ms": round(seconds_sum * 1000.0 / seconds_count, 1) if seconds_count else 0.0,
        }
    tokens: dict[str, dict[str, int]] = {}
    for (task, kind), count in tokens_raw.items():
        tokens.setdefault(task, {})[kind] = count
    fallbacks: dict[str, dict[str, int]] = {}
    for (task, reason), count in fallbacks_raw.items():
        fallbacks.setdefault(task, {})[reason] = count
    return {
        "requests": requests,
        "duration_ms": duration,
        "tokens": tokens,
        "fallbacks": fallbacks,
    }


def collect_gauges() -> dict[str, float]:
    """Queue depths and breaker flags. A missing number is omitted, not zero."""
    gauges: dict[str, float] = {}
    try:
        from app import ai_memory_background as bg
        from app import ai_memory_runtime as rt
        from app import graph_circuit, review_queue
    except Exception:
        logger.debug("metrics gauge imports failed", exc_info=True)
        return gauges
    try:
        depth = rt._DISTILL_QUEUE.depth()
        if isinstance(depth, int):
            gauges["distill"] = float(depth)
    except Exception:
        logger.debug("distill depth unavailable", exc_info=True)
    try:
        pending = review_queue.pending_count(rt.BACKUP_HISTORY_DB)
        if isinstance(pending, int):
            gauges["review"] = float(pending)
    except Exception:
        logger.debug("review depth unavailable", exc_info=True)
    try:
        health = bg.graphiti_queue_health()
        depth = health.get("depth")
        if isinstance(depth, int):
            gauges["graphiti"] = float(depth)
    except Exception:
        logger.debug("graphiti depth unavailable", exc_info=True)
    try:
        gauges["graphiti_circuit"] = 1.0 if graph_circuit.graphiti_open() else 0.0
    except Exception:
        gauges["graphiti_circuit"] = 0.0
    try:
        gauges["projection_circuit"] = 1.0 if rt.GRAPH.circuit_open() else 0.0
    except Exception:
        gauges["projection_circuit"] = 0.0
    try:
        snapshot = bg._qdrant_snapshot_health()
        age_hours = snapshot.get("qdrant_snapshot_age_hours")
        if isinstance(age_hours, (int, float)):
            gauges["qdrant_snapshot_age_seconds"] = float(age_hours) * 3600.0
        gauges["qdrant_snapshot_overdue"] = 1.0 if snapshot.get("qdrant_snapshot_overdue") else 0.0
    except Exception:
        logger.debug("qdrant snapshot gauge unavailable", exc_info=True)
    return gauges


def _line(name: str, value: float, labels: str = "") -> str:
    rendered = f"{value:.6f}".rstrip("0").rstrip(".")
    if rendered in {"", "-"}:
        rendered = "0"
    return f"{name}{labels} {rendered}\n"


def _labels(pairs: list[tuple[str, str]]) -> str:
    if not pairs:
        return ""
    rendered = ",".join(
        f'{key}="{value.replace("\\", "\\\\").replace(chr(34), "\\" + chr(34))}"'
        for key, value in pairs
    )
    return "{" + rendered + "}"


def render() -> str:
    """Prometheus text exposition, version 0.0.4."""
    gauges = collect_gauges()
    with _lock:
        buckets = list(_bucket_counts)
        duration_sum = _duration_sum
        duration_count = _duration_count
        results = dict(_results)
        backup_failures = _backup_failures
        snapshot_failures = _qdrant_snapshot_failures
        onnx_requests = dict(_onnx_requests)
        onnx_duration = {key: list(value) for key, value in _onnx_duration.items()}
        onnx_flagged = dict(_onnx_flagged)
        brief_requests = dict(_brief_requests)
        brief_duration = list(_brief_duration)
        brief_cache = dict(_brief_cache)
        brief_items = _brief_items
        small_llm_requests = dict(_small_llm_requests)
        small_llm_fallbacks = dict(_small_llm_fallbacks)
        llm_requests = dict(_llm_requests)
        llm_duration = {key: list(value) for key, value in _llm_duration.items()}
        llm_tokens = dict(_llm_tokens)
        llm_fallbacks = dict(_llm_fallbacks)
        eval_regressions = dict(_eval_regressions)
    lines = [
        "# HELP ai_memory_search_duration_seconds memory_search latency.",
        "# TYPE ai_memory_search_duration_seconds histogram",
    ]
    for edge, count in zip(_BUCKETS, buckets, strict=True):
        lines.append(
            _line(
                "ai_memory_search_duration_seconds_bucket",
                count,
                f'{{le="{edge}"}}',
            ).rstrip("\n")
        )
    lines.append(
        _line("ai_memory_search_duration_seconds_bucket", duration_count, '{le="+Inf"}').rstrip(
            "\n"
        )
    )
    lines.append(_line("ai_memory_search_duration_seconds_sum", duration_sum).rstrip("\n"))
    lines.append(_line("ai_memory_search_duration_seconds_count", duration_count).rstrip("\n"))
    lines.append("# HELP ai_memory_search_requests_total memory_search calls by result.")
    lines.append("# TYPE ai_memory_search_requests_total counter")
    for name in _RESULTS:
        lines.append(
            _line("ai_memory_search_requests_total", results[name], f'{{result="{name}"}}').rstrip(
                "\n"
            )
        )
    lines.append("# HELP ai_memory_queue_depth Items waiting in a named queue.")
    lines.append("# TYPE ai_memory_queue_depth gauge")
    for name in ("distill", "review", "graphiti"):
        if name in gauges:
            lines.append(
                _line("ai_memory_queue_depth", gauges[name], f'{{queue="{name}"}}').rstrip("\n")
            )
    lines.append("# HELP ai_memory_backup_failures_total Backups that did not succeed.")
    lines.append("# TYPE ai_memory_backup_failures_total counter")
    lines.append(_line("ai_memory_backup_failures_total", backup_failures).rstrip("\n"))
    lines.append("# HELP ai_memory_qdrant_snapshot_failures_total Failed snapshot jobs.")
    lines.append("# TYPE ai_memory_qdrant_snapshot_failures_total counter")
    lines.append(
        _line("ai_memory_qdrant_snapshot_failures_total", snapshot_failures).rstrip("\n")
    )
    lines.append("# HELP ai_memory_qdrant_snapshot_overdue 1 while latest snapshot is overdue.")
    lines.append("# TYPE ai_memory_qdrant_snapshot_overdue gauge")
    overdue = gauges.get("qdrant_snapshot_overdue", 0.0)
    lines.append(_line("ai_memory_qdrant_snapshot_overdue", overdue).rstrip("\n"))
    age_seconds = gauges.get("qdrant_snapshot_age_seconds")
    if isinstance(age_seconds, float):
        lines.append("# HELP ai_memory_qdrant_snapshot_age_seconds Seconds since last snapshot.")
        lines.append("# TYPE ai_memory_qdrant_snapshot_age_seconds gauge")
        lines.append(_line("ai_memory_qdrant_snapshot_age_seconds", age_seconds).rstrip("\n"))
    lines.append("# HELP ai_memory_graph_circuit_open 1 while a graph breaker window is open.")
    lines.append("# TYPE ai_memory_graph_circuit_open gauge")
    lines.append(
        _line(
            "ai_memory_graph_circuit_open",
            gauges.get("graphiti_circuit", 0.0),
            '{graph="graphiti"}',
        ).rstrip("\n")
    )
    lines.append(
        _line(
            "ai_memory_graph_circuit_open",
            gauges.get("projection_circuit", 0.0),
            '{graph="projection"}',
        ).rstrip("\n")
    )
    lines.append("# HELP ai_memory_onnx_requests_total Local ONNX calls by kind and outcome.")
    lines.append("# TYPE ai_memory_onnx_requests_total counter")
    for (kind, outcome, tags), count in sorted(onnx_requests.items()):
        lines.append(
            _line(
                "ai_memory_onnx_requests_total",
                count,
                _labels([("kind", kind), ("outcome", outcome), *tags]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_onnx_duration_seconds Local ONNX call latency.")
    lines.append("# TYPE ai_memory_onnx_duration_seconds summary")
    for (kind, tags), (seconds_sum, seconds_count) in sorted(onnx_duration.items()):
        labels = _labels([("kind", kind), *tags])
        lines.append(_line("ai_memory_onnx_duration_seconds_sum", seconds_sum, labels).rstrip("\n"))
        lines.append(
            _line("ai_memory_onnx_duration_seconds_count", seconds_count, labels).rstrip("\n")
        )
    lines.append("# HELP ai_memory_injection_flagged_total Injection marks by stage and risk.")
    lines.append("# TYPE ai_memory_injection_flagged_total counter")
    for (stage, risk), count in sorted(onnx_flagged.items()):
        lines.append(
            _line(
                "ai_memory_injection_flagged_total",
                count,
                _labels([("stage", stage), ("risk", risk)]),
            ).rstrip("\n")
        )
    lines.append(
        "# HELP ai_memory_brief_compress_requests_total Brief compression calls by outcome."
    )
    lines.append("# TYPE ai_memory_brief_compress_requests_total counter")
    for outcome, count in sorted(brief_requests.items()):
        lines.append(
            _line(
                "ai_memory_brief_compress_requests_total",
                count,
                _labels([("outcome", outcome)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_brief_compress_duration_seconds Brief compression latency.")
    lines.append("# TYPE ai_memory_brief_compress_duration_seconds summary")
    lines.append(
        _line("ai_memory_brief_compress_duration_seconds_sum", brief_duration[0]).rstrip("\n")
    )
    lines.append(
        _line("ai_memory_brief_compress_duration_seconds_count", brief_duration[1]).rstrip("\n")
    )
    lines.append("# HELP ai_memory_brief_compress_cache_total Brief compression cache lookups.")
    lines.append("# TYPE ai_memory_brief_compress_cache_total counter")
    for result, count in sorted(brief_cache.items()):
        lines.append(
            _line(
                "ai_memory_brief_compress_cache_total",
                count,
                _labels([("result", result)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_brief_compressed_items_total Brief items actually shortened.")
    lines.append("# TYPE ai_memory_brief_compressed_items_total counter")
    lines.append(_line("ai_memory_brief_compressed_items_total", brief_items).rstrip("\n"))
    lines.append("# HELP ai_memory_small_llm_requests_total Local small-model attempts.")
    lines.append("# TYPE ai_memory_small_llm_requests_total counter")
    for (task, outcome), count in sorted(small_llm_requests.items()):
        lines.append(
            _line(
                "ai_memory_small_llm_requests_total",
                count,
                _labels([("task", task), ("outcome", outcome)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_small_llm_fallbacks_total Small-model calls that fell back.")
    lines.append("# TYPE ai_memory_small_llm_fallbacks_total counter")
    for task, count in sorted(small_llm_fallbacks.items()):
        lines.append(
            _line(
                "ai_memory_small_llm_fallbacks_total",
                count,
                _labels([("task", task)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_llm_requests_total Background LLM calls by task and outcome.")
    lines.append("# TYPE ai_memory_llm_requests_total counter")
    for (task, outcome), count in sorted(llm_requests.items()):
        lines.append(
            _line(
                "ai_memory_llm_requests_total",
                count,
                _labels([("task", task), ("outcome", outcome)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_llm_duration_seconds Background LLM call latency.")
    lines.append("# TYPE ai_memory_llm_duration_seconds summary")
    for task, (seconds_sum, seconds_count) in sorted(llm_duration.items()):
        labels = _labels([("task", task)])
        lines.append(_line("ai_memory_llm_duration_seconds_sum", seconds_sum, labels).rstrip("\n"))
        lines.append(
            _line("ai_memory_llm_duration_seconds_count", seconds_count, labels).rstrip("\n")
        )
    lines.append("# HELP ai_memory_llm_tokens_total Reported LLM token counts by task and kind.")
    lines.append("# TYPE ai_memory_llm_tokens_total counter")
    for (task, kind), count in sorted(llm_tokens.items()):
        lines.append(
            _line(
                "ai_memory_llm_tokens_total",
                count,
                _labels([("task", task), ("kind", kind)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_llm_fallbacks_total Background LLM fallback events.")
    lines.append("# TYPE ai_memory_llm_fallbacks_total counter")
    for (task, reason), count in sorted(llm_fallbacks.items()):
        lines.append(
            _line(
                "ai_memory_llm_fallbacks_total",
                count,
                _labels([("task", task), ("reason", reason)]),
            ).rstrip("\n")
        )
    lines.append("# HELP ai_memory_eval_regressions_total Evaluation regressions detected.")
    lines.append("# TYPE ai_memory_eval_regressions_total counter")
    for evaluation, count in sorted(eval_regressions.items()):
        lines.append(
            _line(
                "ai_memory_eval_regressions_total",
                count,
                _labels([("eval", evaluation)]),
            ).rstrip("\n")
        )
    return "\n".join(lines) + "\n"
