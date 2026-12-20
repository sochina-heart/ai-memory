"""Optional local ONNX cross-encoder reranking for hybrid search.

The product path is off by default. When enabled, only the RRF top N (default 20)
are scored, then the existing MMR/diversity pass truncates to the requested K.
Any missing model, runtime error, busy session, or timeout falls back to the
original RRF order; search never fails because reranking failed.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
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
        self._runner = onnx_support.BoundedRunner("local rerank")
        self.name = model.name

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


def reset_service() -> None:
    _SERVICE.reset()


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