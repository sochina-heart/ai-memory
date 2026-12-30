"""Scoped bearers for this one instance.

The env access token stays an admin credential. Extra tokens are rows in the
shared SQLite file: role ``read`` or ``write``, scope ``all``, ``project``, or
``global``, plus an optional expiry. Rotation issues a new secret and keeps the
old one until ``grace_until``. This is not multi-tenant isolation.

A request with no grant recorded (in-process calls, tests) is not narrowed.
HTTP auth sets the grant before the tool or dashboard handler runs.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import secrets
import sqlite3
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, policy

logger = logging.getLogger("ai-memory-mcp")

_READ = frozenset(
    {
        "memory_search",
        "memory_brief",
        "memory_list",
        "memory_get",
        "memory_history",
        "memory_graph",
        "memory_graph_overview",
        "memory_timeline",
        "memory_core_get",
        "memory_core_history",
        "memory_health",
        "memory_review_list",
        "memory_digest",
        "memory_gap_questions",
        "memory_graph_ask",
        "memory_skill_published",
    }
)
_WRITE = _READ | frozenset(
    {
        "memory_add",
        "memory_update",
        "memory_delete",
        "memory_feedback",
        "memory_reflect",
        "memory_core_set",
        "memory_core_restore",
        "memory_absorb",
        "memory_review_decide",
    }
)
_DASH_GET = frozenset({"/dashboard/memories", "/dashboard/timeline", "/dashboard/core"})
_ID_RE_LEN = 16


@dataclass(frozen=True)
class Grant:
    role: str
    scope_kind: str
    scope_value: str
    token_id: str


_ADMIN = Grant("admin", "all", "", "")
_CURRENT: contextvars.ContextVar[Grant | None] = contextvars.ContextVar(
    "ai_memory_grant", default=None
)


def adopt_admin() -> None:
    _CURRENT.set(_ADMIN)


def clear_grant() -> None:
    _CURRENT.set(None)


def current() -> Grant | None:
    return _CURRENT.get()


def accept_credential(credential: bytes) -> bool:
    """True when this bearer is a live scoped token. Sets the request grant."""
    grant = _lookup(credential)
    if grant is None:
        return False
    _CURRENT.set(grant)
    return True


def site_denied(path: str) -> str | None:
    """Activity and metrics are instance-wide. Project tokens do not see them."""
    del path
    grant = _CURRENT.get()
    if grant is None or grant.role == "admin" or grant.scope_kind == "all":
        return None
    return "forbidden"


def narrow(name: str, arguments: MutableMapping[str, Any]) -> str | None:
    """Reject or tighten one tool call. ``arguments`` already includes defaults."""
    grant = _CURRENT.get()
    if grant is None or grant.role == "admin":
        return None
    if name not in _WRITE or (grant.role == "read" and name not in _READ):
        return "forbidden"
    if arguments.get("group"):
        return "forbidden"
    if arguments.get("all_projects") and grant.scope_kind != "all":
        return "forbidden"
    if grant.scope_kind == "global":
        project = arguments.get("project")
        if isinstance(project, str) and project.strip() not in {"", "global"}:
            return "forbidden"
        if "project" in arguments:
            arguments["project"] = None
        if "include_global" in arguments:
            arguments["include_global"] = True
    elif grant.scope_kind == "project":
        if "include_global" in arguments:
            arguments["include_global"] = False
        project = arguments.get("project")
        text = project.strip() if isinstance(project, str) else ""
        if not text:
            if "project" in arguments:
                arguments["project"] = grant.scope_value
        elif not _same_project(text, grant.scope_value):
            return "forbidden"
    elif grant.scope_kind != "all":
        return "forbidden"
    ids = _ids(arguments)
    for memory_id in ids:
        if _memory_denied(grant, memory_id):
            return "forbidden"
    return None


def constrain(
    method: str,
    path: str,
    query: MutableMapping[str, str],
    body: MutableMapping[str, Any] | None,
) -> str | None:
    """Reject a dashboard call, or tighten project and include_global in place."""
    grant = _CURRENT.get()
    if grant is None or grant.role == "admin":
        return None
    if path == "/dashboard/tokens" or path.startswith("/dashboard/tokens/"):
        return "forbidden"
    if path == "/dashboard/search" and method == "POST":
        if body is None:
            return "forbidden"
        probe = dict(body)
        probe.setdefault("include_global", True)
        probe.setdefault("project", "")
        probe.setdefault("group", "")
        error = narrow("memory_search", probe)
        if error:
            return error
        body.clear()
        body.update(probe)
        if body.get("group") == "":
            body.pop("group")
        if body.get("project") == "":
            body.pop("project")
        return None
    if method == "GET" and path in _DASH_GET:
        tool = "memory_core_get" if path == "/dashboard/core" else "memory_list"
        args: dict[str, Any] = {
            "project": query.get("project", ""),
            "include_global": query.get("include_global", "true") not in {"0", "false"},
            "group": query.get("group") or None,
            "all_projects": (query.get("all_projects") or "").strip().lower() in {"1", "true"},
        }
        error = narrow(tool, args)
        if error:
            return error
        project = args.get("project")
        query["project"] = "" if not isinstance(project, str) else project
        if "include_global" in args and path != "/dashboard/core":
            query["include_global"] = "true" if args["include_global"] else "false"
        if args["all_projects"]:
            query["all_projects"] = "true"
        query["group"] = ""
        return None
    if method == "GET" and path.startswith("/dashboard/memories/"):
        memory_id = path.removeprefix("/dashboard/memories/")
        if "/" in memory_id or not memory_id:
            return "forbidden"
        return narrow("memory_get", {"memory_id": memory_id})
    if method == "POST" and path.startswith("/dashboard/tools/"):
        tool = path.removeprefix("/dashboard/tools/")
        if "/" in tool or body is None:
            return "forbidden"
        probe = dict(body)
        probe.setdefault("project", "")
        probe.setdefault("group", "")
        error = narrow(tool, probe)
        if error:
            return error
        project = probe.get("project")
        if isinstance(project, str) and project:
            body["project"] = project
        elif "project" in body:
            body.pop("project")
        return None
    return "forbidden"


def memory_token_list() -> dict[str, Any]:
    if _admin_denied():
        return {"ok": False, "error": "forbidden"}
    try:
        rows = _list_rows()
    except sqlite3.Error:
        logger.warning("token list failed", exc_info=True)
        return {"ok": False, "error": "token store unavailable"}
    return {"ok": True, "count": len(rows), "tokens": rows}


def memory_token_create(
    role: str,
    scope: str = "all",
    project: str = "",
    expires_at: str = "",
    label: str = "",
) -> dict[str, Any]:
    if _admin_denied():
        return {"ok": False, "error": "forbidden"}
    parsed = _spec(role, scope, project, expires_at, label)
    if isinstance(parsed, str):
        return {"ok": False, "error": parsed}
    try:
        issued = _insert(parsed)
    except sqlite3.Error:
        logger.warning("token create failed", exc_info=True)
        return {"ok": False, "error": "token store unavailable"}
    return {"ok": True, **issued}


def memory_token_rotate(token_id: str, grace_hours: int = 24) -> dict[str, Any]:
    if _admin_denied():
        return {"ok": False, "error": "forbidden"}
    hours = grace_hours
    if isinstance(hours, bool) or not isinstance(hours, int):
        hours = -1
    if hours < 1 or hours > 168:
        return {"ok": False, "error": "grace_hours must be 1-168"}
    token_key = (token_id or "").strip()
    try:
        issued = _rotate(token_key, hours)
    except sqlite3.Error:
        logger.warning("token rotate failed", exc_info=True)
        return {"ok": False, "error": "token store unavailable"}
    if isinstance(issued, str):
        return {"ok": False, "error": issued}
    return {"ok": True, **issued}


def memory_token_revoke(token_id: str) -> dict[str, Any]:
    if _admin_denied():
        return {"ok": False, "error": "forbidden"}
    token_key = (token_id or "").strip()
    try:
        found = _revoke(token_key)
    except sqlite3.Error:
        logger.warning("token revoke failed", exc_info=True)
        return {"ok": False, "error": "token store unavailable"}
    if not found:
        return {"ok": False, "error": "token not found"}
    return {"ok": True, "id": token_key, "revoked": True}


def dashboard_route(
    method: str, path: str, body: Mapping[str, Any] | None
) -> tuple[int, dict[str, Any]]:
    payload = body or {}
    if path == "/dashboard/tokens" and method == "GET":
        result = memory_token_list()
    elif path == "/dashboard/tokens" and method == "POST":
        result = memory_token_create(
            str(payload.get("role") or ""),
            scope=str(payload.get("scope") or "all"),
            project=str(payload.get("project") or ""),
            expires_at=str(payload.get("expires_at") or ""),
            label=str(payload.get("label") or ""),
        )
    elif path == "/dashboard/tokens/rotate":
        result = memory_token_rotate(
            str(payload.get("token_id") or ""),
            grace_hours=_hours(payload.get("grace_hours"), 24),
        )
    elif path == "/dashboard/tokens/revoke":
        result = memory_token_revoke(str(payload.get("token_id") or ""))
    else:
        return 404, {"ok": False, "error": "not found"}
    status = 200 if result.get("ok") else 400
    if result.get("error") == "forbidden":
        status = 403
    return status, result


def _admin_denied() -> bool:
    grant = _CURRENT.get()
    return grant is not None and grant.role != "admin"


def _hours(value: Any, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return -1
    return value


def _ids(arguments: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    single = arguments.get("memory_id")
    if isinstance(single, str) and single.strip():
        found.append(single.strip())
    many = arguments.get("memory_ids")
    if isinstance(many, list):
        found.extend(str(item).strip() for item in many if str(item).strip())
    return found


def _same_project(left: str, right: str) -> bool:
    a, a_err = policy.resolve_project(left)
    b, b_err = policy.resolve_project(right)
    if a_err or b_err or a is None or b is None:
        return False
    return a.key == b.key


def _memory_denied(grant: Grant, memory_id: str) -> bool:
    if grant.scope_kind == "all":
        return False
    try:
        point = rt._load_point(memory_id)
    except Exception:
        logger.warning("token scope lookup failed", exc_info=True)
        return True
    if point is None:
        return True
    user_id = str((point.payload or {}).get("user_id") or "global")
    if grant.scope_kind == "global":
        return user_id != "global"
    ref, error = policy.resolve_project(grant.scope_value)
    if error or ref is None:
        return True
    allowed = {policy.project_user_id(ref.key)}
    if ref.legacy_key:
        allowed.add(policy.project_user_id(ref.legacy_key))
    return user_id not in allowed


def _spec(role: str, scope: str, project: str, expires_at: str, label: str) -> dict[str, str] | str:
    role_name = role.strip()
    scope_name = (scope or "all").strip()
    if role_name not in {"read", "write"}:
        return "role must be read or write"
    if scope_name not in {"all", "project", "global"}:
        return "scope must be all, project, or global"
    project_name = project.strip()
    if scope_name == "project":
        if not project_name:
            return "project is required"
        _ref, error = policy.resolve_project(project_name)
        if error:
            return error
    elif project_name:
        return "project is only set when scope is project"
    expiry = ""
    if expires_at.strip():
        moment = _parse_time(expires_at)
        if moment is None:
            return "expires_at must be ISO-8601"
        if moment <= datetime.now(UTC):
            return "expires_at is already past"
        expiry = audit_log.stamp(moment)
    text = " ".join(label.split())
    if len(text) > 80:
        return "label is too long"
    return {
        "role": role_name,
        "scope_kind": scope_name,
        "scope_value": project_name if scope_name == "project" else "",
        "label": text,
        "expires_at": expiry,
    }


def _parse_time(value: str) -> datetime | None:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _issue_secret() -> tuple[str, str, str]:
    token_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    return token_id, secret, f"aim.{token_id}.{secret}"


def _lookup(credential: bytes) -> Grant | None:
    try:
        text = credential.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != "aim" or len(parts[1]) != _ID_RE_LEN:
        return None
    token_id, secret = parts[1], parts[2]
    if not token_id or not secret:
        return None
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            row = connection.execute(
                "SELECT * FROM access_token WHERE id = ?",
                (token_id,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        logger.warning("token lookup failed", exc_info=True)
        return None
    if row is None:
        return None
    digest = _hash(secret)
    try:
        same = hmac.compare_digest(digest, str(row["secret_hash"]))
    except ValueError:
        return None
    if not same:
        return None
    now = datetime.now(UTC)
    expires = _parse_time(str(row["expires_at"])) if row["expires_at"] else None
    if expires is not None and now >= expires:
        return None
    if row["revoked_at"]:
        grace = _parse_time(str(row["grace_until"])) if row["grace_until"] else None
        if grace is None or now >= grace:
            return None
    return Grant(
        str(row["role"]),
        str(row["scope_kind"]),
        str(row["scope_value"]),
        str(row["id"]),
    )


def _public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "role": row["role"],
        "scope": row["scope_kind"],
        "project": row["scope_value"],
        "label": row["label"],
        "expires_at": row["expires_at"],
        "grace_until": row["grace_until"],
        "revoked_at": row["revoked_at"],
        "rotated_to": row["rotated_to"],
        "created_at": row["created_at"],
    }


def _list_rows() -> list[dict[str, Any]]:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        rows = connection.execute(
            "SELECT * FROM access_token ORDER BY created_at DESC, id DESC"
        ).fetchall()
    finally:
        connection.close()
    return [_public(row) for row in rows]


def _insert(spec: Mapping[str, str]) -> dict[str, Any]:
    token_id, secret, plaintext = _issue_secret()
    now = audit_log.stamp(datetime.now(UTC))
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        connection.execute(
            """
            INSERT INTO access_token (
                id, secret_hash, role, scope_kind, scope_value, label,
                expires_at, grace_until, revoked_at, rotated_to, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', '', ?)
            """,
            (
                token_id,
                _hash(secret),
                spec["role"],
                spec["scope_kind"],
                spec["scope_value"],
                spec["label"],
                spec["expires_at"],
                now,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return {
        "id": token_id,
        "token": plaintext,
        "role": spec["role"],
        "scope": spec["scope_kind"],
        "project": spec["scope_value"],
        "label": spec["label"],
        "expires_at": spec["expires_at"],
    }


def _rotate(token_id: str, grace_hours: int) -> dict[str, Any] | str:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        row = connection.execute(
            "SELECT * FROM access_token WHERE id = ?",
            (token_id,),
        ).fetchone()
        if row is None:
            return "token not found"
        if row["revoked_at"]:
            return "token is already revoked"
        spec = {
            "role": str(row["role"]),
            "scope_kind": str(row["scope_kind"]),
            "scope_value": str(row["scope_value"]),
            "label": str(row["label"]),
            "expires_at": str(row["expires_at"]),
        }
        issued = _insert(spec)
        grace = audit_log.stamp(datetime.now(UTC) + timedelta(hours=grace_hours))
        connection.execute(
            """
            UPDATE access_token
            SET revoked_at = ?, grace_until = ?, rotated_to = ?
            WHERE id = ?
            """,
            (audit_log.stamp(datetime.now(UTC)), grace, issued["id"], token_id),
        )
        connection.commit()
    finally:
        connection.close()
    issued["previous_id"] = token_id
    issued["grace_until"] = grace
    return issued


def _revoke(token_id: str) -> bool:
    now = audit_log.stamp(datetime.now(UTC))
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        cursor = connection.execute(
            """
            UPDATE access_token
            SET revoked_at = ?, grace_until = ''
            WHERE id = ? AND (revoked_at = '' OR grace_until != '')
            """,
            (now, token_id),
        )
        connection.commit()
        return cursor.rowcount > 0
    finally:
        connection.close()
