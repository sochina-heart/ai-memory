"""Dashboard routes for retention rules, preview, and apply."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import ai_memory_runtime as rt
from app import retention


def handle(method: str, path: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    database = rt.BACKUP_HISTORY_DB
    if path == "/dashboard/retention" and method == "GET":
        return 200, {
            "ok": True,
            "settings": retention.settings_view(database),
            "rules": retention.list_rules(database),
        }
    if path == "/dashboard/retention":
        result = retention.save_settings(
            database,
            enabled=body.get("enabled"),  # type: ignore[arg-type]
            interval_hours=body.get("interval_hours"),  # type: ignore[arg-type]
            orphan_days=body.get("orphan_days"),  # type: ignore[arg-type]
        )
        return (200 if result.get("ok") else 400), result
    if path == "/dashboard/retention/rules":
        result = retention.upsert_rule(
            database,
            project=body.get("project") if isinstance(body.get("project"), str) else "",
            user_id=body.get("user_id") if isinstance(body.get("user_id"), str) else "",
            category=body.get("category") if isinstance(body.get("category"), str) else "",
            ttl_days=body.get("ttl_days"),  # type: ignore[arg-type]
        )
        return (200 if result.get("ok") else 400), result
    if path == "/dashboard/retention/rules/delete":
        result = retention.delete_rule(database, body.get("id"))  # type: ignore[arg-type]
        return (200 if result.get("ok") else 400), result
    if path == "/dashboard/retention/preview":
        result = retention.preview(database)
        return (200 if result.get("ok") else 400), result
    if path == "/dashboard/retention/apply":
        result = retention.apply(database)
        status = 200 if result.get("ok") else 400
        if result.get("error") == "memory store is busy, retry shortly":
            status = 503
        return status, result
    return 404, {"ok": False, "error": "unknown retention route"}
