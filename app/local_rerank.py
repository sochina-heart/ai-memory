"""Optional local ONNX cross-encoder reranking for hybrid search.

The product path is off by default. When enabled, only the RRF top N (default 20)
are scored, then the existing MMR/diversity pass truncates to the requested K.
Any missing model, runtime error, busy session, or timeout falls back to the
original RRF order; search never fails because reranking failed.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import onnx_support

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_int8.onnx", "model_quantized.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_BATCH_SIZE = 8


def model_ready(directory: str | Path) -> bool:
    return onnx_support.model_ready(
        directory, model_names=_MODEL_FILES, tokenizer_file=_TOKENIZER_FILE
    )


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


class RerankService:
    """Bounded ONNX runner plus cross-encoder sorting strategy."""

    def __init__(self, model: RerankModel) -> None:
        self._model = model
        self._runner = onnx_support.BoundedRunner("local rerank", metric_kind="rerank")
        self.name = model.name

    def stats(self) -> dict[str, Any]:
        return self._runner.stats()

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
        scores = self._runner.run(
            lambda: self._model.score_pairs(
                query, [str(item.get("memory") or "") for item in candidates]
            ),
            timeout_ms=timeout_ms,
        )
        if scores is None:
            return None
        if len(scores) != len(candidates):
            logger.warning(
                "local rerank returned %d scores for %d candidates; using RRF order",
                len(scores),
                len(candidates),
            )
            return None
        paired = list(zip(candidates, scores, strict=True))
        paired.sort(key=lambda pair: pair[1], reverse=True)
        ranked: list[dict[str, Any]] = []
        for item, score in paired:
            entry = dict(item)
            entry["_rerank_score"] = round(float(score), 6)
            ranked.append(entry)
        return ranked


def _service_key() -> tuple[str, int, int] | None:
    if not bool(getattr(rt, "ONNX_RERANK", False)):
        return None
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    if not directory:
        return None
    return (
        directory,
        int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
    )


def _load_service(directory: str, threads: int, max_length: int) -> RerankService | None:
    if not model_ready(directory):
        logger.warning("local rerank enabled but model files are missing in %s", directory)
        return None
    try:
        model = RerankModel(
            Path(directory).expanduser(), max_length=max_length, threads=threads
        )
        service = RerankService(model)
        logger.info("local rerank model=%s dir=%s threads=%s", service.name, directory, threads)
        return service
    except Exception as exc:  # noqa: BLE001 - keep search up
        logger.warning("local rerank model load failed: %s", exc)
        return None


_SERVICE = onnx_support.LazyService(
    label="local rerank", key_fn=_service_key, loader=_load_service
)


def get_service() -> RerankService | None:
    """Lazy singleton keyed by the configured directory and session knobs."""
    return _SERVICE.get()


_WARMUP_LOCK = threading.Lock()
_WARMUP: dict[tuple[str, int, int], dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _record_warmup(key: tuple[str, int, int], ok: bool, elapsed_ms: float, error: str = "") -> None:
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
        logger.warning("local rerank warmup skipped: model unavailable")
        return status()
    timeout = int(getattr(rt, "ONNX_RERANK_TIMEOUT_MS", 1500))
    ok = service.warmup(max(50, timeout))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _record_warmup(key, ok, elapsed_ms, "" if ok else "warmup_failed")
    if ok:
        logger.info("local rerank warmup ready elapsed_ms=%.1f", elapsed_ms)
    else:
        logger.warning("local rerank warmup failed elapsed_ms=%.1f", elapsed_ms)
    return status()


def status() -> dict[str, Any]:
    """Live configuration, model readiness, warmup and bounded-runner counters."""
    enabled = bool(getattr(rt, "ONNX_RERANK", False))
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    ready = model_ready(directory) if directory else False
    service = _SERVICE.peek()
    key = _service_key()
    with _WARMUP_LOCK:
        warm = dict(_WARMUP[key]) if key is not None and key in _WARMUP else None
    return {
        "enabled": enabled,
        "directory": directory,
        "ready": ready,
        "loaded": service is not None,
        "model": service.name if service is not None else "",
        "top_n": int(getattr(rt, "ONNX_RERANK_TOP_N", 20)),
        "timeout_ms": int(getattr(rt, "ONNX_RERANK_TIMEOUT_MS", 1500)),
        "max_length": int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
        "threads": int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
        "warmup": warm,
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
    timeout = int(
        getattr(rt, "ONNX_RERANK_TIMEOUT_MS", 1500) if timeout_ms is None else timeout_ms
    )
    return service.rerank(query, items, top_n=limit, timeout_ms=timeout)