"""Dashboard routes for near-duplicate candidates.

Listing returns ids and the last scan on this process. Merge and dismiss go
through `dedupe_backfill`, which is also what the shell script calls. Scan is
dry-run unless the caller later asks to store those pairs. Nothing here hides
a memory.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import ai_memory_runtime as rt
from app import api_params, dedupe_backfill, dedupe_candidates, dedupe_review, scope_field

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
    user_id = scope_field.query_value(query)
    view = dedupe_candidates.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=size,
        status=status,
        project=project,
        user_id=user_id,
    )
    return 200, {
        "ok": True,
        **view,
        "scan": dedupe_backfill.snapshot(),
        "pre_review": dedupe_review.snapshot(),
    }


def decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Scan and store only queue pairs. Merge hides one id. Dismiss changes nothing."""
    action = body.get("action")
    if action == "scan":
        return _scan(body)
    if action == "store":
        result = dedupe_backfill.store_last()
        return (200 if result.get("ok") else 400), result
    if action == "pre_review":
        result = dedupe_review.start()
        return (200 if result.get("ok") else 400), result
    raw_id = body.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int):
        return 400, {"ok": False, "error": "id must be an integer"}
    if action == "dismiss":
        result = dedupe_backfill.dismiss(raw_id)
        return (200 if result.get("ok") else 400), result
    if action != "merge":
        return 400, {
            "ok": False,
            "error": "action must be scan, store, pre_review, merge, or dismiss",
        }
    keep = body.get("keep_id")
    if not isinstance(keep, str) or not keep.strip():
        return 400, {"ok": False, "error": "keep_id is required"}
    result = dedupe_backfill.merge(raw_id, keep)
    return (200 if result.get("ok") else 400), result


def _scan(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Start a dry-run scan. `write` is ignored so the page cannot skip the report."""
    project = body.get("project")
    if project is None:
        project_name = None
    elif isinstance(project, str):
        project_name = project.strip() or None
    else:
        return 400, {"ok": False, "error": "project must be a string"}
    limit = body.get("limit")
    if limit is None or limit == "":
        cap = None
    elif isinstance(limit, bool) or not isinstance(limit, int):
        return 400, {"ok": False, "error": "limit must be an integer"}
    else:
        cap = limit
    result = dedupe_backfill.start(project=project_name, limit=cap, write_rows=False)
    if not result.get("ok"):
        return 400, result
    return 200, result
