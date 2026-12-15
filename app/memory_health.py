"""Read-only counts over the stored memories. The response has no memory text."""

from __future__ import annotations

from typing import Any

from app import ai_memory_runtime as rt
from app import graphiti_memory, policy


def _reason(payload: dict[str, Any]) -> str:
    raw = payload.get("staging_reason")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:64]
    return "confidence"


def _conflict(payload: dict[str, Any]) -> bool:
    if policy.is_superseded(payload):
        return True
    review = payload.get("workflow_review")
    return isinstance(review, str) and bool(review.strip())


def scan() -> dict[str, Any]:
    """Count unread, staged, expired, orphaned, and conflicting points.

    A missing Qdrant client is an empty board. A failed scroll or a failed
    graph read is reported by the caller as an error.
    """
    if rt.QDRANT_CLIENT is None:
        orphans: dict[str, Any] = {"enabled": False}
        if graphiti_memory.enabled():
            orphans = {"enabled": True, "count": len(set(graphiti_memory.episode_names()))}
        return {
            "ok": True,
            "never_accessed": 0,
            "staging": {"total": 0, "by_reason": {}},
            "expired": 0,
            "orphans": orphans,
            "conflicts": 0,
        }
    never = 0
    expired = 0
    conflicts = 0
    reasons: dict[str, int] = {}
    live: set[str] = set()
    for point in rt._scroll_collection():
        point_id = str(point.id or "")
        if point_id:
            live.add(point_id)
        payload = dict(point.payload or {})
        accessed = payload.get("last_accessed_at")
        if accessed is None or accessed == "":
            never += 1
        if policy.is_staged(payload) and not policy.is_cold(payload):
            reason = _reason(payload)
            reasons[reason] = reasons.get(reason, 0) + 1
        if policy.is_expired(payload):
            expired += 1
        if _conflict(payload):
            conflicts += 1
    if graphiti_memory.enabled():
        missing = {name for name in graphiti_memory.episode_names() if name not in live}
        orphans = {"enabled": True, "count": len(missing)}
    else:
        orphans = {"enabled": False}
    return {
        "ok": True,
        "never_accessed": never,
        "staging": {"total": sum(reasons.values()), "by_reason": reasons},
        "expired": expired,
        "orphans": orphans,
        "conflicts": conflicts,
    }
