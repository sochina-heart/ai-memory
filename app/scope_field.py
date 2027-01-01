"""Scope key stored on each memory.

The live payload field is `scope_id`. Values stay `global`, `project:<hash>`,
or `group:<hash>`. Old points, exports, and queue files may still carry
`user_id`; readers accept that name and writers store only `scope_id`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from qdrant_client import models

logger = logging.getLogger("ai-memory-mcp")

FIELD = "scope_id"
LEGACY = "user_id"


def payload_scope(payload: Mapping[str, Any] | None, default: str = "global") -> str:
    """Return the scope key. Prefer `scope_id`; fall back to legacy `user_id`."""
    if not payload:
        return default
    current = str(payload.get(FIELD) or "").strip()
    legacy = str(payload.get(LEGACY) or "").strip()
    if current and legacy and current != legacy:
        logger.error(
            "scope field conflict scope_id=%s user_id=%s; using scope_id",
            current,
            legacy,
        )
    return current or legacy or default


def normalize_payload(payload: dict[str, Any], default: str = "global") -> dict[str, Any]:
    """Write `scope_id` and drop the legacy key. Used on import and migration."""
    payload[FIELD] = payload_scope(payload, default=default)
    payload.pop(LEGACY, None)
    return payload


def condition(user_ids: Sequence[str] | str) -> models.Filter:
    """Match `scope_id`, or legacy `user_id` on points not yet renamed."""
    if isinstance(user_ids, str):
        values = [user_ids]
    else:
        values = [str(item) for item in user_ids if str(item)]
    if not values:
        values = ["global"]
    if len(values) == 1:
        match_new: models.FieldCondition = models.FieldCondition(
            key=FIELD, match=models.MatchValue(value=values[0])
        )
        match_old: models.FieldCondition = models.FieldCondition(
            key=LEGACY, match=models.MatchValue(value=values[0])
        )
    else:
        match_new = models.FieldCondition(key=FIELD, match=models.MatchAny(any=values))
        match_old = models.FieldCondition(key=LEGACY, match=models.MatchAny(any=values))
    return models.Filter(should=[match_new, match_old])


def filter_values(filters: Mapping[str, Any] | None) -> Any:
    """Read a store filter that may still use the legacy key."""
    if not filters:
        return None
    if FIELD in filters:
        return filters.get(FIELD)
    return filters.get(LEGACY)


def query_value(query: Mapping[str, Any] | None) -> str:
    """Dashboard query or body: `scope_id` wins, legacy `user_id` still accepted."""
    if not query:
        return ""
    current = query.get(FIELD)
    if isinstance(current, str) and current.strip():
        return current.strip()
    legacy = query.get(LEGACY)
    if isinstance(legacy, str):
        return legacy.strip()
    return ""
