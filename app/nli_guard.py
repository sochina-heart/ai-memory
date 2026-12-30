"""Optional local ONNX NLI model for fact-audit entailment.

The fact audit still starts with a verbatim span check. When this model is
enabled and ready, a pair (source, fact) is scored before the chat model.
Missing weights, timeouts, a busy session, or a parse failure return None so
the caller can fall back to the existing chat-model verdict. Weights are never
downloaded.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import onnx_support

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_quantized.onnx", "model_int8.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_CONFIG_FILE = "config.json"
_ENTAIL = ("entail", "support")
_CONTRA = ("contradict", "unsupport", "refute")
_NEUTRAL = ("neutral", "partial")


def model_ready(directory: str | Path) -> bool:
    return onnx_support.model_ready(
        directory, model_names=_MODEL_FILES, tokenizer_file=_TOKENIZER_FILE
    )


def _label_map(directory: Path) -> dict[int, str]:
    try:
        config = json.loads((directory / _CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {0: "contradiction", 1: "neutral", 2: "entailment"}
    mapping = config.get("id2label") if isinstance(config, dict) else None
    if not isinstance(mapping, Mapping):
        return {0: "contradiction", 1: "neutral", 2: "entailment"}
    labels: dict[int, str] = {}
    for key, label in mapping.items():
        try:
            labels[int(key)] = str(label).strip().lower()
        except (TypeError, ValueError):
            continue
    return labels or {0: "contradiction", 1: "neutral", 2: "entailment"}


def _bucket(label: str) -> str:
    text = label.lower()
    # Check contradiction first: "unsupported" contains "support".
    if any(word in text for word in _CONTRA):
        return "contradiction"
    if any(word in text for word in _NEUTRAL):
        return "neutral"
    if any(word in text for word in _ENTAIL):
        return "entailment"
    return "neutral"


class NliModel:
    """ONNX Runtime pair classifier. Never downloads weights."""

    def __init__(self, directory: Path, *, max_length: int = 256, threads: int = 4) -> None:
        if not model_ready(directory):
            raise RuntimeError(
                "nli model directory must contain model_quantized.onnx/model.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = onnx_support.model_file(directory, _MODEL_FILES)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"nli model missing in {directory}")
        try:
            onnx = onnx_support.open_session(model_path, threads=threads)
            tokenizer = onnx_support.open_tokenizer(directory / _TOKENIZER_FILE)
        except ImportError as exc:  # pragma: no cover - dependency is in pyproject
            raise RuntimeError("onnxruntime, tokenizers and numpy are required for NLI") from exc
        self._onnx = onnx
        self._tokenizer = tokenizer
        self.name = directory.name
        self._max_length = max(32, int(max_length))
        self._labels = _label_map(directory)

    def score_pair(self, premise: str, hypothesis: str) -> dict[str, Any]:
        encoded = self._encode(premise, hypothesis)
        ids = encoded["ids"]
        type_ids = encoded["type_ids"]
        np = self._onnx.np
        width = max(1, len(ids))
        input_ids = np.zeros((1, width), dtype=np.int64)
        attention = np.zeros((1, width), dtype=np.int64)
        token_types = np.zeros((1, width), dtype=np.int64)
        if ids:
            input_ids[0, : len(ids)] = ids
            attention[0, : len(ids)] = 1
            token_types[0, : len(type_ids)] = type_ids
        raw = self._onnx.run_logits(input_ids, attention, token_types)
        values = np.asarray(raw, dtype=np.float64).reshape(-1)
        if values.size == 0:
            raise RuntimeError("nli model returned empty logits")
        shifted = values - values.max()
        exp = np.exp(shifted)
        probs = exp / exp.sum()
        best = int(probs.argmax())
        label = _bucket(self._labels.get(best, "neutral"))
        entail = 0.0
        contra = 0.0
        for index, prob in enumerate(probs.tolist()):
            bucket = _bucket(self._labels.get(index, "neutral"))
            if bucket == "entailment":
                entail = max(entail, float(prob))
            elif bucket == "contradiction":
                contra = max(contra, float(prob))
        if label == "entailment":
            verdict, score = "supported", max(entail, 0.5)
        elif label == "contradiction":
            verdict, score = "unsupported", max(0.0, 1.0 - contra)
        else:
            verdict, score = "partial", 0.5
        return {
            "verdict": verdict,
            "score": round(float(score), 4),
            "reason": f"NLI {label}",
            "label": label,
        }

    def _encode(self, premise: str, hypothesis: str) -> dict[str, list[int]]:
        left = (premise or "").strip()[:2000]
        right = (hypothesis or "").strip()[:500]
        try:
            encoded = self._tokenizer.encode(left, right)
        except TypeError:
            encoded = self._tokenizer.encode(f"{left} </s> {right}")
        ids = [int(token) for token in encoded.ids][: self._max_length]
        type_ids = [int(token) for token in getattr(encoded, "type_ids", [])][: self._max_length]
        if len(type_ids) != len(ids):
            type_ids = [0] * len(ids)
        return {"ids": ids, "type_ids": type_ids}


class NliService:
    def __init__(self, model: NliModel) -> None:
        self._model = model
        self.name = model.name
        self._runner = onnx_support.BoundedRunner("nli", metric_kind="nli")
        self._calls = 0
        self._ok = 0
        self._fallback = 0

    def judge(self, premise: str, hypothesis: str, timeout_ms: int) -> dict[str, Any] | None:
        self._calls += 1
        result = self._runner.run(
            lambda: self._model.score_pair(premise, hypothesis),
            timeout_ms=timeout_ms,
        )
        if not isinstance(result, dict) or not result.get("verdict"):
            self._fallback += 1
            return None
        self._ok += 1
        return result

    def warmup(self, timeout_ms: int) -> bool:
        return self.judge("服务已经启动。", "服务已经启动。", timeout_ms) is not None

    def stats(self) -> dict[str, Any]:
        return {"calls": self._calls, "ok": self._ok, "fallback": self._fallback}


def _service_key() -> tuple[str, int, int] | None:
    if not bool(getattr(rt, "FACT_AUDIT_NLI", False)):
        return None
    directory = str(getattr(rt, "NLI_DIR", "") or "").strip()
    if not directory:
        return None
    return (
        directory,
        int(getattr(rt, "NLI_THREADS", 4)),
        int(getattr(rt, "NLI_MAX_LENGTH", 256)),
    )


def _load_service(directory: str, threads: int, max_length: int) -> NliService | None:
    if not model_ready(directory):
        logger.warning("nli enabled but model files are missing in %s", directory)
        return None
    try:
        model = NliModel(Path(directory).expanduser(), max_length=max_length, threads=threads)
        service = NliService(model)
        logger.info("nli model=%s dir=%s threads=%s", service.name, directory, threads)
        return service
    except Exception as exc:  # noqa: BLE001 - keep requests up
        logger.warning("nli model load failed: %s", exc)
        return None


_SERVICE = onnx_support.LazyService(label="nli", key_fn=_service_key, loader=_load_service)
_WARMUP_LOCK = threading.Lock()
_WARMUP: dict[tuple[str, int, int], dict[str, Any]] = {}


def get_service() -> NliService | None:
    return _SERVICE.get()


def judge(premise: str, hypothesis: str) -> dict[str, Any] | None:
    """Return an NLI verdict, or None so fact audit can use the chat model."""
    service = get_service()
    if service is None:
        return None
    timeout = int(getattr(rt, "NLI_TIMEOUT_MS", 1500))
    return service.judge(premise, hypothesis, max(50, timeout))


def _record_warmup(key: tuple[str, int, int], ok: bool, elapsed_ms: float, error: str = "") -> None:
    with _WARMUP_LOCK:
        _WARMUP[key] = {
            "ok": ok,
            "elapsed_ms": round(elapsed_ms, 1),
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "error": error,
        }


def warmup() -> dict[str, Any]:
    key = _service_key()
    if key is None:
        return status()
    started = time.perf_counter()
    service = get_service()
    if service is None:
        _record_warmup(key, False, (time.perf_counter() - started) * 1000.0, "model_unavailable")
        logger.warning("nli warmup skipped: model unavailable")
        return status()
    timeout = int(getattr(rt, "NLI_TIMEOUT_MS", 1500))
    ok = service.warmup(max(50, timeout))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _record_warmup(key, ok, elapsed_ms, "" if ok else "warmup_failed")
    if ok:
        logger.info("nli warmup ready elapsed_ms=%.1f", elapsed_ms)
    else:
        logger.warning("nli warmup failed elapsed_ms=%.1f", elapsed_ms)
    return status()


def status() -> dict[str, Any]:
    enabled = bool(getattr(rt, "FACT_AUDIT_NLI", False))
    directory = str(getattr(rt, "NLI_DIR", "") or "").strip()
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
        "timeout_ms": int(getattr(rt, "NLI_TIMEOUT_MS", 1500)),
        "max_length": int(getattr(rt, "NLI_MAX_LENGTH", 256)),
        "threads": int(getattr(rt, "NLI_THREADS", 4)),
        "warmup": warm,
        "stats": service.stats() if service is not None else {"calls": 0, "ok": 0, "fallback": 0},
    }
