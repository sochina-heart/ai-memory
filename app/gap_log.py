"""Retrieval gaps: searches that came back empty or below a score floor.

The activity journal never stores query text. This table does, after the same
secret screen as a write. A new tool reuses `record` with its own tool name.
`classify` only knows the search modes that exist today; a later mode passes
its own score key through `classify` by using a mode this module already maps,
or it builds a `Gap` and calls `record` directly.

A query the secret screen rejects leaves no text, so the row keeps a shape
instead: `query_state` (stored / redacted / rejected), `query_len`, and coarse
`query_flags` (cjk, url, path, code, digits). That is what tells a nuked real
question apart from a test that pasted a credential. None of it is reversible.

Writes are best-effort. A database error must not fail the search.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app import audit_log

logger = logging.getLogger("ai-memory-mcp")

_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_KINDS = frozenset({"empty", "low_score"})
_STATES = frozenset({"stored", "redacted", "rejected"})
_SCORE_KEY = {"semantic": "score", "hybrid": "rrf_score", "keyword": "rrf_score"}
_QUERY_CAP = 2000
_OUTAGE_NOTE = "dense_unavailable"
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://|\bwww\.", re.IGNORECASE)
_PATH = re.compile(r"(?:^|[\s`'\"])(?:[A-Za-z]:[\\/]|~?/[^\s]+|\\\\[^\s]+)")
_CODE = re.compile(r"`|--|\bselect\b|\bdef\b|\bimport\b|::|\$\(|\|\s*\w+", re.IGNORECASE)
_DIGITS = re.compile(r"\d{3,}")

Screen = Callable[[str], tuple[str, bool]]


@dataclass(frozen=True)
class Rules:
    """Floors for the two score scales search already returns.

    `cosine_min` applies to semantic `score`. `rrf_min` applies to hybrid and
    keyword `rrf_score`. `None` or a non-positive floor turns that scale off,
    so only an empty result is a gap.
    """

    cosine_min: float
    rrf_min: float | None


@dataclass(frozen=True)
class Gap:
    kind: str
    mode: str
    top_score: float | None
    score_key: str
    threshold: float | None


def classify(payload: Mapping[str, Any], rules: Rules) -> Gap | None:
    """Decide whether one successful search is a gap. Errors are not gaps."""
    if payload.get("ok") is not True:
        return None
    mode = str(payload.get("mode") or "").strip().lower()
    results = [item for item in (payload.get("results") or []) if isinstance(item, dict)]
    if not results or int(payload.get("count") or 0) <= 0:
        if payload.get("note") == _OUTAGE_NOTE:
            return None
        return Gap("empty", mode, None, "", None)
    key = _SCORE_KEY.get(mode)
    if key is None:
        return None
    minimum = rules.cosine_min if key == "score" else rules.rrf_min
    if minimum is None or minimum <= 0:
        return None
    top = _number(results[0].get(key))
    if top is None or top >= minimum:
        return None
    return Gap("low_score", mode, top, key, float(minimum))


def observe(
    path: Path,
    payload: Mapping[str, Any],
    *,
    tool: str,
    scopes: Sequence[tuple[str, str]],
    project: str | None,
    rules: Rules,
    keep_days: int,
    screen: Screen,
    now: datetime | None = None,
) -> None:
    """Classify and store. Screening and database failures stay inside."""
    gap = classify(payload, rules)
    if gap is None:
        return
    raw = payload.get("query")
    text = raw if isinstance(raw, str) else ""
    try:
        stored, redacted = screen(text)
    except Exception:
        logger.warning("search gap screen failed", exc_info=True)
        stored, redacted = "", True
    record(
        path,
        gap,
        tool=tool,
        query=stored,
        redacted=redacted,
        query_state=_state(text, stored, redacted),
        query_len=len(text),
        query_flags=_flags(text),
        scopes=scopes,
        project=project,
        keep_days=keep_days,
        now=now,
    )


def record(
    path: Path,
    gap: Gap,
    *,
    tool: str,
    query: str,
    redacted: bool,
    scopes: Sequence[tuple[str, str]],
    project: str | None,
    keep_days: int,
    query_state: str = "stored",
    query_len: int = 0,
    query_flags: str = "",
    now: datetime | None = None,
) -> int | None:
    """Insert one gap and drop rows older than `keep_days`. Returns the new id."""
    kind = gap.kind if gap.kind in _KINDS else ""
    tool_name = tool if _TOKEN.fullmatch(tool or "") else ""
    if not kind or not tool_name:
        return None
    state = query_state if query_state in _STATES else "stored"
    scope, scope_id, label = _scope_fields(scopes, project)
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    cutoff = moment - timedelta(days=max(1, int(keep_days)))
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM retrieval_gap WHERE created_at < ?",
                (audit_log.stamp(cutoff),),
            )
            cursor = connection.execute(
                """
                INSERT INTO retrieval_gap (
                    created_at, tool, kind, mode, query, scope, project, scope_id,
                    top_score, score_key, threshold, redacted, query_state,
                    query_len, query_flags
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_log.stamp(moment),
                    tool_name,
                    kind,
                    (gap.mode or "")[:16],
                    (query or "")[:_QUERY_CAP],
                    scope,
                    label,
                    scope_id,
                    gap.top_score,
                    (gap.score_key or "")[:16],
                    gap.threshold,
                    1 if redacted else 0,
                    state,
                    max(0, int(query_len)),
                    (query_flags or "")[:64],
                ),
            )
            connection.execute("COMMIT")
            return int(cursor.lastrowid) if cursor.lastrowid is not None else None
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("search gap write failed", exc_info=True)
        return None


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    tool: str = "",
    kind: str = "",
    mode: str = "",
    project: str = "",
    user_id: str = "",
    query_state: str = "",
) -> dict[str, Any]:
    """Newest first. A missing database reads as an empty page."""
    size = audit_log.page_size(page_size)
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("tool", tool),
        ("kind", kind),
        ("mode", mode),
        ("project", project),
        ("scope_id", user_id),
        ("query_state", query_state if query_state in _STATES else ""),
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
                connection.execute(f"SELECT COUNT(*) FROM retrieval_gap{where}", bound).fetchone()[
                    0
                ]
            )
            current, pages, offset = audit_log.window(total, page, size)
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT id, created_at, tool, kind, mode, query, scope, project,
                       scope_id, top_score, score_key, threshold, redacted,
                       query_state, query_len, query_flags
                FROM retrieval_gap{where}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*bound, size, offset],
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("search gap list failed", exc_info=True)
        return audit_log.empty_listing(size)
    return {
        "records": [_row(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def recent(
    path: Path,
    *,
    days: int = 30,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Gap rows with stored or redacted query text, newest first.

    A read error returns an empty list. The clustering job is advisory, so it
    must not fail just because the audit database is missing or locked.
    """
    cutoff = audit_log.stamp(datetime.now(UTC) - timedelta(days=max(1, int(days))))
    try:
        connection = audit_log.connect(path)
        try:
            rows = connection.execute(
                """
                SELECT id, created_at, tool, kind, mode, query, scope, project,
                       scope_id, top_score, score_key, threshold, redacted,
                       query_state, query_len, query_flags
                FROM retrieval_gap
                WHERE created_at >= ?
                  AND query != ''
                  AND query_state IN ('stored', 'redacted')
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (cutoff, max(1, min(1000, int(limit)))),
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("search gap recent read failed", exc_info=True)
        return []
    return [_row(row) for row in rows]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _state(raw: str, stored: str, redacted: bool) -> str:
    """What the screen did with the query: kept it, trimmed it, or dropped it.

    A rejection stores no text, so a row with `redacted` set and an empty query
    means the whole question went away. That is the case worth flagging.
    """
    if redacted and raw.strip() and not (stored or "").strip():
        return "rejected"
    if redacted:
        return "redacted"
    return "stored"


def _flags(raw: str) -> str:
    """Coarse shape of a query, never its content. Fixed vocabulary, comma joined."""
    found: list[str] = []
    if _CJK.search(raw):
        found.append("cjk")
    if _URL.search(raw):
        found.append("url")
    if _PATH.search(raw):
        found.append("path")
    if _CODE.search(raw):
        found.append("code")
    if _DIGITS.search(raw):
        found.append("digits")
    return ",".join(found)


def _scope_fields(scopes: Sequence[tuple[str, str]], project: str | None) -> tuple[str, str, str]:
    project_ids = [user_id for user_id, label in scopes if label == "project" and user_id]
    has_global = any(label == "global" for _, label in scopes)
    if has_global and project_ids:
        scope = "mixed"
    elif project_ids:
        scope = "project"
    else:
        scope = "global"
    user_id = project_ids[0] if project_ids else "global"
    label = (project or "").strip()[:256]
    return scope, user_id[:256], label


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "tool": row["tool"],
        "kind": row["kind"],
        "mode": row["mode"],
        "query": row["query"],
        "scope": row["scope"],
        "project": row["project"],
        "scope_id": row["scope_id"],
        "top_score": row["top_score"],
        "score_key": row["score_key"],
        "threshold": row["threshold"],
        "redacted": bool(row["redacted"]),
        "query_state": row["query_state"],
        "query_len": int(row["query_len"]),
        "query_flags": [flag for flag in str(row["query_flags"] or "").split(",") if flag],
    }
