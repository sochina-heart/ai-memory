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
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_int8.onnx", "model_quantized.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_BATCH_SIZE = 8


def _model_file(directory: Path) -> Path | None:
    for name in _MODEL_FILES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def model_ready(directory: str | Path) -> bool:
    path = Path(directory).expanduser() if str(directory).strip() else None
    if path is None or not path.is_dir():
        return False
    return _model_file(path) is not None and (path / _TOKENIZER_FILE).is_file()


class RerankModel:
    """ONNX Runtime cross-encoder session. Construction never downloads weights."""

    def __init__(self, directory: Path, *, max_length: int = 512, threads: int = 4) -> None:
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:  # pragma: no cover - dependency is in pyproject
            raise RuntimeError(
                "onnxruntime, tokenizers and numpy are required for local rerank"
            ) from exc
        if not model_ready(directory):
            raise RuntimeError(
                f"rerank model directory must contain model_int8.onnx/model_quantized.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = _model_file(directory)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"rerank model missing in {directory}")
        tokenizer = Tokenizer.from_file(str(directory / _TOKENIZER_FILE))
        tokenizer.enable_truncation(max_length=max(16, int(max_length)))
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._np = np
        self._tokenizer = tokenizer
        self._session = session
        self._input_names = {item.name for item in session.get_inputs()}
        self._output_names = [item.name for item in session.get_outputs()]
        self.name = model_path.name

    def score_pairs(self, query: str, docs: Sequence[str]) -> list[float]:
        if not docs:
            return []
        scores: list[float] = []
        np = self._np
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
            feed: dict[str, Any] = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.zeros_like(ids)
            output_names = ["logits"] if "logits" in self._output_names else None
            raw = self._session.run(output_names, feed)[0]
            values = np.asarray(raw)
            if values.ndim == 2:
                values = values[:, -1]
            elif values.ndim > 2:
                values = values.reshape(values.shape[0], -1)[:, -1]
            scores.extend(float(value) for value in values.reshape(-1))
        return scores[: len(docs)]


class RerankService:
    """Serializes ONNX runs and bounds the search-path wait with a timeout."""

    def __init__(self, model: RerankModel) -> None:
        self._model = model
        self.name = model.name
        self._busy = threading.Lock()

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
        if not self._busy.acquire(blocking=False):
            logger.warning("local rerank skipped: previous run still busy")
            return None
        result: dict[str, Any] = {}

        def work() -> None:
            try:
                result["scores"] = self._model.score_pairs(
                    query, [str(item.get("memory") or "") for item in candidates]
                )
            except Exception as exc:  # noqa: BLE001 - fallback is required
                result["error"] = exc
            finally:
                self._busy.release()

        started = time.perf_counter()
        worker = threading.Thread(target=work, name="ai-memory-onnx-rerank", daemon=True)
        worker.start()
        worker.join(max(1, int(timeout_ms)) / 1000.0)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if worker.is_alive():
            logger.warning("local rerank timed out after %.1f ms; using RRF order", elapsed_ms)
            return None
        if "error" in result:
            logger.warning("local rerank failed: %s", type(result["error"]).__name__)
            return None
        scores = result.get("scores") or []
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


_SERVICE_LOCK = threading.Lock()
_SERVICE: tuple[tuple[str, int, int], RerankService | None] | None = None


def get_service() -> RerankService | None:
    """Lazy singleton keyed by the configured directory and session knobs."""
    global _SERVICE
    if not bool(getattr(rt, "ONNX_RERANK", False)):
        return None
    directory = str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    if not directory:
        return None
    threads = int(getattr(rt, "ONNX_RERANK_THREADS", 4))
    max_length = int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512))
    key = (directory, threads, max_length)
    with _SERVICE_LOCK:
        if _SERVICE is not None and _SERVICE[0] == key:
            return _SERVICE[1]
        service: RerankService | None = None
        if model_ready(directory):
            try:
                model = RerankModel(
                    Path(directory).expanduser(), max_length=max_length, threads=threads
                )
                service = RerankService(model)
                logger.info(
                    "local rerank model=%s dir=%s threads=%s", service.name, directory, threads
                )
            except Exception as exc:  # noqa: BLE001 - keep search up
                logger.warning("local rerank model load failed: %s", exc)
        else:
            logger.warning("local rerank enabled but model files are missing in %s", directory)
        _SERVICE = (key, service)
        return service


def reset_service() -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        _SERVICE = None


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