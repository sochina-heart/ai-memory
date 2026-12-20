"""Optional local ONNX prompt-injection detector (mark only).

Write and retrieval stages are independent switches, both off by default.
Detection never rejects, rewrites, hides, or reorders a memory. A hit records a
risk level and score and attaches non-blocking marker fields to the memory or
search hit. Missing models, runtime errors, timeouts, and a busy session all
fall back to no marking. This module is separate from AstrLink Guard, which
continues to handle credential redaction only.
"""

from __future__ import annotations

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

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = ("model_quantized.onnx", "model_int8.onnx", "model.onnx")
_TOKENIZER_FILE = "tokenizer.json"
_CONFIG_FILE = "config.json"
_BATCH_SIZE = 8
_WINDOW_OVERLAP = 512
_KEEP_ROWS = 20_000
_STAGES = frozenset({"write", "search"})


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
        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:  # pragma: no cover - dependency is in pyproject
            raise RuntimeError(
                "onnxruntime, tokenizers and numpy are required for injection detection"
            ) from exc
        if not model_ready(directory):
            raise RuntimeError(
                f"injection model directory must contain model_quantized.onnx/model.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = _model_file(directory)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"injection model missing in {directory}")
        self._tokenizer = Tokenizer.from_file(str(directory / _TOKENIZER_FILE))
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._np = np
        self._session = session
        self._input_names = {item.name for item in session.get_inputs()}
        self._output_names = [item.name for item in session.get_outputs()]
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
        np = self._np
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
            feed: dict[str, Any] = {"input_ids": input_ids, "attention_mask": attention}
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.zeros_like(input_ids)
            output_names = ["logits"] if "logits" in self._output_names else None
            raw = self._session.run(output_names, feed)[0]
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
    """Serializes ONNX runs and bounds the wait with a timeout."""

    def __init__(self, model: InjectionModel) -> None:
        self._model = model
        self.name = model.name
        self._busy = threading.Lock()

    def scan(
        self, texts: Sequence[str], *, timeout_ms: int
    ) -> list[Detection | None] | None:
        if not texts:
            return []
        if not self._busy.acquire(blocking=False):
            logger.warning("injection detection skipped: previous run still busy")
            return None
        result: dict[str, Any] = {}

        def work() -> None:
            try:
                result["detections"] = self._model.detect_many(texts)
            except Exception as exc:  # noqa: BLE001 - detection must not break callers
                result["error"] = exc
            finally:
                self._busy.release()

        started = time.perf_counter()
        worker = threading.Thread(target=work, name="ai-memory-injection-scan", daemon=True)
        worker.start()
        worker.join(max(1, int(timeout_ms)) / 1000.0)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if worker.is_alive():
            logger.warning(
                "injection detection timed out after %.1f ms; leaving text unmarked", elapsed_ms
            )
            return None
        if "error" in result:
            logger.warning(
                "injection detection failed: %s", type(result["error"]).__name__
            )
            return None
        detections = result.get("detections")
        if not isinstance(detections, list) or len(detections) != len(texts):
            logger.warning("injection detection returned an unexpected result shape")
            return None
        return detections


_SERVICE_LOCK = threading.Lock()
_SERVICE: tuple[tuple[str, int, int], InjectionService | None] | None = None


def get_service() -> InjectionService | None:
    global _SERVICE
    if not (
        bool(getattr(rt, "INJECTION_WRITE", False))
        or bool(getattr(rt, "INJECTION_SEARCH", False))
    ):
        return None
    directory = str(getattr(rt, "INJECTION_DIR", "") or "").strip()
    if not directory:
        return None
    threads = int(getattr(rt, "INJECTION_THREADS", 4))
    max_length = int(getattr(rt, "INJECTION_MAX_LENGTH", 2048))
    key = (directory, threads, max_length)
    with _SERVICE_LOCK:
        if _SERVICE is not None and _SERVICE[0] == key:
            return _SERVICE[1]
        service: InjectionService | None = None
        if model_ready(directory):
            try:
                service = InjectionService(
                    InjectionModel(
                        Path(directory).expanduser(), max_length=max_length, threads=threads
                    )
                )
                logger.info(
                    "injection model=%s dir=%s threads=%s", service.name, directory, threads
                )
            except Exception as exc:  # noqa: BLE001 - keep requests up
                logger.warning("injection model load failed: %s", exc)
        else:
            logger.warning(
                "injection detection enabled but model files are missing in %s", directory
            )
        _SERVICE = (key, service)
        return service


def reset_service() -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        _SERVICE = None


def _timeout_ms() -> int:
    return int(getattr(rt, "INJECTION_TIMEOUT_MS", 1500))


def scan_write(texts: Sequence[str]) -> list[Detection | None] | None:
    """Score text on the write path. None means disabled or unavailable."""
    if not bool(getattr(rt, "INJECTION_WRITE", False)):
        return None
    service = get_service()
    if service is None:
        return None
    return service.scan(texts, timeout_ms=_timeout_ms())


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
    detections = service.scan(texts, timeout_ms=_timeout_ms())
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