"""Review rows for distill, evolve, daily summary, and absorb.

The activity journal does not store these. The row keeps the tool name, memory
id, status, and time. The body stays in Qdrant and is read with memory_get.
Writes are best-effort: a database error must not fail the product write.

This module owns the live queue only. A pending row that ages out is moved to
`review_archive` by `app.review_archive`, which also lists, restores, and drops
archived rows.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import audit_log, data_origin, policy

logger = logging.getLogger("ai-memory-mcp")

_TOOLS = frozenset(policy.REVIEW_TOOLS)
_STATUSES = frozenset(policy.REVIEW_STATUSES)
_HELD = frozenset({"pending", "rejected"})
_ID_CAP = 128

_cache_lock = threading.Lock()
_held_cache: tuple[str, frozenset[str]] | None = None


def enqueue(
    path: Path,
    *,
    tool: str,
    memory_id: str,
    user_id: str,
    project: str,
    enters_search: bool = True,
    now: datetime | None = None,
    refresh: bool = False,
    origin: str | None = None,
) -> int | None:
    """Insert a pending row. An existing row is left alone unless refresh is set.

    refresh moves that memory back to pending. Used when a daily summary replaces
    the same id. `enters_search` records whether accepting this row can put the
    memory into default retrieval at all; a daily summary cannot, because the
    summary layer stays out of ranked search. `origin` says who wrote the row and
    defaults to `data_origin.current()` so a test run stamps itself. Returns the
    row id, or None when the tool or id is rejected or the database write fails.
    """
    tool_name = tool if tool in _TOOLS else ""
    point_id = (memory_id or "").strip()[:_ID_CAP]
    if not tool_name or not point_id:
        return None
    marker = origin if origin in data_origin.ALL else data_origin.current()
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    stamp = audit_log.stamp(moment)
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO review_item (
                    created_at, updated_at, tool, memory_id, status, scope_id, project,
                    enters_search, origin
                ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    tool = excluded.tool,
                    status = 'pending',
                    scope_id = excluded.scope_id,
                    project = excluded.project,
                    enters_search = excluded.enters_search,
                    origin = excluded.origin
                WHERE ? = 1
                """,
                (
                    stamp,
                    stamp,
                    tool_name,
                    point_id,
                    (user_id or "global")[:256],
                    (project or "")[:256],
                    1 if enters_search else 0,
                    marker,
                    1 if refresh else 0,
                ),
            )
            connection.execute("COMMIT")
            invalidate()
            if cursor.lastrowid:
                return int(cursor.lastrowid)
            found = connection.execute(
                "SELECT id FROM review_item WHERE memory_id = ?",
                (point_id,),
            ).fetchone()
            return int(found["id"]) if found is not None else None
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("review queue write failed", exc_info=True)
        return None


def get(path: Path, memory_id: str) -> dict[str, Any] | None:
    """One row by memory id. A missing database reads as no row."""
    point_id = (memory_id or "").strip()
    if not point_id:
        return None
    try:
        connection = audit_log.connect(path)
        try:
            row = connection.execute(
                """
                SELECT id, created_at, updated_at, tool, memory_id, status, scope_id, project,
                       enters_search, origin
                FROM review_item WHERE memory_id = ?
                """,
                (point_id,),
            ).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review queue read failed", exc_info=True)
        return None
    return _row(row) if row is not None else None


def set_status(
    path: Path,
    memory_id: str,
    status: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Move one existing row to accepted or rejected. Does not insert."""
    point_id = (memory_id or "").strip()
    if status not in _STATUSES or status == "pending" or not point_id:
        return False
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        connection = audit_log.connect(path)
        try:
            cursor = connection.execute(
                """
                UPDATE review_item SET status = ?, updated_at = ? WHERE memory_id = ?
                """,
                (status, audit_log.stamp(moment), point_id),
            )
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review queue status failed", exc_info=True)
        return False
    if cursor.rowcount != 1:
        return False
    invalidate()
    return True


def is_held(path: Path, memory_id: str) -> bool:
    """True when this id is pending or rejected. A database error is not held."""
    point_id = (memory_id or "").strip()
    if not point_id:
        return False
    return point_id in held_ids(path)


def held_ids(path: Path) -> frozenset[str]:
    """Ids that stay out of default retrieval while the gate is on.

    The set is cached until the next enqueue or status change. A read failure
    returns an empty set and is not cached, so a later read can try again.
    """
    global _held_cache
    key = str(path)
    with _cache_lock:
        if _held_cache is not None and _held_cache[0] == key:
            return _held_cache[1]
    try:
        connection = audit_log.connect(path)
        try:
            rows = connection.execute(
                "SELECT memory_id FROM review_item "
                "WHERE status IN ('pending', 'rejected') AND tool NOT IN ('pii', 'fact_audit')"
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review queue held-id read failed", exc_info=True)
        return frozenset()
    found = frozenset(str(row["memory_id"]) for row in rows if row["memory_id"])
    with _cache_lock:
        _held_cache = (key, found)
    return found


def pending_count(path: Path) -> int | None:
    """Pending review rows. None when the database cannot be read."""
    try:
        connection = audit_log.connect(path)
        try:
            row = connection.execute(
                "SELECT COUNT(*) FROM review_item WHERE status = 'pending'"
            ).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review queue depth failed", exc_info=True)
        return None
    return int(row[0]) if row is not None else 0


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    tool: str = "",
    status: str = "",
    project: str = "",
    user_id: str = "",
) -> dict[str, Any]:
    """Newest update first. A missing database reads as an empty page.

    Rows have no body column. Callers read the text with memory_get.
    """
    size = audit_log.page_size(page_size)
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("tool", tool),
        ("status", status),
        ("project", project),
        ("scope_id", user_id),
    ):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where, bound = audit_log.where(clauses, params)
    try:
        connection = audit_log.connect(path)
        try:
            total = int(
                # nosemgrep
                connection.execute(f"SELECT COUNT(*) FROM review_item{where}", bound).fetchone()[0]
            )
            current, pages, offset = audit_log.window(total, page, size)
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT id, created_at, updated_at, tool, memory_id, status, scope_id, project,
                       enters_search, origin
                FROM review_item{where}
                ORDER BY updated_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*bound, size, offset],
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("review queue list failed", exc_info=True)
        return audit_log.empty_listing(size)
    return {
        "records": [_row(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def invalidate() -> None:
    """Drop the cached held-id set. Called after any queue write."""
    global _held_cache
    with _cache_lock:
        _held_cache = None


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "tool": row["tool"],
        "memory_id": row["memory_id"],
        "status": row["status"],
        "scope_id": row["scope_id"],
        "project": row["project"],
        "enters_search": bool(row["enters_search"]),
        "origin": row["origin"],
    }
