"""Dry-run and confirmed scope moves for leftover pseudo-project slugs.

Default is inventory only. Apply requires an explicit mapping and confirm=true.
Private, staged, core, and group rows are reported and left in place.
workbuddy is listed and never auto-classified. This module never deletes
directories or disk volumes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import eval_gold, policy, scope_field

DEFAULT_SOURCES = ("workdir", "demo", "soft")
INVENTORY_ONLY = ("workbuddy",)
ARCHIVE_PROJECT = "archive"
_HOLD = "report_only"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _project_label(payload: dict[str, Any]) -> str:
    project = payload.get("project")
    return project.strip() if isinstance(project, str) else ""


def _hold_reason(payload: dict[str, Any]) -> str:
    if policy.is_private(payload):
        return "private"
    if policy.is_staged(payload):
        return "staged"
    if policy.is_core(payload):
        return "core"
    if scope_field.payload_scope(payload, default="").startswith("group:") or payload.get("group"):
        return "group"
    return ""


def _target_payload(target: str, project: str | None) -> tuple[dict[str, Any] | None, str]:
    wanted = (target or "").strip().lower()
    if wanted == "global":
        return {"scope_id": "global", "project": "", "scope": "global"}, ""
    if wanted == "archive":
        ref, error = policy.resolve_project(ARCHIVE_PROJECT)
        if error or ref is None:
            return None, error or "archive project is invalid"
        return {
            "scope_id": policy.project_user_id(ref.key),
            "project": ref.label,
            "scope": "project",
        }, ""
    if wanted == "project":
        ref, error = policy.resolve_project(project)
        if error or ref is None:
            return None, error or "target project is required"
        return {
            "scope_id": policy.project_user_id(ref.key),
            "project": ref.label,
            "scope": "project",
        }, ""
    return None, "target must be global, archive, or project"


def load_mapping(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("映射文件必须是对象")
    mapping: dict[str, dict[str, str]] = {}
    for source, spec in raw.items():
        slug = str(source).strip()
        if not slug:
            continue
        if isinstance(spec, str):
            mapping[slug] = {"target": spec.strip()}
        elif isinstance(spec, dict):
            mapping[slug] = {
                "target": str(spec.get("target") or "").strip(),
                "project": str(spec.get("project") or "").strip(),
            }
        else:
            raise ValueError(f"{slug} 的映射必须是字符串或对象")
    return mapping


def inventory(
    sources: list[str] | None = None,
    *,
    mapping: dict[str, dict[str, str]] | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """List matching rows. Does not write."""
    wanted = [item.strip() for item in (sources or list(DEFAULT_SOURCES)) if item.strip()]
    maps = mapping or {}
    try:
        golds = eval_gold.load_live_golds()
    except ValueError as exc:
        return {"ok": False, "error": f"无法核对评测 gold：{exc}"}
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "scope 治理需要 Qdrant"}
    seen: set[str] = set()
    scan = list(dict.fromkeys([*wanted, *INVENTORY_ONLY]))
    for slug in scan:
        ref, error = policy.resolve_project(slug)
        if error or ref is None:
            continue
        user_ids = rt._dedupe_user_ids(policy.project_user_id(ref.key), ref)
        for user_id in user_ids:
            for point in rt._scroll_user(user_id):
                point_id = str(point.id or "")
                if not point_id or point_id in seen:
                    continue
                seen.add(point_id)
                payload = dict(point.payload or {})
                if category and str(payload.get("category") or "") != category:
                    continue
                hold = _hold_reason(payload)
                inventory_only = slug in INVENTORY_ONLY
                spec = maps.get(slug) or {}
                target = spec.get("target") or ""
                reason = hold or (
                    "inventory_only" if inventory_only else ("mapped" if target else "unmapped")
                )
                action = _HOLD if hold or inventory_only or not target else "move"
                rows.append(
                    {
                        "id": point_id,
                        "source": slug,
                        "project": _project_label(payload),
                        "user_id": scope_field.payload_scope(payload, default=""),
                        "category": str(payload.get("category") or ""),
                        "tags": (
                            payload.get("tags") if isinstance(payload.get("tags"), list) else []
                        ),
                        "target": target,
                        "target_project": spec.get("project") or "",
                        "action": action,
                        "reason": reason,
                        "eval_gold": point_id in golds,
                    }
                )
                counts[slug] = counts.get(slug, 0) + 1
    return {
        "ok": True,
        "generated_at": _now(),
        "sources": scan,
        "counts": counts,
        "items": rows,
        "movable": sum(1 for row in rows if row["action"] == "move"),
        "held": sum(1 for row in rows if row["action"] != "move"),
    }


def apply(
    sources: list[str] | None = None,
    *,
    mapping: dict[str, dict[str, str]],
    confirm: bool = False,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Move mapped rows after confirm. Unconfirmed calls stay dry-run."""
    plan = inventory(sources, mapping=mapping)
    if not plan.get("ok"):
        return plan
    if not confirm:
        plan["applied"] = False
        plan["note"] = "未确认，只返回 dry-run 清单"
        return plan
    moved = 0
    failed = 0
    skipped = 0
    records: list[dict[str, Any]] = []
    try:
        golds = eval_gold.load_live_golds()
    except ValueError as exc:
        return {"ok": False, "error": f"无法核对评测 gold：{exc}", "applied": False}
    blocked = [row["id"] for row in plan["items"] if row["action"] == "move" and row["id"] in golds]
    if blocked:
        return {
            "ok": False,
            "error": "迁移目标里有评测 gold，先用 eval-recall affected/remap 处理",
            "eval_gold_ids": blocked,
            "applied": False,
        }
    if not rt._acquire_write_lock("scope_govern"):
        return {"ok": False, "error": "memory store is busy, retry shortly"}
    try:
        for row in plan["items"]:
            if row["action"] != "move":
                skipped += 1
                records.append({**row, "result": "held"})
                continue
            payload, error = _target_payload(row["target"], row.get("target_project") or None)
            if payload is None:
                failed += 1
                records.append({**row, "result": "failed", "error": error})
                continue
            try:
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={
                        **payload,
                        "migrated_from": row["user_id"],
                    },
                    points=[row["id"]],
                    wait=True,
                )
                rt.QDRANT_CLIENT.delete_payload(
                    collection_name=rt.COLLECTION,
                    keys=["user_id"],
                    points=[row["id"]],
                    wait=True,
                )
            except Exception as exc:  # noqa: BLE001 - keep going and report the row
                failed += 1
                records.append({**row, "result": "failed", "error": type(exc).__name__})
                continue
            moved += 1
            records.append(
                {
                    **row,
                    "result": "moved",
                    "old_user_id": row["user_id"],
                    "old_project": row["project"],
                    "new_user_id": payload["scope_id"],
                    "new_project": payload["project"],
                }
            )
        rt.HYBRID_CACHE.invalidate()
    finally:
        rt.WRITE_LOCK.release()
    rt._invalidate_brief_cache()
    manifest = {
        "ok": failed == 0,
        "applied": True,
        "generated_at": _now(),
        "moved": moved,
        "failed": failed,
        "held": skipped,
        "items": records,
    }
    if manifest_path is not None:
        eval_gold.atomic_write(manifest_path, manifest)
        manifest["manifest"] = str(manifest_path)
    return manifest


def rollback(manifest_path: Path, *, confirm: bool = False) -> dict[str, Any]:
    """Restore scope fields from a manifest. Does not delete directories."""
    try:
        body = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}
    items = [row for row in body.get("items") or [] if isinstance(row, dict)]
    moved = [row for row in items if row.get("result") == "moved"]
    if not confirm:
        return {
            "ok": True,
            "applied": False,
            "count": len(moved),
            "items": [
                {
                    "id": row.get("id"),
                    "from": row.get("new_project") or row.get("new_user_id"),
                    "to": row.get("old_project") or row.get("old_user_id"),
                }
                for row in moved
            ],
        }
    restored = 0
    failed = 0
    if not rt._acquire_write_lock("scope_govern"):
        return {"ok": False, "error": "memory store is busy, retry shortly"}
    try:
        for row in moved:
            memory_id = str(row.get("id") or "")
            old_user = str(row.get("old_user_id") or "")
            if not memory_id or not old_user:
                failed += 1
                continue
            old_project = str(row.get("old_project") or "")
            scope = "global" if old_user == "global" else "project"
            try:
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={
                        "scope_id": old_user,
                        "project": old_project,
                        "scope": scope,
                    },
                    points=[memory_id],
                    wait=True,
                )
                rt.QDRANT_CLIENT.delete_payload(
                    collection_name=rt.COLLECTION,
                    keys=["user_id"],
                    points=[memory_id],
                    wait=True,
                )
            except Exception:
                failed += 1
                continue
            restored += 1
        rt.HYBRID_CACHE.invalidate()
    finally:
        rt.WRITE_LOCK.release()
    rt._invalidate_brief_cache()
    return {"ok": failed == 0, "applied": True, "restored": restored, "failed": failed}
