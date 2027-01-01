"""Remember the latest CLI report from each client machine.

The CLI attaches its machine id and CLI version to normal MCP calls. The ASGI
middleware records them in SQLite, and the admin-only dashboard endpoint lists
the nodes. Reports are best effort: invalid headers are dropped and a storage
error never changes the MCP response.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, cli_bootstrap

logger = logging.getLogger("ai-memory-mcp")

NODE_HEADER = "x-ai-memory-node"
VERSION_HEADER = "x-ai-memory-cli-version"
EXPIRE_DAYS = 7
DEFAULT_PAGE_SIZE = 10
_NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d+$")
_UNSET = object()


def _now(value: datetime | None = None) -> datetime:
    moment = value or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _version_tuple(value: Any) -> tuple[int, ...] | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 32 or not _VERSION_RE.fullmatch(text):
        return None
    return tuple(int(part) for part in text.split("."))


def valid_node_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    node = value.strip()
    if not node or len(node) > 64 or not _NODE_RE.fullmatch(node):
        return None
    return node


def valid_cli_version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    version = value.strip()
    if _version_tuple(version) is None:
        return None
    return version


def report(node_id: Any, cli_version: Any, *, now: datetime | None = None) -> bool:
    """Upsert one machine's latest report. Invalid input is ignored."""
    node = valid_node_id(node_id)
    version = valid_cli_version(cli_version)
    if node is None or version is None:
        return False
    stamp = audit_log.stamp(_now(now))
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        connection.execute(
            """
            INSERT INTO client_node (node_id, cli_version, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                cli_version = excluded.cli_version,
                last_seen_at = excluded.last_seen_at
            """,
            (node, version, stamp, stamp),
        )
        connection.commit()
    finally:
        connection.close()
    return True


def latest_version() -> str | None:
    """Version the server can hand out right now, or None when unavailable."""
    try:
        payload = cli_bootstrap.memory_cli_bootstrap(include_body=False)
    except Exception:
        logger.warning("client node latest version unavailable", exc_info=True)
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return None
    return valid_cli_version(payload.get("version"))


def _parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _int_param(
    query: Mapping[str, str], name: str, default: int, low: int, high: int
) -> tuple[int, str | None]:
    raw = str(query.get(name) or "").strip()
    if not raw:
        return default, None
    if not raw.isdigit():
        return default, f"{name} must be an integer between {low} and {high}"
    value = int(raw)
    if value < low or value > high:
        return default, f"{name} must be an integer between {low} and {high}"
    return value, None


def _option(query: Mapping[str, str], name: str) -> tuple[str, str | None]:
    value = str(query.get(name) or "all").strip().lower()
    if value not in {"all", "yes", "no"}:
        return "all", f"{name} must be all, yes, or no"
    return value, None


def handle_listing(
    query: Mapping[str, str],
    *,
    now: datetime | None = None,
    latest_version_value: Any = _UNSET,
) -> tuple[int, dict[str, Any]]:
    """Read-only node list with filters and pagination for the admin page."""
    node_filter = str(query.get("node") or "").strip()
    if len(node_filter) > 64:
        return 400, {"ok": False, "error": "node must be at most 64 characters"}
    page, error = _int_param(query, "page", 1, 1, 100_000)
    if error:
        return 400, {"ok": False, "error": error}
    page_size, error = _int_param(query, "page_size", DEFAULT_PAGE_SIZE, 1, 200)
    if error:
        return 400, {"ok": False, "error": error}
    outdated_filter, error = _option(query, "outdated")
    if error:
        return 400, {"ok": False, "error": error}
    expired_filter, error = _option(query, "expired")
    if error:
        return 400, {"ok": False, "error": error}

    version = (
        latest_version()
        if latest_version_value is _UNSET
        else valid_cli_version(latest_version_value)
    )
    latest_tuple = _version_tuple(version)
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            rows = connection.execute(
                """
                SELECT node_id, cli_version, last_seen_at
                FROM client_node
                ORDER BY last_seen_at DESC, node_id ASC
                """
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        logger.warning("client node listing failed", exc_info=True)
        return 503, {"ok": False, "error": "node store unavailable"}

    moment = _now(now)
    cutoff = moment - timedelta(days=EXPIRE_DAYS)
    needle = node_filter.lower()
    items: list[dict[str, Any]] = []
    for row in rows:
        node_id = str(row["node_id"])
        cli_version = str(row["cli_version"])
        last_seen_at = str(row["last_seen_at"])
        seen = _parse_stamp(last_seen_at)
        expired = seen is None or seen < cutoff
        node_tuple = _version_tuple(cli_version)
        if latest_tuple is None or node_tuple is None:
            outdated: bool | None = None
        else:
            outdated = node_tuple < latest_tuple
        item = {
            "node_id": node_id,
            "cli_version": cli_version,
            "latest_version": version,
            "outdated": outdated,
            "last_seen_at": last_seen_at,
            "expired": expired,
            "online": not expired,
        }
        if needle and needle not in node_id.lower():
            continue
        if outdated_filter == "yes" and outdated is not True:
            continue
        if outdated_filter == "no" and outdated is not False:
            continue
        if expired_filter == "yes" and not expired:
            continue
        if expired_filter == "no" and expired:
            continue
        items.append(item)

    total = len(items)
    pages = max(1, math.ceil(total / page_size)) if total else 1
    current = min(page, pages)
    start = (current - 1) * page_size
    return 200, {
        "ok": True,
        "nodes": items[start : start + page_size],
        "pagination": audit_log.pagination(current, page_size, total, pages),
        "latest_version": version,
        "expire_days": EXPIRE_DAYS,
    }


def _record_scope(scope: Mapping[str, Any]) -> None:
    if scope.get("type") != "http":
        return
    if (scope.get("method") or "").upper() != "POST":
        return
    path = str(scope.get("path") or "")
    if path != "/mcp" and not path.startswith("/mcp/"):
        return
    headers = {
        key.lower(): value for key, value in (scope.get("headers") or []) if isinstance(key, bytes)
    }
    raw_node = headers.get(NODE_HEADER.encode("ascii"), b"")
    raw_version = headers.get(VERSION_HEADER.encode("ascii"), b"")
    if not raw_node and not raw_version:
        return
    node = raw_node.decode("utf-8", "ignore")
    version = raw_version.decode("utf-8", "ignore")
    report(node, version)


class NodeReportMiddleware:
    """Capture node report headers on authenticated MCP calls."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            _record_scope(scope)
        except Exception:
            logger.debug("client node report failed", exc_info=True)
        await self.app(scope, receive, send)
