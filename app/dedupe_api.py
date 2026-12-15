"""Dashboard routes for near-duplicate candidates.

Listing returns ids. Merge and dismiss go through `dedupe_backfill`, which is
also what the shell script calls.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import ai_memory_runtime as rt
from app import api_params, dedupe_backfill, dedupe_candidates

_STATUSES = frozenset({"pending", "merged", "dismissed"})


def listing(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    page, error = api_params.integer(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    size, error = api_params.integer(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    status = (query.get("status") or "").strip()
    if status and status not in _STATUSES:
        return 400, {"ok": False, "error": "status must be pending, merged, or dismissed"}
    project = (query.get("project") or "").strip()
    user_id = (query.get("user_id") or "").strip()
    view = dedupe_candidates.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=size,
        status=status,
        project=project,
        user_id=user_id,
    )
    return 200, {"ok": True, **view}


def decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Merge hides one id. Dismiss changes nothing in Qdrant."""
    raw_id = body.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int):
        return 400, {"ok": False, "error": "id must be an integer"}
    action = body.get("action")
    if action == "dismiss":
        result = dedupe_backfill.dismiss(raw_id)
        return (200 if result.get("ok") else 400), result
    if action != "merge":
        return 400, {"ok": False, "error": "action must be merge or dismiss"}
    keep = body.get("keep_id")
    if not isinstance(keep, str) or not keep.strip():
        return 400, {"ok": False, "error": "keep_id is required"}
    result = dedupe_backfill.merge(raw_id, keep)
    return (200 if result.get("ok") else 400), result
