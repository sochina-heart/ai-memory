"""Who changed a memory: machine, client, and tool. Bodies are not stored."""

from __future__ import annotations

import re
import socket
from collections.abc import Iterable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, policy

_CLIENT: ContextVar[str] = ContextVar("ai_memory_audit_client", default="local")
_TOKEN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_KEEP = 5000


def use_client(name: str) -> Any:
    """Return a token that reset_client restores. Unknown names become local."""
    return _CLIENT.set(_token(name, "local"))


def reset_client(token: Any) -> None:
    _CLIENT.reset(token)


def _token(value: str, default: str) -> str:
    text = (value or "").strip().lower()
    if _TOKEN.fullmatch(text) is None or policy.contains_secret(text):
        return default
    return text


def _machine() -> str:
    host = (socket.gethostname() or "").strip()
    host = host.split(".")[0][:64]
    if not host or any(char in host for char in "\r\n") or policy.contains_secret(host):
        return "unknown"
    return host


def remember(
    action: str,
    memory_ids: Iterable[str],
    *,
    tool: str,
    scope: str = "",
    project: str = "",
) -> None:
    """Append one row per id. A database error must not fail the write it records."""
    verb = _token(action, "")
    tool_name = _token(tool, "tool")
    ids = [str(item).strip() for item in memory_ids if str(item).strip()]
    if not verb or not ids:
        return
    scope_name = scope if scope in {"global", "project", "group"} else ""
    label = ""
    if project and not policy.contains_secret(project) and "\n" not in project:
        label = project.strip()[:200]
    stamp = audit_log.stamp(datetime.now(UTC))
    client = _token(_CLIENT.get(), "local")
    machine = _machine()
    rows = [
        (stamp, verb, memory_id, machine, client, tool_name, scope_name, label)
        for memory_id in ids[:500]
    ]
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    except Exception:
        return
    try:
        with connection:
            connection.executemany(
                """
                INSERT INTO memory_audit (
                    at, action, memory_id, machine, client, tool, scope, project
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            connection.execute(
                """
                DELETE FROM memory_audit
                WHERE id NOT IN (
                    SELECT id FROM memory_audit ORDER BY id DESC LIMIT ?
                )
                """,
                (_KEEP,),
            )
    except Exception:
        return
    finally:
        connection.close()


def memory_audit_list(memory_id: str, limit: int = 50) -> dict[str, Any]:
    """Audit rows for one memory. The response has no memory text."""
    import time

    started = time.perf_counter()
    size = limit if isinstance(limit, int) and not isinstance(limit, bool) else 50
    result = listing(memory_id, limit=size)
    return rt._finish(result, started, "memory_audit_list")


def listing(memory_id: str, *, limit: int = 50) -> dict[str, Any]:
    """Rows for one memory, newest first. There is no memory text."""
    started_id = (memory_id or "").strip()
    if not started_id:
        return {"ok": False, "error": "memory_id is required"}
    size = max(1, min(200, int(limit)))
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    except Exception:
        return {"ok": False, "error": "audit log is unavailable"}
    try:
        found = connection.execute(
            """
            SELECT at, action, memory_id, machine, client, tool, scope, project
            FROM memory_audit
            WHERE memory_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (started_id, size),
        ).fetchall()
    except Exception:
        return {"ok": False, "error": "audit log is unavailable"}
    finally:
        connection.close()
    records = [
        {
            "at": str(row["at"]),
            "action": str(row["action"]),
            "memory_id": str(row["memory_id"]),
            "machine": str(row["machine"]),
            "client": str(row["client"]),
            "tool": str(row["tool"]),
            "scope": str(row["scope"]),
            "project": str(row["project"]),
        }
        for row in found
    ]
    return {"ok": True, "memory_id": started_id, "count": len(records), "records": records}
