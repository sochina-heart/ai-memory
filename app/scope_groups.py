"""Bind a project to one shared group slug.

The group sits between that project and global when reading. It is not a
tenant, and a project write still lands in the project scope.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, policy


def bound_group(project_key: str) -> str | None:
    """Group slug for a canonical project key, or None when unbound or unread."""
    key = (project_key or "").strip()
    if not key:
        return None
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    except Exception:
        return None
    try:
        row = connection.execute(
            "SELECT group_key FROM scope_group WHERE project_key = ?",
            (key,),
        ).fetchone()
    except Exception:
        return None
    finally:
        connection.close()
    if row is None:
        return None
    slug = str(row["group_key"] if isinstance(row, dict) else row[0] or "").strip()
    return slug or None


def memory_group_bind(project: str, group: str) -> dict[str, Any]:
    """Remember that this project reads its group between itself and global."""
    started = time.perf_counter()
    ref, error = policy.resolve_project(project)
    if error or ref is None:
        return rt._finish(
            {"ok": False, "error": error or "project is required"},
            started,
            "memory_group_bind",
        )
    slug, group_error = policy.resolve_group(group)
    if group_error or slug is None:
        return rt._finish(
            {"ok": False, "error": group_error or "group is required"},
            started,
            "memory_group_bind",
        )
    stamp = audit_log.stamp(datetime.now(UTC))
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            connection.execute(
                """
                INSERT INTO scope_group (project_key, group_key, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(project_key) DO UPDATE SET
                    group_key = excluded.group_key,
                    updated_at = excluded.updated_at
                """,
                (ref.key, slug, stamp),
            )
        finally:
            connection.close()
    except Exception:
        return rt._internal_error(started, "memory_group_bind")
    return rt._finish(
        {"ok": True, "project": ref.label, "group": slug},
        started,
        "memory_group_bind",
    )


def memory_group_unbind(project: str) -> dict[str, Any]:
    """Drop the group binding. Stored group memories stay where they are."""
    started = time.perf_counter()
    ref, error = policy.resolve_project(project)
    if error or ref is None:
        return rt._finish(
            {"ok": False, "error": error or "project is required"},
            started,
            "memory_group_unbind",
        )
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            connection.execute("DELETE FROM scope_group WHERE project_key = ?", (ref.key,))
        finally:
            connection.close()
    except Exception:
        return rt._internal_error(started, "memory_group_unbind")
    return rt._finish(
        {"ok": True, "project": ref.label, "group": None},
        started,
        "memory_group_unbind",
    )


def memory_group_list() -> dict[str, Any]:
    """List project-to-group bindings. Labels are the stored project keys."""
    started = time.perf_counter()
    rows: list[dict[str, str]] = []
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            found = connection.execute(
                "SELECT project_key, group_key, updated_at FROM scope_group ORDER BY project_key"
            ).fetchall()
        finally:
            connection.close()
    except Exception:
        return rt._internal_error(started, "memory_group_list")
    for row in found:
        rows.append(
            {
                "project": str(row["project_key"]),
                "group": str(row["group_key"]),
                "updated_at": str(row["updated_at"]),
            }
        )
    return rt._finish(
        {"ok": True, "count": len(rows), "groups": rows},
        started,
        "memory_group_list",
    )
