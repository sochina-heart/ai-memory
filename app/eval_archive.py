"""One file and one row for each question set and each scoring run.

The scorer still reads data/eval-questions.json and data/eval-recall-report.json.
Those stay the latest copy. Every finished pass also lands in a subdirectory,
named with the row id, and the row stores that path.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import sqlite_store

_LOCK = threading.Lock()
_LIST_LIMIT = 50
_QUESTION_DIR = "questions"
_REPORT_DIR = "reports"


def _directory() -> Path:
    from app import eval_recall

    return eval_recall.directory()


def _questions_file() -> Path:
    from app import eval_recall

    return eval_recall.questions_path()


def _report_file() -> Path:
    from app import eval_recall

    return eval_recall.report_path()


def _now() -> str:
    from app.eval_recall import _now as stamp

    return stamp()


def _stored_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(rt.ROOT))
    except ValueError:
        return str(resolved)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _connect() -> sqlite3.Connection:
    connection = sqlite_store.connect(str(rt.BACKUP_HISTORY_DB))
    connection.row_factory = sqlite3.Row
    return connection


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _copy(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_suffix(".json.tmp")
    temporary.write_bytes(source.read_bytes())
    temporary.replace(dest)


def _insert_question(connection: sqlite3.Connection, body: dict[str, Any]) -> int:
    items = body.get("items")
    count = len(items) if isinstance(items, list) else _int(body.get("count"))
    created = _text(body.get("generated_at")) or _now()
    cursor = connection.execute(
        """
        INSERT INTO eval_question_set (
            created_at, path, count, llm_model, llm_profile,
            overlap_violations, collection, points
        ) VALUES (?, '', ?, ?, ?, ?, ?, ?)
        """,
        (
            created,
            count,
            _text(body.get("llm_model")),
            _text(body.get("llm_profile")),
            _int(body.get("overlap_violations")),
            _text(body.get("collection")),
            _int(body.get("points")),
        ),
    )
    row_id = int(cursor.lastrowid or 0)
    dest = _directory() / _QUESTION_DIR / f"{row_id}.json"
    try:
        _copy(_questions_file(), dest)
    except OSError:
        connection.execute("DELETE FROM eval_question_set WHERE id = ?", (row_id,))
        raise
    connection.execute(
        "UPDATE eval_question_set SET path = ? WHERE id = ?",
        (_stored_path(dest), row_id),
    )
    return row_id


def _insert_run(
    connection: sqlite3.Connection, body: dict[str, Any], question_set_id: int | None
) -> int:
    created = _text(body.get("ran_at")) or _now()
    cursor = connection.execute(
        """
        INSERT INTO eval_recall_run (
            created_at, path, question_set_id, recall_at_5, top1, misses,
            queries, median_ms, p99_ms, abstain_empty, abstain_queries
        ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            created,
            question_set_id,
            _float(body.get("recall_at_5")),
            _float(body.get("top1")),
            _int(body.get("misses")),
            _int(body.get("queries")),
            _float(body.get("median_ms")),
            _float(body.get("p99_ms")),
            _int(body.get("abstain_empty")),
            _int(body.get("abstain_queries")),
        ),
    )
    row_id = int(cursor.lastrowid or 0)
    dest = _directory() / _REPORT_DIR / f"{row_id}.json"
    try:
        _copy(_report_file(), dest)
    except OSError:
        connection.execute("DELETE FROM eval_recall_run WHERE id = ?", (row_id,))
        raise
    connection.execute(
        "UPDATE eval_recall_run SET path = ? WHERE id = ?",
        (_stored_path(dest), row_id),
    )
    return row_id


def _latest_question_id(connection: sqlite3.Connection) -> int | None:
    row = connection.execute("SELECT MAX(id) AS id FROM eval_question_set").fetchone()
    if row is None or row["id"] is None:
        return None
    return int(row["id"])


def archive_questions() -> None:
    """Copy the live question file. A storage error must not fail the job."""
    try:
        source = _questions_file()
        body = _load(source)
        if body is None:
            return
        with _LOCK:
            connection = _connect()
            try:
                _insert_question(connection, body)
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval question archive failed")


def archive_run() -> None:
    """Copy the live report and point it at the newest question set."""
    try:
        source = _report_file()
        body = _load(source)
        if body is None:
            return
        with _LOCK:
            connection = _connect()
            try:
                question_id = _latest_question_id(connection)
                if question_id is None:
                    questions = _load(_questions_file())
                    if questions is not None:
                        question_id = _insert_question(connection, questions)
                _insert_run(connection, body, question_id)
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval run archive failed")


def _question_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "path": row["path"],
        "count": int(row["count"]),
        "llm_model": row["llm_model"],
        "llm_profile": row["llm_profile"],
        "overlap_violations": int(row["overlap_violations"]),
        "collection": row["collection"],
        "points": int(row["points"]),
    }


def _report_path(stored: str) -> Path:
    path = Path(stored)
    return path if path.is_absolute() else rt.ROOT / path


def _embed_model(stored: str) -> str:
    body = _load(_report_path(stored))
    return _text(body.get("embed_model")) if body else ""


def _run_row(row: sqlite3.Row) -> dict[str, Any]:
    path = str(row["path"] or "")
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "path": path,
        "question_set_id": row["question_set_id"],
        "recall_at_5": row["recall_at_5"],
        "top1": row["top1"],
        "misses": row["misses"],
        "queries": row["queries"],
        "median_ms": row["median_ms"],
        "p99_ms": row["p99_ms"],
        "abstain_empty": row["abstain_empty"],
        "abstain_queries": row["abstain_queries"],
        "embed_model": _embed_model(path),
    }


def question_sets() -> list[dict[str, Any]]:
    """Newest first. The first look also files the question set already on disk."""
    try:
        with _LOCK:
            connection = _connect()
            try:
                if _latest_question_id(connection) is None:
                    body = _load(_questions_file())
                    if body is not None:
                        _insert_question(connection, body)
                rows = connection.execute(
                    """
                    SELECT id, created_at, path, count, llm_model, llm_profile,
                           overlap_violations, collection, points
                    FROM eval_question_set
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (_LIST_LIMIT,),
                ).fetchall()
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval question list failed")
        return []
    return [_question_row(row) for row in rows]


def runs() -> list[dict[str, Any]]:
    """Newest first. The first look also files the report already on disk."""
    try:
        with _LOCK:
            connection = _connect()
            try:
                existing = connection.execute(
                    "SELECT MAX(id) AS id FROM eval_recall_run"
                ).fetchone()
                if existing is None or existing["id"] is None:
                    body = _load(_report_file())
                    if body is not None:
                        question_id = _latest_question_id(connection)
                        if question_id is None:
                            questions = _load(_questions_file())
                            if questions is not None:
                                question_id = _insert_question(connection, questions)
                        _insert_run(connection, body, question_id)
                rows = connection.execute(
                    """
                    SELECT id, created_at, path, question_set_id, recall_at_5, top1,
                           misses, queries, median_ms, p99_ms, abstain_empty, abstain_queries
                    FROM eval_recall_run
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (_LIST_LIMIT,),
                ).fetchall()
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval run list failed")
        return []
    return [_run_row(row) for row in rows]
