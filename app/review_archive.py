"""Cold rows lifted out of the review queue.

A pending row nobody decides within the TTL stops being a queue row: it leaves
`review_item`, so the gate stops holding its memory and the live table stays
small. Nothing is thrown away. The row moves to `review_archive` in the same
SQLite file, keeping the columns of the live row plus when it left and why.
Restore puts it back as pending and restarts its clock; forget drops the archive
row and leaves the memory alone.

Same file on purpose: one backup and one permission story cover both tables, and
moving a row is a single transaction. The archive is the cold half of the queue,
not a second store.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app import audit_log, review_queue

logger = logging.getLogger("ai-memory-mcp")

_COLUMNS = (
    "id, review_id, memory_id, tool, status, scope_id, project, enters_search,"
    " created_at, updated_at, archived_at, reason, origin"
)


def expire(path: Path, hours: float, *, now: datetime | None = None, limit: int = 500) -> int:
    """Move pending rows older than `hours` into review_archive. Returns how many.

    `hours <= 0` turns the sweep off. Age is measured from `updated_at`, not
    `created_at`: a daily summary that replaces the same id moves the row back to
    pending without touching `created_at`, and that row has just re-entered the
    queue. The memory is not touched: a write that staging held back stays
    staged and stays out of search, and one that was waiting only because of the
    gate becomes visible again.
    """
    if hours <= 0 or limit <= 0:
        return 0
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    stamp = audit_log.stamp(moment)
    cutoff = audit_log.stamp(moment - timedelta(hours=float(hours)))
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT id FROM review_item
                WHERE status = 'pending' AND updated_at < ?
                ORDER BY updated_at, id
                LIMIT ?
                """,
                (cutoff, int(limit)),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            if not ids:
                connection.execute("COMMIT")
                return 0
            marks = ",".join("?" * len(ids))
            # nosemgrep
            connection.execute(
                f"""
                INSERT INTO review_archive (
                    review_id, memory_id, tool, status, scope_id, project, enters_search,
                    created_at, updated_at, archived_at, reason, origin
                )
                SELECT id, memory_id, tool, status, scope_id, project, enters_search,
                       created_at, updated_at, ?, 'expired', origin
                FROM review_item WHERE id IN ({marks})
                """,
                [stamp, *ids],
            )
            # nosemgrep
            connection.execute(f"DELETE FROM review_item WHERE id IN ({marks})", ids)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("review archive expire failed", exc_info=True)
        return 0
    review_queue.invalidate()
    return len(ids)


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    tool: str = "",
    project: str = "",
    user_id: str = "",
) -> dict[str, Any]:
    """Newest archive entry first. A missing database reads as an empty page.

    `status` is not a filter: every archived row was pending when it left.
    """
    size = audit_log.page_size(page_size)
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (("tool", tool), ("project", project), ("scope_id", user_id)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where, bound = audit_log.where(clauses, params)
    try:
        connection = audit_log.connect(path)
        try:
            total = int(
                # nosemgrep
                connection.execute(f"SELECT COUNT(*) FROM review_archive{where}", bound).fetchone()[
                    0
                ]
            )
            current, pages, offset = audit_log.window(total, page, size)
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT {_COLUMNS}
                FROM review_archive{where}
                ORDER BY archived_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*bound, size, offset],
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review archive list failed", exc_info=True)
        return audit_log.empty_listing(size)
    return {
        "records": [_row(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def restore(path: Path, archive_id: int, *, now: datetime | None = None) -> tuple[bool, str | None]:
    """Put one archived row back as pending, restarting its clock.

    Returns (ok, error). Refuses when that memory is already in the queue, so a
    restore cannot overwrite a newer decision. Only after the new queue row is in
    place does the archive row go away, in the same transaction.
    """
    if archive_id <= 0:
        return False, "archive id required"
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    stamp = audit_log.stamp(moment)
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM review_archive WHERE id = ?", (int(archive_id),)
            ).fetchone()
            if row is None:
                connection.execute("ROLLBACK")
                return False, "archive row not found"
            taken = connection.execute(
                "SELECT id FROM review_item WHERE memory_id = ?", (row["memory_id"],)
            ).fetchone()
            if taken is not None:
                connection.execute("ROLLBACK")
                return False, "memory already in the review queue"
            connection.execute(
                """
                INSERT INTO review_item (
                    created_at, updated_at, tool, memory_id, status, scope_id, project,
                    enters_search, origin
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    stamp,
                    stamp,
                    row["tool"],
                    row["memory_id"],
                    row["scope_id"],
                    row["project"],
                    int(row["enters_search"]),
                    row["origin"],
                ),
            )
            connection.execute("DELETE FROM review_archive WHERE id = ?", (int(archive_id),))
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("review archive restore failed", exc_info=True)
        return False, "restore failed"
    review_queue.invalidate()
    return True, None


def forget(path: Path, archive_id: int) -> bool:
    """Drop one archive row for good. The memory itself is not touched."""
    if archive_id <= 0:
        return False
    try:
        connection = audit_log.connect(path)
        try:
            cursor = connection.execute(
                "DELETE FROM review_archive WHERE id = ?", (int(archive_id),)
            )
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review archive delete failed", exc_info=True)
        return False
    return cursor.rowcount == 1


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "review_id": int(row["review_id"]),
        "memory_id": row["memory_id"],
        "tool": row["tool"],
        "status": row["status"],
        "scope_id": row["scope_id"],
        "project": row["project"],
        "enters_search": bool(row["enters_search"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
        "reason": row["reason"],
        "origin": row["origin"],
    }
