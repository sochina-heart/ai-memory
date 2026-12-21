"""One retrieval sweep at local 2026-12-12 22:12, then open the review gate.

The questions are the same sixty strings as the synthetic protocol. Gold ids
are not in the live collection, so this sweep does not invent recall, top1, or
an abstention rate. It records how long hybrid search took and how many tokens
the hits would inject. Access stamps and query-gap rows stay off.

A sweep is tried at most three times, sixty seconds apart, and only inside the
window. The review gate still opens when a sweep fails or the window ends
after at least one try. It stays untouched only when the window closes before
any sweep. Writing the gate is also tried at most three times; a sweep that
already finished is not repeated just to write the switch.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt

_STOP = threading.Event()
_RUN_AT = (2026, 12, 12, 22, 12)
_DEADLINE = (2026, 12, 13, 8, 0)
_MARKER = "baseline-2026-12-12.json"
_LIMIT = 5
_MAX_ATTEMPTS = 3
_RETRY_SECONDS = 60.0
_NOTE = (
    "六十个协议问句对现有集合做了 hybrid 检索，limit=5。"
    "金标不在这个集合里，所以没有 recall、top1、弃答率。"
    "没有回写访问时间，也没有记查询缺口。"
    "检索最多试 3 次。没全部成功也会打开审核门禁。"
    "门禁写入最多试 3 次，写入成功前不把这次扫测再跑一遍。"
)


def questions() -> list[str]:
    """Sixty protocol questions. No point text, so nothing here is a memory."""
    found: list[str] = []
    for index in range(15):
        found.append(f"Which note mentions sh{index:02d}mark?")
    for index in range(15):
        found.append(f"Which notes mention mh{index:02d}alpha and mh{index:02d}beta?")
    for index in range(15):
        found.append(f"What is the recorded value for up{index:02d}topic?")
    for index in range(15):
        found.append(f"What does ab{index:02d}quiet say about the migration window?")
    return found


def enabled() -> bool:
    """Off under pytest and when the operator sets AI_MEMORY_BASELINE_ONCE=0."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    raw = os.getenv("AI_MEMORY_BASELINE_ONCE", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def marker_path() -> Path:
    return rt.ROOT / "data" / _MARKER


def _local(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.astimezone()
    return moment.astimezone()


def window(moment: datetime) -> tuple[datetime, datetime]:
    """Start and deadline in the same timezone as ``moment``."""
    local = _local(moment)
    zone = local.tzinfo
    start = datetime(*_RUN_AT, tzinfo=zone)
    end = datetime(*_DEADLINE, tzinfo=zone)
    return start, end


def _percentile(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = math.ceil(0.99 * len(ordered))
    return ordered[min(max(rank - 1, 0), len(ordered) - 1)]


def _tokens(payload: dict[str, Any]) -> int:
    results = payload.get("results")
    if not isinstance(results, list):
        return 0
    chars = 0
    for item in results:
        if isinstance(item, dict):
            text = item.get("memory")
            if isinstance(text, str):
                chars += len(text)
    return chars // 4


def _count(body: dict[str, Any] | None, key: str) -> int:
    if not body:
        return 0
    try:
        return int(body.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _load() -> dict[str, Any] | None:
    path = marker_path()
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(body, dict):
        return None
    return body


def _settled(body: dict[str, Any] | None) -> bool:
    """True when a later start must not search or write the gate again."""
    if not body or body.get("finished") is not True:
        return False
    if body.get("review_gate") is True:
        return True
    if body.get("skipped") is True:
        return True
    return _count(body, "gate_attempts") >= _MAX_ATTEMPTS


def _write_marker(body: dict[str, Any]) -> None:
    path = marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _open_review_gate() -> str | None:
    """Persist review_gate on the selected runtime profile and apply it."""
    from app import secret_store

    try:
        store = secret_store.open_default()
    except secret_store.SecretError as exc:
        return str(exc)
    try:
        rows = store.list_public("runtime")
        selected = next((row for row in rows if row.get("selected")), None)
        if selected is None:
            store.save("runtime", "default", {"review_gate": True}, {}, select=True)
        else:
            public = dict(selected.get("public") or {})
            public["review_gate"] = True
            store.update_public("runtime", str(selected["name"]), public)
    except secret_store.SecretError as exc:
        return str(exc)
    finally:
        store.close()
    if not secret_store.overlay_process_environ():
        return "配置没能应用到进程环境"
    values = secret_store.export_selected() or {}
    if "AI_MEMORY_REVIEW_GATE" in values:
        os.environ["AI_MEMORY_REVIEW_GATE"] = values["AI_MEMORY_REVIEW_GATE"]
    else:
        os.environ.pop("AI_MEMORY_REVIEW_GATE", None)
    rt.reload_operator_switches()
    if not rt.REVIEW_GATE:
        return "审核门禁没有打开"
    return None


def _search() -> dict[str, Any]:
    from app.ai_memory_search import memory_search

    latencies: list[float] = []
    tokens = 0
    ok_count = 0
    asked = questions()
    token = rt.QUIET_READ.set(True)
    try:
        for question in asked:
            started = time.perf_counter()
            try:
                payload = memory_search(question, limit=_LIMIT, mode="hybrid")
            except Exception:
                payload = {"ok": False}
            latencies.append((time.perf_counter() - started) * 1000)
            if isinstance(payload, dict) and payload.get("ok") is True:
                ok_count += 1
                tokens += _tokens(payload)
    finally:
        rt.QUIET_READ.reset(token)
    return {
        "queries": len(asked),
        "succeeded": ok_count,
        "p99_ms": round(_percentile(latencies), 1),
        "injection_tokens": tokens,
    }


def _log(body: dict[str, Any]) -> None:
    rt.logger.info(
        "baseline attempts=%s succeeded=%s p99_ms=%s review_gate=%s",
        body.get("attempts"),
        body.get("succeeded"),
        body.get("p99_ms"),
        body.get("review_gate"),
    )


def _try_gate(body: dict[str, Any]) -> dict[str, Any]:
    """Open the gate. A finished sweep is not run again."""
    if _count(body, "gate_attempts") >= _MAX_ATTEMPTS and body.get("review_gate") is not True:
        body["finished"] = True
        body["ok"] = False
        body["review_gate"] = False
        body.setdefault("error", "审核门禁没有打开")
        _write_marker(body)
        _log(body)
        return body
    error = _open_review_gate()
    body["gate_attempts"] = _count(body, "gate_attempts") + 1
    body["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    body["skipped"] = False
    if error is None:
        body["review_gate"] = True
        body["finished"] = True
        body["ok"] = bool(body.get("sweep_ok"))
        if body["ok"]:
            body.pop("error", None)
        else:
            body["error"] = "有检索没有成功，审核门禁已打开"
    else:
        body["review_gate"] = False
        body["ok"] = False
        body["error"] = error
        body["finished"] = _count(body, "gate_attempts") >= _MAX_ATTEMPTS
    _write_marker(body)
    _log(body)
    return body


def _close_without_sweep(moment: datetime) -> None:
    _write_marker(
        {
            "ok": False,
            "finished": True,
            "skipped": True,
            "review_gate": False,
            "attempts": 0,
            "reason": "window closed",
            "at": moment.isoformat(timespec="seconds"),
        }
    )
    rt.logger.info("baseline window closed without a sweep")


def run_once(now: datetime | None = None) -> dict[str, Any]:
    """One step: a sweep, a retry, or the gate write. A settled marker is a no-op."""
    moment = _local(now or datetime.now().astimezone())
    start, end = window(moment)
    prior = _load()
    if _settled(prior):
        return {"ok": True, "skipped": True, "reason": "already ran"}
    if moment < start or (moment >= end and prior is None):
        return {
            "ok": False,
            "skipped": True,
            "reason": "outside the window",
            "at": moment.isoformat(timespec="seconds"),
        }
    if moment >= end:
        assert prior is not None
        if _count(prior, "attempts") <= 0 and not prior.get("sweep_ok"):
            _close_without_sweep(moment)
            closed = _load()
            return closed or {"ok": False, "skipped": True, "reason": "window closed"}
        return _try_gate(prior)

    attempts = _count(prior, "attempts")
    if prior is not None and (prior.get("sweep_ok") or attempts >= _MAX_ATTEMPTS):
        return _try_gate(prior)

    attempt_no = attempts + 1
    begun = datetime.now().astimezone()
    pending = {
        "ok": False,
        "finished": False,
        "skipped": False,
        "attempts": attempt_no,
        "sweep_ok": False,
        "review_gate": False,
        "gate_attempts": _count(prior, "gate_attempts"),
        "started_at": (prior or {}).get("started_at") or begun.isoformat(timespec="seconds"),
        "queries": len(questions()),
        "succeeded": 0,
        "note": _NOTE,
    }
    _write_marker(pending)
    stats = _search()
    sweep_ok = stats["succeeded"] == stats["queries"] and stats["queries"] > 0
    body = {**pending, **stats, "sweep_ok": sweep_ok}
    body["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    if not sweep_ok and attempt_no < _MAX_ATTEMPTS:
        body["error"] = "有检索没有成功，稍后重试"
        _write_marker(body)
        _log(body)
        return body
    return _try_gate(body)


def loop() -> None:
    """Sleep until 22:12 local, then sweep up to three times and open the gate."""
    if not enabled():
        return
    if _settled(_load()):
        return
    announced = False
    while not _STOP.is_set():
        now = datetime.now().astimezone()
        start, end = window(now)
        if now >= end:
            prior = _load()
            if prior is not None and _count(prior, "attempts") > 0 and not _settled(prior):
                run_once(now)
            elif not _settled(prior):
                _close_without_sweep(now)
            return
        if now < start:
            if not announced:
                rt.logger.info("baseline sweep waits until 2026-12-12 22:12 local")
                announced = True
            if _STOP.wait(min(30.0, (start - now).total_seconds())):
                return
            continue
        body = run_once(now)
        if body.get("skipped") or _settled(body):
            return
        remaining = (end - datetime.now().astimezone()).total_seconds()
        if remaining <= 0:
            continue
        if _STOP.wait(min(_RETRY_SECONDS, remaining)):
            return
