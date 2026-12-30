"""Shared ONNX Runtime loading, bounded inference, and window helpers.

AstrLink Guard, local rerank, prompt-injection marking, and fact-audit NLI all load local ONNX
weights with the same layout (one `.onnx` file plus `tokenizer.json`) and must
never fail the caller when the model is missing, busy, slow, or broken. Model
construction stays a small factory here; each feature keeps its own scoring
strategy and product-level fallback.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

logger = logging.getLogger("ai-memory-mcp")

T = TypeVar("T")

DEFAULT_OVERLAP = 512


def model_file(directory: Path, names: Sequence[str]) -> Path | None:
    """First existing weight file from `names`, in preference order."""
    for name in names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def model_ready(
    directory: str | Path,
    *,
    model_names: Sequence[str],
    tokenizer_file: str = "tokenizer.json",
) -> bool:
    """True when the directory has one accepted weight file and its tokenizer."""
    text = str(directory).strip()
    if not text:
        return False
    path = Path(text).expanduser()
    if not path.is_dir() or model_file(path, model_names) is None:
        return False
    return not tokenizer_file or (path / tokenizer_file).is_file()


def open_tokenizer(path: Path) -> Any:
    from tokenizers import Tokenizer

    return Tokenizer.from_file(str(path))


@dataclass(frozen=True)
class OnnxSession:
    """Factory product shared by local ONNX model wrappers."""

    np: Any
    session: Any
    input_names: frozenset[str]
    output_names: tuple[str, ...]
    model_path: Path

    def run_logits(
        self, input_ids: Any, attention_mask: Any, token_type_ids: Any | None = None
    ) -> Any:
        """Run one batch, adding token_type_ids only when the graph asks for it."""
        feed: dict[str, Any] = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = (
                token_type_ids if token_type_ids is not None else self.np.zeros_like(input_ids)
            )
        names = ["logits"] if "logits" in self.output_names else None
        return self.session.run(names, feed)[0]


def open_session(model_path: Path, *, threads: int | None = 4) -> OnnxSession:
    """Build a CPU ONNX Runtime session. `threads=None` keeps ORT defaults."""
    import numpy as np
    import onnxruntime as ort

    options = ort.SessionOptions()
    if threads is not None:
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(model_path),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    return OnnxSession(
        np=np,
        session=session,
        input_names=frozenset(item.name for item in session.get_inputs()),
        output_names=tuple(item.name for item in session.get_outputs()),
        model_path=model_path,
    )


def window_bounds(
    count: int, *, window: int, overlap: int = DEFAULT_OVERLAP
) -> list[tuple[int, int]]:
    """Half-open token windows. The last window always reaches `count`."""
    if count <= 0:
        return []
    window = max(1, int(window))
    if count <= window:
        return [(0, count)]
    overlap = max(0, min(int(overlap), window - 1))
    stride = max(1, window - overlap)
    bounds: list[tuple[int, int]] = []
    start = 0
    while start < count:
        end = min(count, start + window)
        bounds.append((start, end))
        if end == count:
            break
        start += stride
    return bounds


class BoundedRunner:
    """Run one synchronous strategy with busy-skip and timeout.

    A busy session, timeout, or exception logs one warning and returns None so
    the caller can fall back to its deterministic product behaviour.
    """

    def __init__(self, label: str, *, metric_kind: str | None = None) -> None:
        self._label = label
        self._metric_kind = metric_kind
        self._busy = threading.Lock()
        self._stats_lock = threading.Lock()
        self._stats = {
            "calls": 0,
            "ok": 0,
            "busy": 0,
            "timeout": 0,
            "error": 0,
            "total_ms": 0.0,
            "last_ms": 0.0,
            "max_ms": 0.0,
            "last_outcome": "",
        }

    def _record_stats(self, outcome: str, elapsed_ms: float) -> None:
        with self._stats_lock:
            self._stats["calls"] += 1
            self._stats[outcome] += 1
            self._stats["total_ms"] += elapsed_ms
            self._stats["last_ms"] = elapsed_ms
            self._stats["max_ms"] = max(float(self._stats["max_ms"]), elapsed_ms)
            self._stats["last_outcome"] = outcome

    def stats(self) -> dict[str, Any]:
        with self._stats_lock:
            snapshot = dict(self._stats)
        calls = int(snapshot["calls"])
        snapshot["avg_ms"] = round(float(snapshot["total_ms"]) / calls, 2) if calls else 0.0
        snapshot["total_ms"] = round(float(snapshot["total_ms"]), 2)
        snapshot["last_ms"] = round(float(snapshot["last_ms"]), 2)
        snapshot["max_ms"] = round(float(snapshot["max_ms"]), 2)
        return snapshot

    def _record_metric(
        self, outcome: str, elapsed_ms: float, tags: Mapping[str, str] | None
    ) -> None:
        if not self._metric_kind:
            return
        try:
            from app import metrics

            metrics.record_onnx(self._metric_kind, outcome, elapsed_ms, tags=tags)
        except Exception:
            logger.debug("onnx metric record failed", exc_info=True)

    def run(
        self,
        work: Callable[[], T],
        *,
        timeout_ms: int,
        wait_ms: int = 0,
        tags: Mapping[str, str] | None = None,
    ) -> T | None:
        if wait_ms > 0:
            acquired = self._busy.acquire(timeout=max(0, int(wait_ms)) / 1000.0)
        else:
            acquired = self._busy.acquire(blocking=False)
        if not acquired:
            logger.warning("%s skipped: previous run still busy", self._label)
            self._record_stats("busy", 0.0)
            self._record_metric("busy", 0.0, tags)
            return None
        result: dict[str, Any] = {}

        def runner() -> None:
            try:
                result["value"] = work()
            except Exception as exc:  # noqa: BLE001 - fallback is required
                result["error"] = exc
            finally:
                self._busy.release()

        started = time.perf_counter()
        thread = threading.Thread(target=runner, name=f"ai-memory-{self._label}", daemon=True)
        thread.start()
        thread.join(max(1, int(timeout_ms)) / 1000.0)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if thread.is_alive():
            logger.warning("%s timed out after %.1f ms", self._label, elapsed_ms)
            self._record_stats("timeout", elapsed_ms)
            self._record_metric("timeout", elapsed_ms, tags)
            return None
        if "error" in result:
            logger.warning("%s failed: %s", self._label, type(result["error"]).__name__)
            self._record_stats("error", elapsed_ms)
            self._record_metric("error", elapsed_ms, tags)
            return None
        self._record_stats("ok", elapsed_ms)
        self._record_metric("ok", elapsed_ms, tags)
        return result.get("value")


class LazyService[T]:
    """Lazy singleton keyed by (directory, threads, max_length)."""

    def __init__(
        self,
        *,
        label: str,
        key_fn: Callable[[], tuple[str, int, int] | None],
        loader: Callable[[str, int, int], T | None],
    ) -> None:
        self._label = label
        self._key_fn = key_fn
        self._loader = loader
        self._lock = threading.Lock()
        self._cached: tuple[tuple[str, int, int], T | None] | None = None

    def get(self) -> T | None:
        key = self._key_fn()
        if key is None:
            return None
        with self._lock:
            if self._cached is not None and self._cached[0] == key:
                return self._cached[1]
            service = self._loader(*key)
            self._cached = (key, service)
            return service

    def peek(self) -> T | None:
        """Cached service for the current settings, never loads weights."""
        key = self._key_fn()
        if key is None:
            return None
        with self._lock:
            if self._cached is not None and self._cached[0] == key:
                return self._cached[1]
        return None

    def reset(self) -> None:
        with self._lock:
            self._cached = None

    @property
    def label(self) -> str:
        return self._label
