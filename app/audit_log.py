"""UTC stamps and page windows shared by the SQLite audit tables.

Backup history and document-scan history keep their own columns and filters.
The stamp format, connection setup, and page arithmetic are the same, so a
change to either listing stays aligned with the other.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import sqlite_store


def stamp(value: datetime) -> str:
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite_store.connect(str(path))
    connection.row_factory = sqlite3.Row
    return connection


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def page_size(value: int) -> int:
    return max(1, min(200, int(value)))


def empty_listing(size: int) -> dict[str, Any]:
    return {"records": [], "pagination": pagination(1, size, 0, 1)}


def window(total: int, page: int, size: int) -> tuple[int, int, int]:
    """Current page, page count, and SQL offset. An empty table is one page."""
    pages = max(1, math.ceil(total / size)) if total else 1
    current = min(max(1, int(page)), pages)
    return current, pages, (current - 1) * size


def pagination(current: int, size: int, total: int, pages: int) -> dict[str, Any]:
    return {
        "page": current,
        "page_size": size,
        "total": total,
        "total_pages": pages,
        "has_prev": current > 1,
        "has_next": current < pages,
    }


def where(clauses: list[str], params: list[Any]) -> tuple[str, list[Any]]:
    if not clauses:
        return "", []
    return " WHERE " + " AND ".join(clauses), params
