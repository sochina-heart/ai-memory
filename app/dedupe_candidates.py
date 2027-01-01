"""Pending near-duplicate pairs. The memory text stays in Qdrant.

A row here is not a review_item. Pending review rows drop out of search while
the gate is on; these points are already live and must stay searchable until a
person merges or dismisses the pair.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import audit_log, data_origin

logger = logging.getLogger("ai-memory-mcp")

_STATUSES = frozenset({"pending", "merged", "dismissed"})
_RELATIONS = frozenset({"near", "contains"})
_ID_CAP = 128


def upsert(path: Path, pairs: list[dict[str, Any]], *, origin: str | None = None) -> int:
    """Insert pending pairs. An already merged or dismissed pair is left alone.

    Returns how many rows were inserted or refreshed. A database error returns 0.
    """
    marker = origin if origin in data_origin.ALL else data_origin.current()
    stamp = audit_log.stamp(datetime.now(UTC))
    written = 0
    try:
        connection = audit_log.connect(path)
    except (sqlite3.Error, OSError):
        logger.warning("dedupe candidate connect failed", exc_info=True)
        return 0
    try:
        connection.execute("BEGIN IMMEDIATE")
        for pair in pairs:
            row = _normalized(pair)
            if row is None:
                continue
            cursor = connection.execute(
                """
                INSERT INTO dedupe_candidate (
                    created_at, updated_at, scope_id, project, left_id, right_id,
                    suggested_keep, cosine, relation, status, origin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(left_id, right_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    scope_id = excluded.scope_id,
                    project = excluded.project,
                    suggested_keep = excluded.suggested_keep,
                    cosine = excluded.cosine,
                    relation = excluded.relation
                WHERE dedupe_candidate.status = 'pending'
                """,
                (
                    stamp,
                    stamp,
                    row["scope_id"],
                    row["project"],
                    row["left_id"],
                    row["right_id"],
                    row["suggested_keep"],
                    row["cosine"],
                    row["relation"],
                    marker,
                ),
            )
            written += int(cursor.rowcount or 0)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        logger.warning("dedupe candidate write failed", exc_info=True)
        return 0
    finally:
        connection.close()
    return written


def get(path: Path, candidate_id: int) -> dict[str, Any] | None:
    """One row by id. A missing database reads as no row."""
    if candidate_id <= 0:
        return None
    try:
        connection = audit_log.connect(path)
        try:
            row = connection.execute(
                """
                SELECT id, created_at, updated_at, scope_id, project, left_id, right_id,
                       suggested_keep, cosine, relation, status, origin
                FROM dedupe_candidate WHERE id = ?
                """,
                (candidate_id,),
            ).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("dedupe candidate read failed", exc_info=True)
        return None
    return _row(row) if row is not None else None


def set_status(path: Path, candidate_id: int, status: str) -> bool:
    """Move one pending row to merged or dismissed. Does not insert."""
    if candidate_id <= 0 or status not in {"merged", "dismissed"}:
        return False
    stamp = audit_log.stamp(datetime.now(UTC))
    try:
        connection = audit_log.connect(path)
        try:
            cursor = connection.execute(
                """
                UPDATE dedupe_candidate
                SET status = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, stamp, candidate_id),
            )
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("dedupe candidate status failed", exc_info=True)
        return False
    return cursor.rowcount == 1


def pending(path: Path) -> list[dict[str, Any]]:
    """Every pending pair, oldest id first. A read error returns an empty list."""
    try:
        connection = audit_log.connect(path)
        try:
            rows = connection.execute(
                """
                SELECT id, created_at, updated_at, scope_id, project, left_id, right_id,
                       suggested_keep, cosine, relation, status, origin
                FROM dedupe_candidate
                WHERE status = 'pending'
                ORDER BY id ASC
                """
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("dedupe candidate pending read failed", exc_info=True)
        return []
    return [_row(row) for row in rows if row is not None]


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    status: str = "",
    project: str = "",
    user_id: str = "",
) -> dict[str, Any]:
    """Newest update first. Rows have ids, not memory text."""
    size = audit_log.page_size(page_size)
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (("status", status), ("project", project), ("scope_id", user_id)):
        if value:
            clauses.append(f"{column} = ?")
            params.append(value)
    where, bound = audit_log.where(clauses, params)
    try:
        connection = audit_log.connect(path)
        try:
            total = int(
                # nosemgrep
                connection.execute(
                    f"SELECT COUNT(*) FROM dedupe_candidate{where}", bound
                ).fetchone()[0]
            )
            current, pages, offset = audit_log.window(total, page, size)
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT id, created_at, updated_at, scope_id, project, left_id, right_id,
                       suggested_keep, cosine, relation, status, origin
                FROM dedupe_candidate{where}
                ORDER BY updated_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*bound, size, offset],
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("dedupe candidate list failed", exc_info=True)
        return audit_log.empty_listing(size)
    return {
        "records": [_row(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def _normalized(pair: dict[str, Any]) -> dict[str, Any] | None:
    left = str(pair.get("left_id") or "").strip()[:_ID_CAP]
    right = str(pair.get("right_id") or "").strip()[:_ID_CAP]
    keep = str(pair.get("suggested_keep") or "").strip()[:_ID_CAP]
    relation = str(pair.get("relation") or "")
    if not left or not right or left == right or left > right:
        return None
    if keep not in {left, right} or relation not in _RELATIONS:
        return None
    try:
        cosine = float(pair.get("cosine"))
    except (TypeError, ValueError):
        return None
    if cosine < 0.0 or cosine > 1.0:
        return None
    return {
        "left_id": left,
        "right_id": right,
        "suggested_keep": keep,
        "relation": relation,
        "cosine": cosine,
        "scope_id": str(pair.get("scope_id") or pair.get("user_id") or "global")[:256],
        "project": str(pair.get("project") or "")[:256],
    }


def _row(row: sqlite3.Row) -> dict[str, Any]:
    status = str(row["status"])
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "scope_id": row["scope_id"],
        "project": row["project"],
        "left_id": row["left_id"],
        "right_id": row["right_id"],
        "suggested_keep": row["suggested_keep"],
        "cosine": float(row["cosine"]),
        "relation": row["relation"],
        "status": status if status in _STATUSES else "pending",
        "origin": row["origin"],
    }
