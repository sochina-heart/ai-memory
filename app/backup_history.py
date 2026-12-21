"""One SQLite row per backup attempt, read by the maintenance page.

The table lives in `AI_MEMORY_SQLITE_PATH` (default `data/ai-memory.sqlite`) and uses an
auto-increment id. A history write is best-effort: a backup must never fail
because its audit row could not be stored.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from app import audit_log

logger = logging.getLogger("ai-memory-mcp")

_LIST_COLUMNS = "id, started_at, finished_at, reason, ok, target, name, bytes, count, error"
_DETAIL_COLUMNS = f"{_LIST_COLUMNS}, local, remote"
_SEARCH_COLUMNS = ("started_at", "finished_at", "reason", "target", "name")
_MATCH_COLUMNS = frozenset({"reason", "target"})


def record(
    path: Path,
    *,
    started_at: datetime,
    finished_at: datetime,
    reason: str,
    ok: bool,
    target: str,
    name: str = "",
    bytes: int = 0,
    count: int = 0,
    local: str = "",
    remote: str = "",
    error: str = "",
) -> int | None:
    """Insert one attempt and return its id. Database failures are only logged."""
    try:
        connection = audit_log.connect(path)
        try:
            cursor = connection.execute(
                """
                INSERT INTO backup_history
                    (started_at, finished_at, reason, ok, target, name,
                     bytes, count, local, remote, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_log.stamp(started_at),
                    audit_log.stamp(finished_at),
                    reason,
                    1 if ok else 0,
                    target,
                    name,
                    max(0, int(bytes)),
                    max(0, int(count)),
                    local,
                    remote,
                    error,
                ),
            )
            return int(cursor.lastrowid) if cursor.lastrowid is not None else None
        finally:
            connection.close()
    except Exception:
        logger.warning("backup history write failed", exc_info=True)
        return None


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    query: str = "",
    matches: Iterable[tuple[str, str]] = (),
    keyword: str = "",
    ok: bool | None = None,
    reason: str = "",
    target: str = "",
    started_after: str = "",
    started_before: str = "",
) -> dict[str, Any]:
    """Newest first. Legacy query/matches are OR-ed; structured filters are AND-ed.

    Timestamps are normalized UTC strings from the dashboard layer so plain
    string comparison matches the stored `_stamp` format.
    """
    size = audit_log.page_size(page_size)
    if not path.is_file():
        return audit_log.empty_listing(size)
    where, params = _filter(
        query,
        matches,
        keyword=keyword,
        ok=ok,
        reason=reason,
        target=target,
        started_after=started_after,
        started_before=started_before,
    )
    connection = audit_log.connect(path)
    try:
        total = int(
            # nosemgrep
            connection.execute(f"SELECT COUNT(*) FROM backup_history{where}", params).fetchone()[0]
        )
        current, pages, offset = audit_log.window(total, page, size)
        # nosemgrep
        rows = connection.execute(
            f"SELECT {_LIST_COLUMNS} FROM backup_history{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, size, offset),
        ).fetchall()
    finally:
        connection.close()
    return {
        "records": [_row(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def _filter(
    query: str,
    matches: Iterable[tuple[str, str]],
    *,
    keyword: str = "",
    ok: bool | None = None,
    reason: str = "",
    target: str = "",
    started_after: str = "",
    started_before: str = "",
) -> tuple[str, list[Any]]:
    """Legacy keyword/alias matches are OR-ed; structured conditions are AND-ed."""
    legacy: list[str] = []
    params: list[Any] = []
    text = query.strip()
    if text:
        pattern = f"%{audit_log.escape_like(text)}%"
        for column in ("id", *_SEARCH_COLUMNS):
            source = f"CAST({column} AS TEXT)" if column == "id" else column
            legacy.append(f"{source} LIKE ? ESCAPE '\\'")
            params.append(pattern)
        legacy.append("(CASE WHEN ok = 1 THEN '成功' ELSE '失败' END) LIKE ? ESCAPE '\\'")
        params.append(pattern)
    for column, value in matches:
        if column not in _MATCH_COLUMNS or not value:
            continue
        legacy.append(f"{column} = ?")
        params.append(value)

    clauses: list[str] = []
    if legacy:
        clauses.append("(" + " OR ".join(legacy) + ")")
    word = keyword.strip()
    if word:
        pattern = f"%{audit_log.escape_like(word)}%"
        clauses.append("(CAST(id AS TEXT) LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')")
        params.extend((pattern, pattern))
    if reason:
        clauses.append("reason = ?")
        params.append(reason)
    if target:
        clauses.append("target = ?")
        params.append(target)
    if ok is not None:
        clauses.append("ok = ?")
        params.append(1 if ok else 0)
    if started_after:
        clauses.append("started_at >= ?")
        params.append(started_after)
    if started_before:
        clauses.append("started_at < ?")
        params.append(started_before)
    return audit_log.where(clauses, params)


def detail(path: Path, record_id: int) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    connection = audit_log.connect(path)
    try:
        # nosemgrep
        row = connection.execute(
            f"SELECT {_DETAIL_COLUMNS} FROM backup_history WHERE id = ?",
            (int(record_id),),
        ).fetchone()
    finally:
        connection.close()
    return _row(row) if row is not None else None


def _row(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["ok"] = bool(item.get("ok"))
    return item
