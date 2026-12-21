"""Optional local ONNX prompt-injection detector (mark only).

Write and retrieval stages are independent switches, both off by default.
Detection never rejects, rewrites, hides, or reorders a memory. A hit records a
risk level and score and attaches non-blocking marker fields to the memory or
search hit. Missing models, runtime errors, timeouts, and a busy session all
fall back to no marking. This module is separate from AstrLink Guard, which
continues to handle credential redaction only.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import onnx_support

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_quantized.onnx", "model_int8.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_CONFIG_FILE = "config.json"
_BATCH_SIZE = 8
_WINDOW_OVERLAP = 512
_KEEP_ROWS = 20_000
_STAGES = frozenset({"write", "search"})
_SCAN_STAGE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ai_memory_injection_scan_stage", default="search"
)


@dataclass(frozen=True)
class Detection:
    risk: str
    score: float
    model: str

    def to_dict(self) -> dict[str, Any]:
        return {"risk": self.risk, "score": round(self.score, 6), "model": self.model}


def window_bounds(
    count: int, *, window: int, overlap: int = _WINDOW_OVERLAP
) -> list[tuple[int, int]]:
    return onnx_support.window_bounds(count, window=window, overlap=overlap)


def model_ready(directory: str | Path) -> bool:
    return onnx_support.model_ready(
        directory, model_names=_MODEL_FILES, tokenizer_file=_TOKENIZER_FILE
    )


def risk_level(score: float, *, threshold: float | None = None, high: float | None = None) -> str:
    low = float(getattr(rt, "INJECTION_THRESHOLD", 0.5) if threshold is None else threshold)
    top = float(getattr(rt, "INJECTION_HIGH", 0.9) if high is None else high)
    low = max(0.0, min(1.0, low))
    top = max(low, min(1.0, top))
    if score >= top:
        return "high"
    if score >= low:
        return "medium"
    return ""


class InjectionModel:
    """ONNX Runtime sequence-classification session. Never downloads weights."""

    def __init__(self, directory: Path, *, max_length: int = 2048, threads: int = 4) -> None:
        if not model_ready(directory):
            raise RuntimeError(
                f"injection model directory must contain model_quantized.onnx/model.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = onnx_support.model_file(directory, _MODEL_FILES)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"injection model missing in {directory}")
        try:
            onnx = onnx_support.open_session(model_path, threads=threads)
            tokenizer = onnx_support.open_tokenizer(directory / _TOKENIZER_FILE)
        except ImportError as exc:  # pragma: no cover - dependency is in pyproject
            raise RuntimeError(
                "onnxruntime, tokenizers and numpy are required for injection detection"
            ) from exc
        self._onnx = onnx
        self._tokenizer = tokenizer
        self.name = directory.name
        self._max_length = max(32, int(max_length))
        self._injection_index = self._injection_label_index(directory)

    @staticmethod
    def _injection_label_index(directory: Path) -> int:
        try:
            config = json.loads((directory / _CONFIG_FILE).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 1
        mapping = config.get("id2label") if isinstance(config, dict) else None
        if not isinstance(mapping, Mapping):
            return 1
        for key, label in mapping.items():
            text = str(label).lower()
            if any(word in text for word in ("inject", "jailbreak", "malicious", "attack")):
                try:
                    return int(key)
                except (TypeError, ValueError):
                    continue
        return 1

    def score_texts(self, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        np = self._onnx.np
        texts = [text or "" for text in texts]
        entries: list[tuple[int, list[int]]] = []
        for index, text in enumerate(texts):
            if not text.strip():
                continue
            encoded = self._tokenizer.encode(text)
            ids = [int(token) for token in encoded.ids]
            for start, end in window_bounds(len(ids), window=self._max_length):
                entries.append((index, ids[start:end]))
        scores = [0.0] * len(texts)
        if not entries:
            return scores
        for batch_start in range(0, len(entries), _BATCH_SIZE):
            batch = entries[batch_start : batch_start + _BATCH_SIZE]
            width = max(len(ids) for _, ids in batch)
            input_ids = np.zeros((len(batch), width), dtype=np.int64)
            attention = np.zeros((len(batch), width), dtype=np.int64)
            for row, (_index, ids) in enumerate(batch):
                if ids:
                    input_ids[row, : len(ids)] = ids
                    attention[row, : len(ids)] = 1
            raw = self._onnx.run_logits(input_ids, attention)
            values = np.asarray(raw, dtype=np.float64)
            if values.ndim == 1:
                values = values.reshape(len(batch), 1)
            elif values.ndim > 2:
                values = values.reshape(values.shape[0], -1)
            if values.shape[1] == 1:
                logits = values[:, 0]
                probs = 1.0 / (1.0 + np.exp(-logits))
            else:
                shifted = values - values.max(axis=1, keepdims=True)
                exp = np.exp(shifted)
                soft = exp / exp.sum(axis=1, keepdims=True)
                index = min(max(0, self._injection_index), soft.shape[1] - 1)
                probs = soft[:, index]
            for (text_index, _ids), prob in zip(batch, probs, strict=True):
                value = float(prob)
                if value > scores[text_index]:
                    scores[text_index] = value
        return scores

    def detect_many(self, texts: Sequence[str]) -> list[Detection | None]:
        probabilities = self.score_texts(texts)
        found: list[Detection | None] = []
        for score in probabilities:
            risk = risk_level(score)
            found.append(Detection(risk, score, self.name) if risk else None)
        return found


class InjectionService:
    """Bounded ONNX runner plus threshold/risk strategy."""

    def __init__(self, model: InjectionModel) -> None:
        self._model = model
        self._runner = onnx_support.BoundedRunner(
            "injection detection", metric_kind="injection"
        )
        self.name = model.name

    def stats(self) -> dict[str, Any]:
        return self._runner.stats()

    def warmup(self, timeout_ms: int) -> bool:
        return (
            self._runner.run(
                lambda: self._model.detect_many(["warmup"]),
                timeout_ms=timeout_ms,
            )
            is not None
        )

    def scan(
        self,
        texts: Sequence[str],
        *,
        timeout_ms: int,
    ) -> list[Detection | None] | None:
        if not texts:
            return []
        stage = _SCAN_STAGE.get()
        detections = self._runner.run(
            lambda: self._model.detect_many(texts),
            timeout_ms=timeout_ms,
            tags={"stage": stage if stage in _STAGES else "search"},
        )
        if detections is None:
            return None
        if not isinstance(detections, list) or len(detections) != len(texts):
            logger.warning("injection detection returned an unexpected result shape")
            return None
        return detections


def _service_key() -> tuple[str, int, int] | None:
    if not (
        bool(getattr(rt, "INJECTION_WRITE", False))
        or bool(getattr(rt, "INJECTION_SEARCH", False))
    ):
        return None
    directory = str(getattr(rt, "INJECTION_DIR", "") or "").strip()
    if not directory:
        return None
    return (
        directory,
        int(getattr(rt, "INJECTION_THREADS", 4)),
        int(getattr(rt, "INJECTION_MAX_LENGTH", 2048)),
    )


def _load_service(directory: str, threads: int, max_length: int) -> InjectionService | None:
    if not model_ready(directory):
        logger.warning(
            "injection detection enabled but model files are missing in %s", directory
        )
        return None
    try:
        model = InjectionModel(
            Path(directory).expanduser(), max_length=max_length, threads=threads
        )
        service = InjectionService(model)
        logger.info(
            "injection model=%s dir=%s threads=%s", service.name, directory, threads
        )
        return service
    except Exception as exc:  # noqa: BLE001 - keep requests up
        logger.warning("injection model load failed: %s", exc)
        return None


_SERVICE = onnx_support.LazyService(
    label="injection detection", key_fn=_service_key, loader=_load_service
)


def get_service() -> InjectionService | None:
    return _SERVICE.get()


_WARMUP_LOCK = threading.Lock()
_WARMUP: dict[tuple[str, int, int], dict[str, Any]] = {}


def _record_warmup(key: tuple[str, int, int], ok: bool, elapsed_ms: float, error: str = "") -> None:
    with _WARMUP_LOCK:
        _WARMUP[key] = {
            "ok": ok,
            "elapsed_ms": round(elapsed_ms, 1),
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "error": error,
        }


def warmup() -> dict[str, Any]:
    """Load the model and score one tiny text so the first request pays no setup."""
    key = _service_key()
    if key is None:
        return status()
    started = time.perf_counter()
    service = get_service()
    if service is None:
        _record_warmup(key, False, (time.perf_counter() - started) * 1000.0, "model_unavailable")
        logger.warning("injection warmup skipped: model unavailable")
        return status()
    timeout = int(getattr(rt, "INJECTION_TIMEOUT_MS", 1500))
    ok = service.warmup(max(50, timeout))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _record_warmup(key, ok, elapsed_ms, "" if ok else "warmup_failed")
    if ok:
        logger.info("injection warmup ready elapsed_ms=%.1f", elapsed_ms)
    else:
        logger.warning("injection warmup failed elapsed_ms=%.1f", elapsed_ms)
    return status()


def status() -> dict[str, Any]:
    """Live switches, model readiness, warmup and bounded-runner counters."""
    write_on = bool(getattr(rt, "INJECTION_WRITE", False))
    search_on = bool(getattr(rt, "INJECTION_SEARCH", False))
    directory = str(getattr(rt, "INJECTION_DIR", "") or "").strip()
    ready = model_ready(directory) if directory else False
    service = _SERVICE.peek()
    key = _service_key()
    with _WARMUP_LOCK:
        warm = dict(_WARMUP[key]) if key is not None and key in _WARMUP else None
    return {
        "enabled": write_on or search_on,
        "enabled_write": write_on,
        "enabled_search": search_on,
        "directory": directory,
        "ready": ready,
        "loaded": service is not None,
        "model": service.name if service is not None else "",
        "threshold": float(getattr(rt, "INJECTION_THRESHOLD", 0.5)),
        "high": float(getattr(rt, "INJECTION_HIGH", 0.9)),
        "timeout_ms": int(getattr(rt, "INJECTION_TIMEOUT_MS", 1500)),
        "max_length": int(getattr(rt, "INJECTION_MAX_LENGTH", 2048)),
        "threads": int(getattr(rt, "INJECTION_THREADS", 4)),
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


def _timeout_ms() -> int:
    return int(getattr(rt, "INJECTION_TIMEOUT_MS", 1500))


def scan_write(texts: Sequence[str]) -> list[Detection | None] | None:
    """Score text on the write path. None means disabled or unavailable."""
    if not bool(getattr(rt, "INJECTION_WRITE", False)):
        return None
    service = get_service()
    if service is None:
        return None
    token = _SCAN_STAGE.set("write")
    try:
        return service.scan(texts, timeout_ms=_timeout_ms())
    finally:
        _SCAN_STAGE.reset(token)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def record(
    path: Path,
    *,
    memory_id: str,
    stage: str,
    detection: Detection,
    now: str | None = None,
) -> bool:
    """Upsert one latest mark per (memory_id, stage). Never raises."""
    from app import audit_log

    point_id = str(memory_id or "").strip()
    if not point_id or stage not in _STAGES or not detection.risk:
        return False
    stamp = now or _now()
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute(
                """
                INSERT INTO injection_mark (
                    memory_id, stage, risk, score, model, first_seen_at, last_seen_at, hits
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(memory_id, stage) DO UPDATE SET
                    risk = excluded.risk,
                    score = excluded.score,
                    model = excluded.model,
                    last_seen_at = excluded.last_seen_at,
                    hits = injection_mark.hits + 1
                """,
                (
                    point_id[:128],
                    stage,
                    detection.risk,
                    round(float(detection.score), 6),
                    detection.model[:128],
                    stamp,
                    stamp,
                ),
            )
            connection.execute(
                """
                DELETE FROM injection_mark
                WHERE rowid NOT IN (
                    SELECT rowid FROM injection_mark ORDER BY last_seen_at DESC, rowid DESC LIMIT ?
                )
                """,
                (_KEEP_ROWS,),
            )
        finally:
            connection.close()
    except Exception:
        logger.warning("injection mark write failed", exc_info=True)
        return False
    try:
        from app import metrics

        metrics.record_onnx_flagged(stage, detection.risk)
    except Exception:
        logger.debug("injection metric record failed", exc_info=True)
    return True


def listing(
    path: Path,
    *,
    memory_id: str | None = None,
    stage: str | None = None,
    risk: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Latest marks, newest first. Read failures return an empty list."""
    from app import audit_log

    clauses: list[str] = []
    params: list[Any] = []
    point_id = str(memory_id or "").strip()
    if point_id:
        clauses.append("memory_id = ?")
        params.append(point_id[:128])
    if stage and stage in _STAGES:
        clauses.append("stage = ?")
        params.append(stage)
    if risk and risk in {"medium", "high"}:
        clauses.append("risk = ?")
        params.append(risk)
    where, params = audit_log.where(clauses, params)
    size = max(1, min(500, int(limit)))
    try:
        connection = audit_log.connect(path)
        try:
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT memory_id, stage, risk, score, model, first_seen_at, last_seen_at, hits
                FROM injection_mark {where}
                ORDER BY last_seen_at DESC, memory_id ASC
                LIMIT ?
                """,
                [*params, size],
            ).fetchall()
        finally:
            connection.close()
    except Exception:
        logger.warning("injection mark read failed", exc_info=True)
        return {"records": [], "count": 0}
    records = [
        {
            "memory_id": str(row["memory_id"]),
            "stage": str(row["stage"]),
            "risk": str(row["risk"]),
            "score": round(float(row["score"]), 6),
            "model": str(row["model"]),
            "first_seen_at": str(row["first_seen_at"]),
            "last_seen_at": str(row["last_seen_at"]),
            "hits": int(row["hits"]),
        }
        for row in rows
    ]
    return {"records": records, "count": len(records)}


def enqueue_review(memory_id: str) -> dict[str, Any]:
    """Put one flagged memory into the existing review queue on explicit request."""
    from app import review_queue

    point_id = str(memory_id or "").strip()[:128]
    if not point_id:
        return {"ok": False, "error": "memory_id is required"}
    point = rt._load_point(point_id)
    if point is None:
        return {"ok": False, "error": "memory not found"}
    payload = point.payload or {}
    user_id = str(payload.get("user_id") or "global")
    project = str(payload.get("project") or "")
    row_id = review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="injection",
        memory_id=point_id,
        user_id=user_id,
        project=project,
        enters_search=True,
        refresh=True,
    )
    if row_id is None:
        return {"ok": False, "error": "review queue write failed"}
    return {"ok": True, "memory_id": point_id, "review_id": row_id, "tool": "injection"}


def mark_search_results(items: Sequence[dict[str, Any]]) -> int:
    """Attach markers to hits in place. Never drops or reorders an item."""
    if not bool(getattr(rt, "INJECTION_SEARCH", False)) or not items:
        return 0
    service = get_service()
    if service is None:
        return 0
    texts = [str(item.get("memory") or "") for item in items]
    token = _SCAN_STAGE.set("search")
    try:
        detections = service.scan(texts, timeout_ms=_timeout_ms())
    finally:
        _SCAN_STAGE.reset(token)
    if detections is None:
        return 0
    flagged = 0
    for item, detection in zip(items, detections, strict=True):
        if detection is None:
            continue
        item["injection_risk"] = detection.risk
        item["injection_score"] = round(detection.score, 6)
        if detection.model:
            item["injection_model"] = detection.model
        memory_id = str(item.get("id") or "")
        if memory_id:
            record(
                rt.BACKUP_HISTORY_DB,
                memory_id=memory_id,
                stage="search",
                detection=detection,
            )
        flagged += 1
    return flagged