"""One SQLite row per document scan, plus one item per chunk action.

Item rows record the path, key, action, and memory id. They do not store
chunk text: the screened wording lives in the memory, and a rejected secret
must not be copied into this log.

`doc_file_mtime` remembers the filesystem timestamp of a file that was fully
ingested. A later scan compares `st_mtime_ns` to that integer and skips the
read when it still matches.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import audit_log

logger = logging.getLogger("ai-memory-mcp")

_ACTIONS = frozenset({"added", "updated", "skipped", "deleted", "rejected"})


def record(
    path: Path,
    *,
    started_at: datetime,
    finished_at: datetime,
    ok: bool,
    strategy: str,
    doc_dir: str,
    project: str,
    files: int,
    added: int,
    updated: int,
    skipped: int,
    deleted: int,
    rejected: int,
    error: str,
    items: list[dict[str, Any]],
    profile: str = "",
    trigger: str = "",
) -> int | None:
    """Insert the scan and its items. Database failures are only logged."""
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO doc_ingest (
                    started_at, finished_at, ok, strategy, doc_dir, project,
                    files, added, updated, skipped, deleted, rejected, error,
                    profile, trigger
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_log.stamp(started_at),
                    audit_log.stamp(finished_at),
                    1 if ok else 0,
                    strategy[:64],
                    doc_dir[:1024],
                    project[:256],
                    max(0, files),
                    max(0, added),
                    max(0, updated),
                    max(0, skipped),
                    max(0, deleted),
                    max(0, rejected),
                    error[:500],
                    profile[:64],
                    trigger[:16],
                ),
            )
            ingest_id = int(cursor.lastrowid) if cursor.lastrowid is not None else 0
            for item in items:
                _insert_item(connection, ingest_id, item)
            connection.execute("COMMIT")
            return ingest_id or None
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest history write failed", exc_info=True)
        return None


def _insert_item(connection: sqlite3.Connection, ingest_id: int, item: dict[str, Any]) -> None:
    action = str(item.get("action") or "")
    if action not in _ACTIONS:
        action = "rejected"
    connection.execute(
        """
        INSERT INTO doc_ingest_item (
            ingest_id, document_path, ref, action, memory_id, redacted, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ingest_id,
            str(item.get("document_path") or "")[:512],
            str(item.get("ref") or "")[:256],
            action,
            str(item.get("memory_id") or "")[:64],
            1 if item.get("redacted") else 0,
            str(item.get("error") or "")[:200],
        ),
    )


def start_scan(
    path: Path,
    *,
    started_at: datetime,
    strategy: str,
    doc_dir: str,
    project: str,
    files: int,
    added: int,
    updated: int,
    skipped: int,
    deleted: int,
    rejected: int,
    error: str,
    pending: int,
    items: list[dict[str, Any]],
    profile: str = "",
    trigger: str = "",
) -> int | None:
    """Insert a scan that workers will finish. `pending` is the number of queued jobs."""
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            waiting = max(0, pending)
            failed = bool(error) or rejected > 0
            if waiting:
                status = "queued"
                finished = ""
                ok = 0
            else:
                status = "failed" if failed else "done"
                finished = audit_log.stamp(datetime.now(UTC))
                ok = 0 if failed else 1
            cursor = connection.execute(
                """
                INSERT INTO doc_ingest (
                    started_at, finished_at, ok, strategy, doc_dir, project,
                    files, added, updated, skipped, deleted, rejected, error,
                    status, pending, profile, trigger
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_log.stamp(started_at),
                    finished,
                    ok,
                    strategy[:64],
                    doc_dir[:1024],
                    project[:256],
                    max(0, files),
                    max(0, added),
                    max(0, updated),
                    max(0, skipped),
                    max(0, deleted),
                    max(0, rejected),
                    error[:500],
                    status,
                    waiting,
                    profile[:64],
                    trigger[:16],
                ),
            )
            ingest_id = int(cursor.lastrowid) if cursor.lastrowid is not None else 0
            for item in items:
                _insert_item(connection, ingest_id, item)
            connection.execute("COMMIT")
            return ingest_id or None
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest queue row failed", exc_info=True)
        return None


def add_counts(
    path: Path,
    ingest_id: int,
    *,
    added: int = 0,
    updated: int = 0,
    skipped: int = 0,
    deleted: int = 0,
    rejected: int = 0,
    items: list[dict[str, Any]] | None = None,
) -> None:
    """Add one job's results onto the open scan."""
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE doc_ingest SET
                    added = added + ?,
                    updated = updated + ?,
                    skipped = skipped + ?,
                    deleted = deleted + ?,
                    rejected = rejected + ?,
                    status = CASE WHEN status = 'queued' THEN 'running' ELSE status END
                WHERE id = ?
                """,
                (
                    max(0, added),
                    max(0, updated),
                    max(0, skipped),
                    max(0, deleted),
                    max(0, rejected),
                    int(ingest_id),
                ),
            )
            for item in items or []:
                _insert_item(connection, int(ingest_id), item)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest count update failed", exc_info=True)


def complete_job(path: Path, ingest_id: int) -> None:
    """Drop one queued job. The last one closes the scan."""
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE doc_ingest SET pending = pending - 1 WHERE id = ? AND pending > 0",
                (int(ingest_id),),
            )
            row = connection.execute(
                "SELECT pending, rejected, error, status FROM doc_ingest WHERE id = ?",
                (int(ingest_id),),
            ).fetchone()
            open_scan = row is not None and row["status"] in {"queued", "running"}
            if open_scan and int(row["pending"]) <= 0:
                rejected = int(row["rejected"])
                error = str(row["error"] or "")
                if rejected and not error:
                    error = "部分块未写入"
                ok = rejected == 0 and not error
                connection.execute(
                    """
                    UPDATE doc_ingest
                    SET finished_at = ?, ok = ?, status = ?, error = ?
                    WHERE id = ?
                    """,
                    (
                        audit_log.stamp(datetime.now(UTC)),
                        1 if ok else 0,
                        "done" if ok else "failed",
                        error[:500],
                        int(ingest_id),
                    ),
                )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest job completion failed", exc_info=True)


def load_file_mtimes(path: Path, *, doc_dir: str, project: str) -> dict[str, tuple[str, int]]:
    """Return `{relative path: (strategy, mtime_ns)}` for one directory and project.

    A missing database or a read error yields an empty map so the scan parses
    every file instead of failing.
    """
    if not path.is_file():
        return {}
    try:
        connection = audit_log.connect(path)
        try:
            rows = connection.execute(
                """
                SELECT document_path, strategy, mtime_ns
                FROM doc_file_mtime
                WHERE doc_dir = ? AND project = ?
                """,
                (doc_dir, project),
            ).fetchall()
        finally:
            connection.close()
    except Exception:
        logger.warning("document mtime read failed", exc_info=True)
        return {}
    found: dict[str, tuple[str, int]] = {}
    for row in rows:
        found[str(row["document_path"])] = (str(row["strategy"]), int(row["mtime_ns"]))
    return found


def save_file_mtime(
    path: Path,
    *,
    doc_dir: str,
    project: str,
    document_path: str,
    strategy: str,
    mtime_ns: int,
    updated_at: datetime,
) -> None:
    """Remember a fully ingested file. Database failures are only logged."""
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO doc_file_mtime (
                    doc_dir, project, document_path, strategy, mtime_ns, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_dir, project, document_path) DO UPDATE SET
                    strategy = excluded.strategy,
                    mtime_ns = excluded.mtime_ns,
                    updated_at = excluded.updated_at
                """,
                (
                    doc_dir,
                    project,
                    document_path,
                    strategy[:64],
                    int(mtime_ns),
                    audit_log.stamp(updated_at),
                ),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except Exception:
        logger.warning("document mtime write failed", exc_info=True)


def delete_file_mtime(
    path: Path,
    *,
    doc_dir: str,
    project: str,
    document_path: str,
) -> None:
    """Drop a file's timestamp after it leaves the directory. Failures are logged."""
    if not path.is_file():
        return
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute(
                """
                DELETE FROM doc_file_mtime
                WHERE doc_dir = ? AND project = ? AND document_path = ?
                """,
                (doc_dir, project, document_path),
            )
        finally:
            connection.close()
    except Exception:
        logger.warning("document mtime delete failed", exc_info=True)


_STATUSES = frozenset({"queued", "running", "done", "failed", "open"})


def listing(
    path: Path,
    *,
    page: int = 1,
    page_size: int = 10,
    keyword: str = "",
    ok: bool | None = None,
    status: str = "",
    strategy: str = "",
    started_after: str = "",
    started_before: str = "",
) -> dict[str, Any]:
    size = audit_log.page_size(page_size)
    if not path.is_file():
        return audit_log.empty_listing(size)
    where, params = _filter(
        keyword,
        ok=ok,
        status=status,
        strategy=strategy,
        started_after=started_after,
        started_before=started_before,
    )
    connection = audit_log.connect(path)
    try:
        total = int(
            # nosemgrep
            connection.execute(f"SELECT COUNT(*) FROM doc_ingest{where}", params).fetchone()[0]
        )
        current, pages, offset = audit_log.window(total, page, size)
        # nosemgrep
        rows = connection.execute(
            f"""
            SELECT id, started_at, finished_at, ok, strategy, doc_dir, project,
                   files, added, updated, skipped, deleted, rejected, error,
                   status, pending, profile, trigger
            FROM doc_ingest{where} ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (*params, size, offset),
        ).fetchall()
    finally:
        connection.close()
    return {
        "records": [_scan(row) for row in rows],
        "pagination": audit_log.pagination(current, size, total, pages),
    }


def _filter(
    keyword: str,
    *,
    ok: bool | None = None,
    status: str = "",
    strategy: str = "",
    started_after: str = "",
    started_before: str = "",
) -> tuple[str, list[Any]]:
    """Keyword searches id/dir/project; the other conditions are AND-ed."""
    clauses: list[str] = []
    params: list[Any] = []
    word = keyword.strip()
    if word:
        pattern = f"%{audit_log.escape_like(word)}%"
        clauses.append(
            "(CAST(id AS TEXT) LIKE ? ESCAPE '\\' "
            "OR doc_dir LIKE ? ESCAPE '\\' OR project LIKE ? ESCAPE '\\' "
            "OR profile LIKE ? ESCAPE '\\')"
        )
        params.extend((pattern, pattern, pattern, pattern))
    if strategy:
        clauses.append("strategy = ?")
        params.append(strategy)
    if ok is True:
        clauses.append("ok = 1")
    elif ok is False:
        clauses.append("ok = 0 AND status NOT IN ('queued', 'running')")
    if status == "open":
        clauses.append("status IN ('queued', 'running')")
    elif status:
        clauses.append("status = ?")
        params.append(status)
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
        row = connection.execute(
            """
            SELECT id, started_at, finished_at, ok, strategy, doc_dir, project,
                   files, added, updated, skipped, deleted, rejected, error,
                   status, pending, profile, trigger
            FROM doc_ingest WHERE id = ?
            """,
            (int(record_id),),
        ).fetchone()
        if row is None:
            return None
        items = connection.execute(
            """
            SELECT id, document_path, ref, action, memory_id, redacted, error
            FROM doc_ingest_item WHERE ingest_id = ? ORDER BY id
            """,
            (int(record_id),),
        ).fetchall()
    finally:
        connection.close()
    found = _scan(row)
    found["items"] = [_item(item) for item in items]
    return found


def _scan(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["ok"] = bool(item.get("ok"))
    return item


def open_profile(path: Path, profile: str) -> bool:
    """True when this parser profile already has a queued or running scan."""
    if not path.is_file() or not profile:
        return False
    try:
        connection = audit_log.connect(path)
        try:
            row = connection.execute(
                """
                SELECT 1 FROM doc_ingest
                WHERE profile = ? AND status IN ('queued', 'running')
                LIMIT 1
                """,
                (profile,),
            ).fetchone()
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest open-scan check failed", exc_info=True)
        return False
    return row is not None


def latest_for_profiles(path: Path, names: list[str]) -> dict[str, dict[str, Any]]:
    """Newest scan row for each profile name. Missing names are absent."""
    cleaned = [name for name in names if name]
    if not path.is_file() or not cleaned:
        return {}
    marks = ",".join("?" for _ in cleaned)
    try:
        connection = audit_log.connect(path)
        try:
            # nosemgrep
            rows = connection.execute(
                f"""
                SELECT id, started_at, finished_at, ok, strategy, doc_dir, project,
                       files, added, updated, skipped, deleted, rejected, error,
                       status, pending, profile, trigger
                FROM doc_ingest
                WHERE profile IN ({marks})
                  AND id IN (
                    SELECT MAX(id) FROM doc_ingest
                    WHERE profile IN ({marks})
                    GROUP BY profile
                  )
                """,
                (*cleaned, *cleaned),
            ).fetchall()
        finally:
            connection.close()
    except Exception:
        logger.warning("document ingest latest-by-profile read failed", exc_info=True)
        return {}
    return {str(row["profile"]): _scan(row) for row in rows}


def _item(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["redacted"] = bool(item.get("redacted"))
    return item
