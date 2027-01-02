"""Optional hybrid-search reranking via local ONNX or MoArk remote API.

The product path is off by default. When enabled, only the RRF top N (default 20)
are scored, then the existing MMR/diversity pass truncates to the requested K.
Any missing model, runtime error, busy session, or timeout falls back to the
original RRF order; search never fails because reranking failed.

Provider `onnx` uses a local cross-encoder ONNX model. Provider `moark` calls a
Cohere/Jina-style `/rerank` endpoint (default Gitee MoArk) with requests capped
at 24 documents so the free <25-candidate tier is respected with no concurrency
dependence.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app import ai_memory_runtime as rt
from app import onnx_support

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_int8.onnx", "model_quantized.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_BATCH_SIZE = 8
_MOARK_BATCH = 24

_KEEPALIVE_CLIENT: httpx.Client | None = None
_KEEPALIVE_LOCK = threading.Lock()
_KEEPALIVE_LIMITS = httpx.Limits(
    max_connections=8, max_keepalive_connections=4, keepalive_expiry=30.0
)


class _RerankHttpError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.text = text


class _RerankTransportError(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _keepalive_enabled() -> bool:
    return bool(getattr(rt, "RERANK_KEEPALIVE", False))


def _keepalive_client() -> httpx.Client:
    global _KEEPALIVE_CLIENT
    with _KEEPALIVE_LOCK:
        if _KEEPALIVE_CLIENT is None or _KEEPALIVE_CLIENT.is_closed:
            _KEEPALIVE_CLIENT = httpx.Client(
                limits=_KEEPALIVE_LIMITS, follow_redirects=True
            )
        return _KEEPALIVE_CLIENT


def _reset_keepalive_client() -> None:
    global _KEEPALIVE_CLIENT
    with _KEEPALIVE_LOCK:
        client, _KEEPALIVE_CLIENT = _KEEPALIVE_CLIENT, None
    if client is not None and not client.is_closed:
        client.close()


def _keepalive_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
) -> Any:
    client = _keepalive_client()
    try:
        response = client.post(
            url,
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            timeout=timeout_s,
        )
    except (httpx.TimeoutException, httpx.TransportError, OSError) as exc:
        raise _RerankTransportError(type(exc).__name__) from exc
    if response.status_code >= 400:
        raise _RerankHttpError(response.status_code, response.text)
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise _RerankTransportError(type(exc).__name__) from exc


def _checked_http_base(value: str, label: str) -> str:
    """Remote rerank endpoints must be explicit http(s) URLs, never file://."""
    base = (value or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError(f"{label} 接口地址要以 http:// 或 https:// 开头")
    return base


def model_ready(directory: str | Path) -> bool:
    return onnx_support.model_ready(
        directory, model_names=_MODEL_FILES, tokenizer_file=_TOKENIZER_FILE
    )


def _provider() -> str:
    value = str(getattr(rt, "RERANK_PROVIDER", "onnx") or "onnx").strip().lower()
    return value if value in {"onnx", "moark", "dashscope"} else "onnx"


def _provider_timeout_ms() -> int:
    if _provider() in {"moark", "dashscope"}:
        return int(getattr(rt, "RERANK_TIMEOUT_MS", 3000))
    return int(getattr(rt, "ONNX_RERANK_TIMEOUT_MS", 1500))


class RerankModel:
    """ONNX Runtime cross-encoder session. Construction never downloads weights."""

    def __init__(self, directory: Path, *, max_length: int = 512, threads: int = 4) -> None:
        if not model_ready(directory):
            raise RuntimeError(
                f"rerank model directory must contain model_int8.onnx/model_quantized.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = onnx_support.model_file(directory, _MODEL_FILES)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"rerank model missing in {directory}")
        try:
            onnx = onnx_support.open_session(model_path, threads=threads)
            tokenizer = onnx_support.open_tokenizer(directory / _TOKENIZER_FILE)
        except ImportError as exc:  # pragma: no cover - dependency is in pyproject
            raise RuntimeError(
                "onnxruntime, tokenizers and numpy are required for local rerank"
            ) from exc
        tokenizer.enable_truncation(max_length=max(16, int(max_length)))
        self._onnx = onnx
        self._tokenizer = tokenizer
        self.name = model_path.name

    def score_pairs(self, query: str, docs: Sequence[str]) -> list[float]:
        if not docs:
            return []
        scores: list[float] = []
        np = self._onnx.np
        for start in range(0, len(docs), _BATCH_SIZE):
            batch = list(docs[start : start + _BATCH_SIZE])
            encodings = self._tokenizer.encode_batch([(query, doc) for doc in batch])
            width = max((len(item.ids) for item in encodings), default=1)
            if width <= 0:
                scores.extend(0.0 for _ in batch)
                continue
            ids = np.zeros((len(encodings), width), dtype=np.int64)
            mask = np.zeros((len(encodings), width), dtype=np.int64)
            for row, encoding in enumerate(encodings):
                length = len(encoding.ids)
                if length:
                    ids[row, :length] = encoding.ids
                    mask[row, :length] = encoding.attention_mask
            raw = self._onnx.run_logits(ids, mask)
            values = np.asarray(raw)
            if values.ndim == 2:
                values = values[:, -1]
            elif values.ndim > 2:
                values = values.reshape(values.shape[0], -1)[:, -1]
            scores.extend(float(value) for value in values.reshape(-1))
        return scores[: len(docs)]


class MoArkRerankModel:
    """Remote `/rerank` client. Documents are chunked to keep each request < 25."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_ms: int = 3000,
    ) -> None:
        model_name = (model or "").strip()
        if not (base_url or "").strip() or not model_name:
            raise RuntimeError("远程重排需要接口地址和模型名")
        base = _checked_http_base(base_url, "重排")
        self._url = f"{base}/rerank"
        self._api_key = (api_key or "").strip()
        self._timeout_s = max(1.0, float(timeout_ms) / 1000.0)
        self.name = model.strip()

    def _score_chunk(self, query: str, docs: Sequence[str]) -> list[float]:
        payload = {
            "model": self.name,
            "query": query,
            "documents": list(docs),
        }
        headers = {
            "Content-Type": "application/json",
            "X-Failover-Enabled": "true",
            "User-Agent": "ai-memory-rerank/1",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        if _keepalive_enabled():
            try:
                body = _keepalive_post_json(self._url, payload, headers, self._timeout_s)
            except _RerankHttpError as exc:
                raise RuntimeError(f"rerank API HTTP {exc.status}") from exc
            except _RerankTransportError as exc:
                raise RuntimeError(f"rerank API failed: {exc.kind}") from exc
        else:
            request = urllib.request.Request(
                self._url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                # nosemgrep
                with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                    body = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"rerank API HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"rerank API failed: {type(exc).__name__}") from exc
        if not isinstance(body, dict):
            raise RuntimeError("rerank API returned non-object JSON")
        rows = body.get("results")
        if not isinstance(rows, list):
            rows = body.get("data")
        if not isinstance(rows, list):
            raise RuntimeError("rerank API returned no results list")
        scores = [float("-inf")] * len(docs)
        seen: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            raw_score = row.get("relevance_score", row.get("score"))
            if raw_score is None:
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(docs):
                scores[index] = score
                seen.add(index)
        if not seen:
            raise RuntimeError("rerank API returned no usable scores")
        return scores

    def score_pairs(self, query: str, docs: Sequence[str]) -> list[float]:
        if not docs:
            return []
        scores: list[float] = []
        for start in range(0, len(docs), _MOARK_BATCH):
            batch = list(docs[start : start + _MOARK_BATCH])
            scores.extend(self._score_chunk(query, batch))
        return scores


class DashScopeRerankModel:
    """Alibaba Cloud Model Studio (DashScope) text-rerank client."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_ms: int = 3000,
    ) -> None:
        model_name = (model or "").strip()
        api_key = (api_key or "").strip()
        if not (base_url or "").strip() or not model_name or not api_key:
            raise RuntimeError("DashScope 重排需要接口地址、模型名和 API key")
        endpoint = _checked_http_base(base_url, "DashScope 重排")
        self._url = endpoint
        if "qianwenaiapi" in endpoint and not endpoint.endswith("/text-rerank"):
            self._url = (
                "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
            )
        self._api_key = api_key
        self._timeout_s = max(1.0, float(timeout_ms) / 1000.0)
        self.name = model_name

    def _score_chunk(self, query: str, docs: Sequence[str]) -> list[float]:
        payload = {
            "model": self.name,
            "input": {"query": query, "documents": list(docs)},
            "parameters": {"return_documents": False},
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "User-Agent": "ai-memory-rerank/1",
        }
        if _keepalive_enabled():
            try:
                body = _keepalive_post_json(self._url, payload, headers, self._timeout_s)
            except _RerankHttpError as exc:
                detail = ""
                try:
                    parsed = json.loads(exc.text)
                    detail = str(parsed.get("message") or parsed.get("code") or "")[:120]
                except Exception:
                    detail = ""
                raise RuntimeError(
                    f"DashScope rerank HTTP {exc.status}" + (f": {detail}" if detail else "")
                ) from exc
            except _RerankTransportError as exc:
                raise RuntimeError(f"DashScope rerank failed: {exc.kind}") from exc
        else:
            request = urllib.request.Request(
                self._url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                # nosemgrep
                with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                    body = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    raw = exc.read().decode("utf-8", "ignore")
                    parsed = json.loads(raw)
                    detail = str(parsed.get("message") or parsed.get("code") or "")[:120]
                except Exception:
                    detail = ""
                raise RuntimeError(
                    f"DashScope rerank HTTP {exc.code}" + (f": {detail}" if detail else "")
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"DashScope rerank failed: {type(exc).__name__}") from exc
        if not isinstance(body, dict):
            raise RuntimeError("DashScope rerank returned non-object JSON")
        output = body.get("output")
        rows = output.get("results") if isinstance(output, dict) else None
        if not isinstance(rows, list):
            rows = body.get("results")
        if not isinstance(rows, list):
            raise RuntimeError("DashScope rerank returned no results list")
        scores = [float("-inf")] * len(docs)
        seen: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("index"))
                score = float(row.get("relevance_score", row.get("score")))
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(docs):
                scores[index] = score
                seen.add(index)
        if not seen:
            raise RuntimeError("DashScope rerank returned no usable scores")
        return scores

    def score_pairs(self, query: str, docs: Sequence[str]) -> list[float]:
        if not docs:
            return []
        scores: list[float] = []
        for start in range(0, len(docs), _MOARK_BATCH):
            scores.extend(self._score_chunk(query, list(docs[start : start + _MOARK_BATCH])))
        return scores


_clock = time.monotonic


class _RerankCache:
    """Bounded TTL LRU for one rerank service. Cache failures never fail search."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[float, tuple[tuple[int, float], ...]]] = OrderedDict()
        self._stats = {
            "hits": 0,
            "misses": 0,
            "expired": 0,
            "skipped": 0,
            "evictions": 0,
            "errors": 0,
            "fallbacks": 0,
        }

    def get(self, key: str, now: float) -> tuple[tuple[int, float], ...] | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._stats["misses"] += 1
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._entries.pop(key, None)
                self._stats["expired"] += 1
                return None
            self._entries.move_to_end(key)
            self._stats["hits"] += 1
            return value

    def put(
        self,
        key: str,
        value: tuple[tuple[int, float], ...],
        *,
        now: float,
        ttl_s: int,
        maxsize: int,
    ) -> None:
        with self._lock:
            self._entries[key] = (now + ttl_s, value)
            self._entries.move_to_end(key)
            while len(self._entries) > max(1, maxsize):
                self._entries.popitem(last=False)
                self._stats["evictions"] += 1

    def skip(self) -> None:
        with self._lock:
            self._stats["skipped"] += 1

    def error(self) -> None:
        with self._lock:
            self._stats["errors"] += 1

    def fallback(self) -> None:
        with self._lock:
            self._stats["fallbacks"] += 1

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {**self._stats, "size": len(self._entries)}


class RerankService:
    """Bounded runner plus cross-encoder sorting strategy (local or remote)."""

    def __init__(self, model: RerankModel | MoArkRerankModel | DashScopeRerankModel) -> None:
        self._model = model
        self._runner = onnx_support.BoundedRunner("rerank", metric_kind="rerank")
        self.name = model.name
        self._cache = _RerankCache()

    def stats(self) -> dict[str, Any]:
        return {**self._runner.stats(), "cache": self._cache.stats()}

    def cache_stats(self) -> dict[str, Any]:
        return self._cache.stats()

    def _cache_key(
        self, query: str, candidates: Sequence[dict[str, Any]], top_n: int
    ) -> str:
        rows = [
            [str(item.get("id") or ""), str(item.get("memory") or "")]
            for item in candidates
        ]
        material = json.dumps(
            [type(self._model).__name__, self.name, int(top_n), query, rows],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_ranked(
        candidates: Sequence[dict[str, Any]],
        ranked_pairs: Sequence[tuple[int, float]],
    ) -> list[dict[str, Any]]:
        ranked: list[dict[str, Any]] = []
        for index, score in ranked_pairs:
            entry = dict(candidates[index])
            entry["_rerank_score"] = round(float(score), 6)
            ranked.append(entry)
        return ranked

    def warmup(self, timeout_ms: int) -> bool:
        return (
            self._runner.run(
                lambda: self._model.score_pairs("warmup", ["warmup"]),
                timeout_ms=timeout_ms,
            )
            is not None
        )

    def rerank(
        self,
        query: str,
        items: Sequence[dict[str, Any]],
        *,
        top_n: int,
        timeout_ms: int,
    ) -> list[dict[str, Any]] | None:
        candidates = list(items[: max(1, int(top_n))])
        if not candidates:
            return []
        cache_enabled = bool(getattr(rt, "RERANK_CACHE", False))
        cache_key: str | None = None
        cached: tuple[tuple[int, float], ...] | None = None
        if not cache_enabled:
            self._cache.skip()
        else:
            try:
                cache_key = self._cache_key(query, candidates, top_n)
                cached = self._cache.get(cache_key, _clock())
            except Exception:
                self._cache.error()
                cache_key = None
        if cached is not None:
            return self._build_ranked(candidates, cached)
        scores = self._runner.run(
            lambda: self._model.score_pairs(
                query, [str(item.get("memory") or "") for item in candidates]
            ),
            timeout_ms=timeout_ms,
        )
        if scores is None:
            if cache_enabled:
                self._cache.fallback()
            return None
        if len(scores) != len(candidates):
            logger.warning(
                "rerank returned %d scores for %d candidates; using RRF order",
                len(scores),
                len(candidates),
            )
            if cache_enabled:
                self._cache.fallback()
            return None
        ranked_pairs = tuple(
            (index, float(score))
            for index, score in sorted(
                enumerate(scores), key=lambda pair: float(pair[1]), reverse=True
            )
        )
        if cache_key is not None:
            try:
                ttl_s = int(getattr(rt, "RERANK_CACHE_TTL", 60))
                maxsize = int(getattr(rt, "RERANK_CACHE_MAX", 128))
                if ttl_s > 0 and maxsize > 0:
                    self._cache.put(
                        cache_key,
                        ranked_pairs,
                        now=_clock(),
                        ttl_s=ttl_s,
                        maxsize=maxsize,
                    )
                else:
                    self._cache.skip()
            except Exception:
                self._cache.error()
        return self._build_ranked(candidates, ranked_pairs)


def _service_key() -> tuple[Any, ...] | None:
    if not bool(getattr(rt, "ONNX_RERANK", False)):
        return None
    provider = _provider()
    if provider in {"moark", "dashscope"}:
        base_url = str(getattr(rt, "RERANK_BASE_URL", "") or "").strip()
        model = str(getattr(rt, "RERANK_MODEL", "") or "").strip()
        if not base_url or not model:
            return None
        import hashlib

        api_key = str(getattr(rt, "RERANK_API_KEY", "") or "")
        return (
            provider,
            base_url,
            model,
            hashlib.sha256(api_key.encode()).hexdigest(),
            _provider_timeout_ms(),
        )
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    if not directory:
        return None
    return (
        "onnx",
        directory,
        int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
    )


def _load_service(*key: Any) -> RerankService | None:
    provider = str(key[0]) if key else ""
    if provider in {"moark", "dashscope"}:
        kind, base_url, model, _key_hash, timeout_ms = key
        api_key = str(getattr(rt, "RERANK_API_KEY", "") or "")
        if not api_key:
            logger.warning("%s rerank enabled but API key is empty", kind)
            return None
        try:
            if kind == "dashscope":
                client = DashScopeRerankModel(
                    base_url=str(base_url),
                    api_key=api_key,
                    model=str(model),
                    timeout_ms=int(timeout_ms),
                )
            else:
                client = MoArkRerankModel(
                    base_url=str(base_url),
                    api_key=api_key,
                    model=str(model),
                    timeout_ms=int(timeout_ms),
                )
            service = RerankService(client)
            logger.info("rerank provider=%s model=%s base_url=%s", kind, service.name, base_url)
            return service
        except Exception as exc:  # noqa: BLE001 - keep search up
            logger.warning("%s rerank setup failed: %s", kind, exc)
            return None
    if provider == "onnx":
        _kind, directory, threads, max_length = key
        if not model_ready(directory):
            logger.warning("rerank enabled but ONNX model files are missing in %s", directory)
            return None
        try:
            model = RerankModel(
                Path(str(directory)).expanduser(),
                max_length=int(max_length),
                threads=int(threads),
            )
            service = RerankService(model)
            logger.info(
                "rerank provider=onnx model=%s dir=%s threads=%s",
                service.name,
                directory,
                threads,
            )
            return service
        except Exception as exc:  # noqa: BLE001 - keep search up
            logger.warning("local rerank model load failed: %s", exc)
            return None
    return None


_SERVICE = onnx_support.LazyService(label="rerank", key_fn=_service_key, loader=_load_service)


def get_service() -> RerankService | None:
    """Lazy singleton keyed by provider settings."""
    return _SERVICE.get()


def create_eval_model(
    model_dir: str = "",
) -> tuple[RerankModel | MoArkRerankModel | DashScopeRerankModel, str]:
    """Build a model for offline evaluation, bypassing the ONNX_RERANK switch."""
    if model_dir.strip():
        directory = Path(model_dir).expanduser()
        model = RerankModel(
            directory,
            max_length=int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
            threads=int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        )
        return model, "onnx"
    provider = _provider()
    if provider in {"moark", "dashscope"}:
        base_url = str(getattr(rt, "RERANK_BASE_URL", "") or "").strip()
        model_name = str(getattr(rt, "RERANK_MODEL", "") or "").strip()
        api_key = str(getattr(rt, "RERANK_API_KEY", "") or "").strip()
        if not base_url or not model_name or not api_key:
            raise RuntimeError(f"远程重排（{provider}）配置不完整：需要 base_url、model 和 api_key")
        if provider == "dashscope":
            return (
                DashScopeRerankModel(
                    base_url=base_url,
                    api_key=api_key,
                    model=model_name,
                    timeout_ms=_provider_timeout_ms(),
                ),
                provider,
            )
        return (
            MoArkRerankModel(
                base_url=base_url,
                api_key=api_key,
                model=model_name,
                timeout_ms=_provider_timeout_ms(),
            ),
            provider,
        )
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    if not model_ready(directory):
        raise RuntimeError(f"重排 ONNX 模型目录不完整：{directory or '(空)'}")
    return (
        RerankModel(
            Path(directory).expanduser(),
            max_length=int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
            threads=int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        ),
        "onnx",
    )


_WARMUP_LOCK = threading.Lock()
_WARMUP: dict[tuple[Any, ...], dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _record_warmup(key: tuple[Any, ...], ok: bool, elapsed_ms: float, error: str = "") -> None:
    with _WARMUP_LOCK:
        _WARMUP[key] = {
            "ok": ok,
            "elapsed_ms": round(elapsed_ms, 1),
            "at": _now(),
            "error": error,
        }


def warmup() -> dict[str, Any]:
    """Load the model and run one tiny pair so the first search pays no setup."""
    key = _service_key()
    if key is None:
        return status()
    started = time.perf_counter()
    service = get_service()
    if service is None:
        _record_warmup(key, False, (time.perf_counter() - started) * 1000.0, "model_unavailable")
        logger.warning("rerank warmup skipped: model unavailable")
        return status()
    timeout = _provider_timeout_ms()
    ok = service.warmup(max(50, timeout))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _record_warmup(key, ok, elapsed_ms, "" if ok else "warmup_failed")
    if ok:
        logger.info("rerank warmup ready elapsed_ms=%.1f", elapsed_ms)
    else:
        logger.warning("rerank warmup failed elapsed_ms=%.1f", elapsed_ms)
    return status()


def status() -> dict[str, Any]:
    """Live configuration, model readiness, warmup and bounded-runner counters."""
    enabled = bool(getattr(rt, "ONNX_RERANK", False))
    provider = _provider()
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    base_url = str(getattr(rt, "RERANK_BASE_URL", "") or "").strip()
    model_name = str(getattr(rt, "RERANK_MODEL", "") or "").strip()
    if provider in {"moark", "dashscope"}:
        ready = bool(base_url and model_name and str(getattr(rt, "RERANK_API_KEY", "") or ""))
    else:
        ready = model_ready(directory) if directory else False
    service = _SERVICE.peek()
    key = _service_key()
    with _WARMUP_LOCK:
        warm = dict(_WARMUP[key]) if key is not None and key in _WARMUP else None
    cache_stats = service.cache_stats() if service is not None else _RerankCache().stats()
    return {
        "enabled": enabled,
        "provider": provider,
        "directory": directory,
        "base_url": base_url,
        "ready": ready,
        "loaded": service is not None,
        "model": service.name if service is not None else (model_name or ""),
        "top_n": int(getattr(rt, "ONNX_RERANK_TOP_N", 20)),
        "timeout_ms": _provider_timeout_ms(),
        "max_length": int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
        "threads": int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        "warmup": warm,
        "keepalive": bool(getattr(rt, "RERANK_KEEPALIVE", False)),
        "cache": {
            "enabled": bool(getattr(rt, "RERANK_CACHE", False)),
            "ttl_s": int(getattr(rt, "RERANK_CACHE_TTL", 60)),
            "max": int(getattr(rt, "RERANK_CACHE_MAX", 128)),
            **cache_stats,
        },
        "stats": service.stats()
        if service is not None
        else {
            "calls": 0,
            "ok": 0,
            "busy": 0,
            "timeout": 0,
            "error": 0,
            "total_ms": 0.0,
            "last_ms": 0.0,
            "max_ms": 0.0,
            "avg_ms": 0.0,
        },
    }


def reset_service() -> None:
    _SERVICE.reset()
    with _WARMUP_LOCK:
        _WARMUP.clear()


def rerank_items(
    query: str,
    items: Sequence[dict[str, Any]],
    *,
    top_n: int | None = None,
    timeout_ms: int | None = None,
) -> list[dict[str, Any]] | None:
    """Return the reranked top-N candidates, or None when disabled/failed."""
    service = get_service()
    if service is None:
        return None
    limit = int(getattr(rt, "ONNX_RERANK_TOP_N", 20) if top_n is None else top_n)
    timeout = int(_provider_timeout_ms() if timeout_ms is None else timeout_ms)
    return service.rerank(query, items, top_n=limit, timeout_ms=timeout)
