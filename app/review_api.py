"""Dashboard routes for the review queue and its archive.

Kept out of `app.dashboard` on purpose: the queue has its own vocabulary (four
tools, three statuses, page filters) plus a second table nobody else reads. The
dashboard file stays the routing table; the rules live here.

`app.review_queue` owns live rows, `app.review_archive` owns cold ones, and this
module is the only place both are reachable over HTTP.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app import ai_memory_runtime as rt
from app import api_params, policy, review_archive, review_queue
from app.ai_memory_reflect import memory_feedback

logger = logging.getLogger("ai-memory-mcp")

_TOOL_CHARS = 16
_STATUS_CHARS = 16
_SCOPE_CHARS = 256
_ID_CHARS = 128
_BATCH_MAX = 200


def queue_listing(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """List live rows. The body stays in Qdrant; this response has ids only."""
    page, error = api_params.integer(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    size, error = api_params.integer(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    filters, error = _filters(query, with_status=True)
    if error:
        return 400, {"ok": False, "error": error}
    view = review_queue.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=size,
        tool=filters["tool"],
        status=filters["status"],
        project=filters["project"],
        user_id=filters["scope_id"],
    )
    return 200, {"ok": True, **view}


def archive_listing(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """List archived rows. Every one of them was pending when it left."""
    page, error = api_params.integer(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    size, error = api_params.integer(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    filters, error = _filters(query, with_status=False)
    if error:
        return 400, {"ok": False, "error": error}
    view = review_archive.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=size,
        tool=filters["tool"],
        project=filters["project"],
        user_id=filters["scope_id"],
    )
    return 200, {"ok": True, **view}


def decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Accept clears staging via useful. Reject records one wrong and keeps the point.

    Neither path deletes the point or writes invalid_at. A repeated decision does
    not call memory_feedback again.
    """
    memory_id = str(body.get("memory_id") or "").strip()
    if not memory_id or len(memory_id) > _ID_CHARS:
        return 400, {"ok": False, "error": "memory_id is required"}
    decision = str(body.get("decision") or "").strip().lower()
    if decision not in {"accept", "reject"}:
        return 400, {"ok": False, "error": "decision must be accept or reject"}
    return decide_one(memory_id, decision)


def decide_one(memory_id: str, decision: str) -> tuple[int, dict[str, Any]]:
    """Apply one decision. Shared verbatim by the single and batch endpoints so
    feedback counts, the `gone` path and repeated-decision behaviour never drift.

    Returns the same (status, payload) shape as `decide`; callers decide how a
    per-item failure is presented.
    """
    row = review_queue.get(rt.BACKUP_HISTORY_DB, memory_id)
    if row is None:
        return 404, {"ok": False, "error": "review item not found"}
    target = "accepted" if decision == "accept" else "rejected"
    if row["status"] == target:
        return 200, {"ok": True, "memory_id": memory_id, "status": target, "unchanged": True}
    if row["tool"] == "pii":
        return _decide_pii(memory_id, decision, target)
    if row["tool"] == "fact_audit":
        return _decide_fact_audit(memory_id, decision, target, row["project"] or None)
    project = row["project"] or None
    verdict = "useful" if decision == "accept" else "wrong"
    result = memory_feedback(memory_id, verdict=verdict, project=project)
    if not result.get("ok"):
        error = str(result.get("error") or "review failed")
        if error == "memory not found" and decision == "reject":
            # 点已经不在了（被清理，或写入时就没落库）。驳回本来就不改 Qdrant，
            # 照旧把行标成 rejected，否则这种残留行在页面上永远点不动，
            # 只能等 TTL 归档。
            if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
                return 503, {"ok": False, "error": "review status was not saved"}
            return 200, {
                "ok": True,
                "memory_id": memory_id,
                "status": target,
                "verdict": verdict,
                "gone": True,
            }
        code = 404 if error == "memory not found" else 400
        return code, {"ok": False, "error": error}
    if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
        return 503, {"ok": False, "error": "review status was not saved"}
    payload = {
        "ok": True,
        "memory_id": memory_id,
        "status": target,
        "verdict": verdict,
        "cite_count": result.get("cite_count"),
        "reject_count": result.get("reject_count"),
    }
    return 200, payload


def _apply_private(memory_id: str) -> tuple[bool, str]:
    """Mark one project-scoped memory private, giving it a default expiry if needed."""
    if rt.QDRANT_CLIENT is None:
        return False, "memory store unavailable"
    points = rt._load_points([memory_id])
    point = points.get(memory_id)
    if point is None:
        return False, "memory not found"
    payload = dict(point.payload or {})
    if rt._is_hidden(payload):
        return False, "memory not found"
    if policy.is_private(payload):
        return True, ""
    scope = str(payload.get("scope") or "").strip().lower()
    project = str(payload.get("project") or "").strip()
    if scope != "project" and not (not scope and project):
        return False, "private requires a project scope"
    changes: dict[str, Any] = {"sensitivity": "private"}
    if not payload.get("expiration_date"):
        changes["expiration_date"] = policy.private_expiration()
    if not rt._acquire_write_lock("pii_private"):
        return False, "memory store is busy, retry shortly"
    try:
        rt.QDRANT_CLIENT.set_payload(
            collection_name=rt.COLLECTION,
            payload=changes,
            points=[memory_id],
            wait=True,
        )
    except Exception:
        logger.exception("pii private apply failed")
        return False, "write failed"
    finally:
        rt.WRITE_LOCK.release()
    rt._invalidate_brief_cache()
    return True, ""


def _decide_pii(memory_id: str, decision: str, target: str) -> tuple[int, dict[str, Any]]:
    """Accept marks the memory private; reject closes the row. Either writes an audit row."""
    from app import memory_audit

    if decision == "reject":
        if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
            return 503, {"ok": False, "error": "review status was not saved"}
        try:
            memory_audit.remember("pii_private_rejected", [memory_id], tool="pii")
        except Exception:
            logger.warning("pii review audit failed", exc_info=True)
        return 200, {
            "ok": True,
            "memory_id": memory_id,
            "status": target,
            "applied": False,
        }
    applied, error = _apply_private(memory_id)
    if not applied:
        code = 404 if error == "memory not found" else 400
        return code, {"ok": False, "error": error}
    if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
        return 503, {"ok": False, "error": "review status was not saved"}
    try:
        memory_audit.remember("pii_private_accepted", [memory_id], tool="pii")
    except Exception:
        logger.warning("pii review audit failed", exc_info=True)
    return 200, {
        "ok": True,
        "memory_id": memory_id,
        "status": target,
        "sensitivity": "private",
        "applied": True,
    }


_FACT_AUDIT_KEYS = ("fact_audit", "fact_audit_score", "fact_audit_reason", "fact_audit_at")


def _clear_fact_audit_marker(memory_id: str) -> tuple[bool, str]:
    """Remove the suspect marker from one point. A missing marker is already clean."""
    if rt.QDRANT_CLIENT is None:
        return False, "memory store unavailable"
    point = rt._load_point(memory_id)
    if point is None:
        return False, "memory not found"
    payload = dict(point.payload or {})
    if rt._is_hidden(payload):
        return False, "memory not found"
    if not any(key in payload for key in _FACT_AUDIT_KEYS):
        return True, ""
    if not rt._acquire_write_lock("fact_audit_clear"):
        return False, "memory store is busy, retry shortly"
    try:
        rt.QDRANT_CLIENT.delete_payload(
            collection_name=rt.COLLECTION,
            keys=list(_FACT_AUDIT_KEYS),
            points=[memory_id],
            wait=True,
        )
    except Exception:
        logger.exception("fact audit clear failed")
        return False, "write failed"
    finally:
        rt.WRITE_LOCK.release()
    return True, ""


def _decide_fact_audit(
    memory_id: str,
    decision: str,
    target: str,
    project: str | None,
) -> tuple[int, dict[str, Any]]:
    """Accept clears the suspect marker; reject keeps it. Both record feedback."""
    from app import memory_audit

    cleared = False
    if decision == "accept":
        cleared, error = _clear_fact_audit_marker(memory_id)
        if not cleared:
            code = 404 if error == "memory not found" else 400
            return code, {"ok": False, "error": error}
    verdict = "useful" if decision == "accept" else "wrong"
    result = memory_feedback(memory_id, verdict=verdict, project=project)
    if not result.get("ok"):
        error = str(result.get("error") or "review failed")
        if error == "memory not found" and decision == "reject":
            if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
                return 503, {"ok": False, "error": "review status was not saved"}
            return 200, {
                "ok": True,
                "memory_id": memory_id,
                "status": target,
                "verdict": verdict,
                "gone": True,
            }
        code = 404 if error == "memory not found" else 400
        return code, {"ok": False, "error": error}
    if not review_queue.set_status(rt.BACKUP_HISTORY_DB, memory_id, target):
        return 503, {"ok": False, "error": "review status was not saved"}
    try:
        action = "fact_audit_accepted" if decision == "accept" else "fact_audit_rejected"
        memory_audit.remember(action, [memory_id], tool="fact_audit")
    except Exception:
        logger.warning("fact audit review audit failed", exc_info=True)
    return 200, {
        "ok": True,
        "memory_id": memory_id,
        "status": target,
        "verdict": verdict,
        "cleared": cleared,
        "cite_count": result.get("cite_count"),
        "reject_count": result.get("reject_count"),
    }


def decide_batch(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Decide many rows in one request. Partial success: the HTTP status reports
    only request-level problems; per-row outcomes live in `results`.

    The browser stays under the 64 KiB body cap by chunking to `_BATCH_MAX`; this
    endpoint processes rows sequentially (no cross-row transaction) so one bad
    row never aborts the rest.
    """
    raw_ids = body.get("memory_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return 400, {"ok": False, "error": "memory_ids must be a non-empty list"}
    if len(raw_ids) > _BATCH_MAX:
        return 400, {"ok": False, "error": f"memory_ids must be at most {_BATCH_MAX} entries"}
    ids: list[str] = []
    for value in raw_ids:
        memory_id = str(value or "").strip()
        if not memory_id or len(memory_id) > _ID_CHARS:
            return 400, {"ok": False, "error": "memory_ids contains an invalid id"}
        if memory_id not in ids:
            ids.append(memory_id)
    decision = str(body.get("decision") or "").strip().lower()
    if decision not in {"accept", "reject"}:
        return 400, {"ok": False, "error": "decision must be accept or reject"}
    if body.get("dry_run") is True:
        return 200, preview_decide(ids, decision)

    results: list[dict[str, Any]] = []
    succeeded = skipped = failed = 0
    for memory_id in ids:
        status, payload = decide_one(memory_id, decision)
        if status == 200:
            changed = not payload.get("unchanged", False)
            if changed:
                succeeded += 1
            else:
                skipped += 1
            item = {"memory_id": memory_id, "ok": True, "changed": changed}
            item.update({key: value for key, value in payload.items() if key != "ok"})
        else:
            failed += 1
            item = {
                "memory_id": memory_id,
                "ok": False,
                "error": str(payload.get("error") or "review failed"),
            }
        results.append(item)
    return 200, {
        "ok": True,
        "total": len(ids),
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }


def restore(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Put one archived row back in the queue as pending, restarting its clock."""
    archive_id, error = _archive_id(body)
    if error:
        return 400, {"ok": False, "error": error}
    ok, reason = review_archive.restore(rt.BACKUP_HISTORY_DB, archive_id)
    if ok:
        return 200, {"ok": True, "archive_id": archive_id, "status": "pending"}
    if reason == "archive row not found":
        return 404, {"ok": False, "error": reason}
    if reason == "memory already in the review queue":
        return 409, {"ok": False, "error": reason}
    return 503, {"ok": False, "error": reason or "restore failed"}


def memory_review_list(
    status: str = "pending",
    project: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Pending review rows plus a short excerpt. The queue itself stores no body."""
    raw_limit = None if limit is None else str(limit)
    size, error = api_params.integer(raw_limit, 20, 1, 50, "limit")
    if error:
        return {"ok": False, "error": error}
    query = {"page": "1", "page_size": str(size), "status": (status or "pending").strip()}
    if project:
        query["project"] = project
    code, payload = queue_listing(query)
    if code != 200:
        return payload
    from app.ai_memory_search import memory_get

    records: list[dict[str, Any]] = []
    for row in payload.get("records") or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        memory_id = str(row.get("memory_id") or "")
        current = memory_get(memory_id) if memory_id else {}
        text = ""
        if isinstance(current, dict):
            memory = current.get("memory")
            if isinstance(memory, dict):
                text = str(memory.get("memory") or "")
        flat = " ".join(text.split())
        item["excerpt"] = flat if len(flat) <= 160 else flat[:159] + "…"
        item["active"] = bool(current.get("active")) if isinstance(current, dict) else False
        records.append(item)
    return {
        "ok": True,
        "count": len(records),
        "total": payload.get("pagination", {}).get("total", len(records)),
        "records": records,
    }


def preview_decide(memory_ids: list[str], decision: str) -> dict[str, Any]:
    """Impact list for review decisions. Does not write."""
    verdict = str(decision or "").strip().lower()
    if verdict not in {"accept", "reject"}:
        return {"ok": False, "error": "decision must be accept or reject"}
    items: list[dict[str, Any]] = []
    for memory_id in memory_ids:
        row = review_queue.get(rt.BACKUP_HISTORY_DB, memory_id)
        if row is None:
            items.append({"memory_id": memory_id, "ok": False, "error": "review item not found"})
            continue
        target = "accepted" if verdict == "accept" else "rejected"
        items.append(
            {
                "memory_id": memory_id,
                "ok": True,
                "status": row.get("status"),
                "target": target,
                "tool": row.get("tool"),
                "unchanged": row.get("status") == target,
            }
        )
    return {
        "ok": True,
        "dry_run": True,
        "decision": verdict,
        "count": len(items),
        "items": items,
    }


def memory_review_decide(
    decision: str,
    memory_id: str | None = None,
    memory_ids: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Accept or reject one row, or many. Accept clears staging. Reject keeps the point."""
    ids: list[str] = []
    if isinstance(memory_id, str) and memory_id.strip():
        ids.append(memory_id.strip())
    for value in memory_ids or []:
        text = str(value or "").strip()
        if text and text not in ids:
            ids.append(text)
    if not ids:
        return {"ok": False, "error": "memory_id is required"}
    if dry_run:
        return preview_decide(ids, decision)
    if len(ids) == 1:
        _code, payload = decide({"memory_id": ids[0], "decision": decision})
        return payload
    _code, payload = decide_batch({"memory_ids": ids, "decision": decision})
    return payload


def forget(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Drop one archive row. The memory it pointed at stays where it is."""
    archive_id, error = _archive_id(body)
    if error:
        return 400, {"ok": False, "error": error}
    if not review_archive.forget(rt.BACKUP_HISTORY_DB, archive_id):
        return 404, {"ok": False, "error": "archive row not found"}
    return 200, {"ok": True, "archive_id": archive_id}


def _filters(query: Mapping[str, str], *, with_status: bool) -> tuple[dict[str, str], str | None]:
    """Trim the shared filters and reject a tool or status outside the vocabulary."""
    found: dict[str, str] = {}
    limits = {"tool": _TOOL_CHARS, "project": _SCOPE_CHARS, "scope_id": _SCOPE_CHARS}
    if with_status:
        limits["status"] = _STATUS_CHARS
    for name, limit in limits.items():
        value = api_params.blank(query.get(name)) or ""
        if len(value) > limit:
            return found, f"{name} must be at most {limit} characters"
        found[name] = value
    if not found.get("scope_id"):
        legacy = api_params.blank(query.get("user_id")) or ""
        if len(legacy) > _SCOPE_CHARS:
            return found, f"user_id must be at most {_SCOPE_CHARS} characters"
        found["scope_id"] = legacy
    found.setdefault("status", "")
    if found["tool"] and found["tool"] not in policy.REVIEW_TOOLS:
        return (
            found,
            "tool must be distill, evolve, summary, absorb, injection, gap_cluster, "
            "pii, fact_audit, or cross_scope",
        )
    if found["status"] and found["status"] not in policy.REVIEW_STATUSES:
        return found, "status must be pending, accepted, or rejected"
    return found, None


def _archive_id(body: Mapping[str, Any]) -> tuple[int, str | None]:
    value = body.get("archive_id")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return 0, "archive_id must be a positive integer"
    return value, None
