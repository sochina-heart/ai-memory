from __future__ import annotations

import gzip
import hashlib
import inspect
import io
import json
import os
import socket
import ssl
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import activity as activity_lib
from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from app import (
    backup_artifacts,
    backup_gate,
    backup_history,
    embed_lane,
    graphiti_backup,
    http_limits,
    onnx_status,
    policy,
    qdrant_backup,
    schedule_plan,
    schedule_state,
    scope_field,
    state_backup,
)
from app import consolidate as consolidate_lib
from app import distill_queue as distill_queue_lib
from app import embed_cache as embed_cache_lib
from app import env as env_config
from app import reflexion as reflexion_lib
from app import summary as summary_lib
from app import vectors as vectors_lib
from app.graph import entity_key

_env = env_config.read_str


def _keep_secrets() -> bool:
    return rt.SECRET_POLICY == "allow"


def _queue_review(
    tool: str,
    memory_id: str,
    *,
    user_id: str,
    project: str | None,
    payload: Mapping[str, Any],
    refresh: bool = False,
) -> None:
    """Record one organized product. Failures stay inside the queue module."""
    if not memory_id or not policy.review_eligible(payload):
        return
    # Two signals, either one is enough: staging held it back, or the writer is
    # on the low-trust list (which covers a hook product whose staging a later
    # pass cleared). Both are read at call time so a page edit applies at once.
    if not policy.needs_review(payload, rt.REVIEW_SCOPE, low_writers=rt.TRUST_LOW):
        return
    from app import review_queue

    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool=tool,
        memory_id=memory_id,
        user_id=user_id,
        project=project or "",
        enters_search=not policy.is_summary_layer(payload),
        refresh=refresh,
    )


def _screen_text(text: str, tool: str) -> str | None:
    """Return text to keep, or None when the policy rejects the whole value."""
    result = rt.screen_secret(text, tool)
    if result.action == "reject":
        return None
    return result.text


def _screen_action(action: consolidate_lib.Action, tool: str) -> consolidate_lib.Action | None:
    if action.op == "link":
        source = _screen_text(action.source, tool)
        relation = _screen_text(action.relation, tool)
        target = _screen_text(action.target, tool)
        if source is None or relation is None or target is None:
            return None
        return consolidate_lib.Action(
            "link", action.category, action.text, action.old_id, source, relation, target
        )
    text = _screen_text(action.text, tool)
    if text is None:
        return None
    return consolidate_lib.Action(
        action.op,
        action.category,
        text,
        action.old_id,
        action.source,
        action.relation,
        action.target,
    )


def _screen_actions(
    actions: Sequence[consolidate_lib.Action], tool: str
) -> list[consolidate_lib.Action]:
    kept: list[consolidate_lib.Action] = []
    for action in actions:
        screened = _screen_action(action, tool)
        if screened is not None:
            kept.append(screened)
    return kept


def _put_payload_text(payload: dict[str, Any], text: str) -> None:
    for key in ("data", "memory", "text"):
        if isinstance(payload.get(key), str) and str(payload.get(key)).strip():
            payload[key] = text
            break
    else:
        payload["data"] = text
    if "hash" in payload:
        # Exact-text payload fingerprint kept compatible with existing points.
        # nosemgrep: ai-memory-weak-hash
        payload["hash"] = hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()
    if "norm_hash" in payload:
        payload["norm_hash"] = policy.text_digest(text)


mcp = None  # set by ai_memory_mcp façade

# memory_import reads a gzip export into memory. Cap both the file and the
# inflated JSON so a tiny bomb cannot exhaust the process.
MAX_EXPORT_BYTES = 32 * 1024 * 1024
_PAYLOAD_INDEX_FIELDS = (
    "scope_id",
    "user_id",
    "hash",
    "norm_hash",
    "kind",
    "category",
    "tags",
    "workflow_review",
    "superseded_by",
    "expiration_date",
)
# Distill BLPOP waits at most 20s. The Redis socket must give up after that.
_REDIS_SOCKET_TIMEOUT = 30.0
# Query-vector cache talks to Garnet/Redis on the search path. A stalled hop
# must fail fast so search can fall through to the local embedder.
_EMBED_CACHE_SOCKET_TIMEOUT = 1.0
# One maintenance pass reads at most this many filtered pages, then resumes later.
_MAINTENANCE_PAGE = 256
_BACKFILL_SCROLL_PAGES = 4
_EVOLVE_SCROLL_PAGES = 4
_BACKFILL_SKIP_KINDS = (consolidate_lib.KIND_FACT, reflexion_lib.KIND_LESSON)
_BACKFILL_SKIP_CATEGORIES = ("command", "summary", "workflow")
_BACKFILL_SKIP_SOURCES = (
    consolidate_lib.FACT_SOURCE,
    consolidate_lib.TOPIC_SOURCE,
    summary_lib.SUMMARY_SOURCE,
    reflexion_lib.SELF_EVO_SOURCE,
    "reflexion",
    "core",
    "document",
    "user-decision",
)
_EVOLVE_SKIP_CATEGORIES = ("command", "summary")
_evolve_order_broken = False


def _fold_summary_point(
    buckets: dict[str, dict[str, Any]],
    point: Any,
    day: date,
    tz: Any,
    user_ids: set[str] | None,
) -> None:
    """Drop one point into the day's per-scope buckets. Hidden rows stay out."""
    day_iso = day.isoformat()
    payload = point.payload or {}
    user_id = scope_field.payload_scope(payload)
    if user_ids is not None and user_id not in user_ids:
        return
    bucket = buckets.setdefault(
        user_id,
        {"items": [], "existing_id": None, "label": None},
    )
    if (
        payload.get("source") == summary_lib.SUMMARY_SOURCE
        and str(payload.get("summary_date") or "") == day_iso
    ):
        bucket["existing_id"] = bucket["existing_id"] or str(point.id)
        return
    if rt._is_hidden(payload) or payload.get("category") == "summary":
        return
    if policy.is_private(payload):
        return
    created = rt._parse_ts(payload.get("created_at"))
    updated = rt._parse_ts(payload.get("updated_at"))
    if not summary_lib.on_local_day(created, updated, day, tz=tz):
        return
    text = rt._payload_text(payload)
    if not text:
        return
    screened = _screen_text(text, "memory_summarize")
    if screened is None:
        return
    project_name = payload.get("project")
    if isinstance(project_name, str) and project_name.strip() and not bucket["label"]:
        bucket["label"] = project_name.strip()
    bucket["items"].append(
        summary_lib.SummaryItem(
            category=str(payload.get("category") or "fact"),
            text=screened,
            when=updated or created,
        )
    )


def _ready_summary_batches(buckets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    ready: list[dict[str, Any]] = []
    for user_id, bucket in buckets.items():
        chosen = summary_lib.choose_items(bucket["items"], limit=rt.SUMMARY_MAX_ITEMS)
        if not chosen:
            continue
        label = bucket["label"] or ("global" if user_id == "global" else user_id)
        ready.append(
            {
                "user_id": user_id,
                "label": label,
                "items": chosen,
                "existing_id": bucket["existing_id"],
            }
        )
    ready.sort(key=lambda row: len(row["items"]), reverse=True)
    return ready[: rt.SUMMARY_MAX_SCOPES]


def _summary_batches(day: date, user_ids: set[str] | None) -> list[dict[str, Any]]:
    """Group one local day's writes by scope. Existing digests for that day are kept
    so a rerun replaces them instead of inserting another."""
    tz = datetime.now().astimezone().tzinfo
    assert tz is not None
    buckets: dict[str, dict[str, Any]] = {}
    for point in _iter_collection_points():
        _fold_summary_point(buckets, point, day, tz, user_ids)
    return _ready_summary_batches(buckets)


def _store_summary(
    batch: dict[str, Any],
    text: str,
    day: date,
    *,
    vector: list[float] | None = None,
) -> str:
    user_id = str(batch["user_id"])
    scope = "global" if user_id == "global" else "project"
    metadata: dict[str, Any] = {
        "category": "summary",
        "source": summary_lib.SUMMARY_SOURCE,
        "summary_date": day.isoformat(),
        "norm_hash": rt._text_digest(text),
        "canonical_key": policy.canonical_key(user_id, text),
        "scope": scope,
    }
    if scope == "project":
        metadata["project"] = batch["label"]
    existing_id = batch.get("existing_id")
    if existing_id:
        rt.memory.update(memory_id=existing_id, text=text, metadata=metadata, vector=vector)
        rt.HYBRID_CACHE.touch(str(existing_id), text)
        rt._invalidate_brief_cache()
        queued = str(existing_id)
        refresh = True
    else:
        result = rt.memory.add(
            [{"role": "user", "content": text}],
            user_id=user_id,
            metadata=metadata,
            vector=vector,
        )
        rows = write._add_results(result)
        queued = next((str(row["id"]) for row in rows if row.get("id")), "")
        refresh = False
        if queued:
            rt.HYBRID_CACHE.upsert(user_id, queued, text)
            rt._invalidate_brief_cache()
    if queued:
        _queue_review(
            "summary",
            queued,
            user_id=user_id,
            project=str(metadata.get("project") or ""),
            payload={**metadata, "data": text},
            refresh=refresh,
        )
    return queued


def _run_summary(day: date, user_ids: set[str] | None) -> dict[str, Any]:
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "summary requires Qdrant"}
    return _commit_summary(day, _summary_batches(day, user_ids))


def _commit_summary(day: date, batches: list[dict[str, Any]]) -> dict[str, Any]:
    drafts: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for batch in batches:
        prompt = summary_lib.build_prompt(day, str(batch["label"]), batch["items"])
        try:
            raw = rt._llm_summary(prompt, task="summary")
        except Exception:
            rt.logger.exception("summary generation failed for scope %s", batch["user_id"])
            skipped.append({"scope": str(batch["label"]), "reason": "llm_failed"})
            continue
        text = summary_lib.clean_summary_text(raw)
        if text is None:
            skipped.append({"scope": str(batch["label"]), "reason": "empty"})
            continue
        screened = _screen_text(text, "memory_summarize")
        if screened is None:
            skipped.append({"scope": str(batch["label"]), "reason": "secret"})
            continue
        drafts.append({**batch, "text": screened})

    if not drafts:
        return {
            "ok": True,
            "day": day.isoformat(),
            "count": 0,
            "stored": [],
            "skipped": skipped,
            "note": "nothing_to_summarize",
        }

    vectors: dict[int, list[float]] = {}
    ready: list[dict[str, Any]] = []
    for draft in drafts:
        try:
            vectors[id(draft)] = _embed_text(draft["text"], "add")
        except Exception:
            rt.logger.exception("summary embed failed for scope %s", draft["user_id"])
            skipped.append({"scope": str(draft["label"]), "reason": "embed_failed"})
            continue
        ready.append(draft)
    if not ready:
        return {
            "ok": True,
            "day": day.isoformat(),
            "count": 0,
            "stored": [],
            "skipped": skipped,
            "note": "nothing_to_summarize",
        }

    acquired = rt._acquire_write_lock("_run_summary")
    if not acquired:
        return {"ok": False, "error": "memory store is busy, retry shortly", "day": day.isoformat()}
    stored: list[dict[str, Any]] = []
    graph_rows: list[dict[str, Any]] = []
    try:
        for draft in ready:
            try:
                memory_id = _store_summary(draft, draft["text"], day, vector=vectors.get(id(draft)))
            except Exception:
                rt.logger.exception("summary store failed for scope %s", draft["user_id"])
                skipped.append({"scope": str(draft["label"]), "reason": "store_failed"})
                continue
            scope = "global" if draft["user_id"] == "global" else "project"
            stored.append(
                {
                    "id": memory_id,
                    "scope": scope,
                    "project": None if draft["user_id"] == "global" else draft["label"],
                    "memories": len(draft["items"]),
                    "summary": draft["text"],
                }
            )
            if memory_id:
                graph_rows.append(
                    {
                        "id": memory_id,
                        "user_id": str(draft["user_id"]),
                        "scope": scope,
                        "text": draft["text"],
                        "project": None if scope == "global" else draft["label"],
                    }
                )
    finally:
        rt.WRITE_LOCK.release()
    for row in graph_rows:
        rt.GRAPH.upsert(
            memory_id=row["id"],
            user_id=row["user_id"],
            scope=row["scope"],
            text=row["text"],
            category="summary",
            project=row["project"],
        )
    return {
        "ok": True,
        "day": day.isoformat(),
        "count": len(stored),
        "stored": stored,
        "skipped": skipped,
    }


_summary_walk_day: date | None = None
_summary_walk_buckets: dict[str, dict[str, Any]] | None = None


def _summary_reset() -> None:
    """Drop a half-finished daily walk. The next slice starts over."""
    global _summary_walk_day, _summary_walk_buckets
    _summary_walk_day = None
    _summary_walk_buckets = None
    rt._SCAN_CURSORS.pop("summary", None)


def _summary_slice(day: date) -> tuple[bool, bool, dict[str, Any] | None]:
    """Fold one budget of points. The model runs only after the cursor wraps.

    Returns `(finished, failed, result)`. A failed page keeps the buckets and
    the cursor so the next slice retries that page.
    """
    global _summary_walk_day, _summary_walk_buckets
    from app import collection_scan

    if rt.QDRANT_CLIENT is None:
        _summary_reset()
        return True, True, {"ok": False, "error": "summary requires Qdrant"}
    if _summary_walk_day != day or _summary_walk_buckets is None:
        _summary_walk_day = day
        _summary_walk_buckets = {}
        rt._SCAN_CURSORS.pop("summary", None)
    chunk = collection_scan.read_budget("summary")
    tz = datetime.now().astimezone().tzinfo
    assert tz is not None
    for point in chunk.points:
        _fold_summary_point(_summary_walk_buckets, point, day, tz, None)
    if chunk.failed:
        return False, True, None
    if not chunk.wrapped:
        return False, False, None
    buckets = _summary_walk_buckets
    _summary_reset()
    return True, False, _commit_summary(day, _ready_summary_batches(buckets))


def _resolve_summary_day(day: str | None) -> tuple[date | None, str | None]:
    if day is None or not str(day).strip():
        return summary_lib.previous_local_day(datetime.now().astimezone()), None
    try:
        return date.fromisoformat(str(day).strip()), None
    except ValueError:
        return None, "day must be YYYY-MM-DD"


# Bound at import so a test can put this function back after patching rt._enqueue_distill.
_enqueue_distill = rt._enqueue_distill


def _mark_distilled(memory_ids: Sequence[str]) -> None:
    if rt.QDRANT_CLIENT is None or not memory_ids:
        return
    stamp = datetime.now(UTC).isoformat()
    try:
        rt.QDRANT_CLIENT.set_payload(
            collection_name=rt.COLLECTION,
            payload={"distilled_on": stamp},
            points=[str(memory_id) for memory_id in memory_ids],
            wait=True,
        )
    except Exception:
        rt.logger.debug("distill stamp failed for %d ids", len(memory_ids), exc_info=True)


def _embed_text(text: str, action: str = "add") -> list[float]:
    return rt.memory.embedding_model.embed(text, action)


def _embed_texts(texts: Sequence[str], action: str = "add") -> list[list[float]]:
    """Prefer one batched embeddings call. Fall back to `_embed_text` per row."""
    rows = [text for text in texts]
    if not rows:
        return []
    embedder = rt.memory.embedding_model
    many = getattr(embedder, "embed_many", None)
    if callable(many):
        try:
            vectors = [list(vector) for vector in many(rows, action)]
            if len(vectors) == len(rows):
                return vectors
            rt.logger.warning(
                "batch embed returned %s vectors for %s texts", len(vectors), len(rows)
            )
        except Exception:
            rt.logger.warning("batch embed failed; embedding one by one", exc_info=True)
    return [_embed_text(text, action) for text in rows]


def _resolve_core_write(
    user_id: str,
    promotions: Sequence[str],
    *,
    current: str,
    merged: str | None,
    vector: list[float] | None,
) -> tuple[str | None, list[float] | None, tuple[str, str] | None]:
    """Choose the core write while holding WRITE_LOCK. Never calls the network.

    Returns `(apply_text, apply_vector, retry)`. `retry` is `(text, basis)` when
    the live core moved and the replacement must be embedded after the lock drops.
    """
    if not merged:
        return None, None, None
    point = write._find_core(user_id)
    fresh = rt._payload_text(point.payload or {}) if point is not None else ""
    if fresh == current:
        return merged, vector, None
    redone = consolidate_lib.merge_core(
        fresh,
        promotions,
        max_chars=policy.core_slot_limit("who", rt.CORE_MAX_CHARS),
    )
    if not redone:
        return None, None, None
    return None, None, (redone, fresh)


def _apply_retried_core(
    user_id: str,
    scope: str,
    project: str | None,
    text: str,
    basis: str,
) -> tuple[str, str, str, str | None, str | None] | None:
    """Embed a re-merged core outside the lock, then store it if core is unchanged."""
    try:
        vector = _embed_text(text, "add")
    except Exception:
        rt.logger.exception("core re-embed failed after core moved")
        return None
    acquired = rt._acquire_write_lock("_apply_retried_core")
    if not acquired:
        rt.logger.warning("core promotion skipped; write lock busy after re-embed")
        return None
    try:
        point = write._find_core(user_id)
        fresh = rt._payload_text(point.payload or {}) if point is not None else ""
        if fresh != basis:
            rt.logger.info("core moved again; skipping this promotion")
            return None
        action, core_id, retired_id, invalid_at = write._apply_core(
            user_id, scope, project, text, vector=vector
        )
        if not core_id or action == "same":
            return None
        return action, core_id, text, retired_id, invalid_at
    finally:
        rt.WRITE_LOCK.release()


def _find_active_fact(user_id: str, text: str) -> Any | None:
    """Unhidden fact with the same normalized text. Staged facts still match."""
    if rt.QDRANT_CLIENT is None or not text:
        return None
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(
                key="norm_hash", match=rt.models.MatchValue(value=rt._text_digest(text))
            ),
            rt.models.FieldCondition(
                key="kind", match=rt.models.MatchValue(value=consolidate_lib.KIND_FACT)
            ),
        ]
    )
    try:
        points, _offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=16,
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        rt.logger.warning("fact replay lookup failed", exc_info=True)
        return None
    for point in points:
        payload = point.payload or {}
        if payload.get("kind") != consolidate_lib.KIND_FACT or rt._is_hidden(payload):
            continue
        if policy.is_topic_card(payload):
            continue
        return point
    return None


def _reproduced_confidence(previous: Any, new: float) -> float:
    """Second independent copy keeps the higher score and at least 0.6."""
    try:
        old = float(previous) if previous not in (None, "") else 0.0
    except (TypeError, ValueError):
        old = 0.0
    score = min(1.0, max(old, new, 0.6))
    normalized = policy.normalize_confidence(round(score, 3))
    return 0.6 if normalized is None else normalized


def _valid_expiration(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return policy.normalize_expiration_date(value)
    except ValueError:
        return None


def _tighten_fact_expiration(point: Any, proposed: str | None) -> None:
    """Fill a missing fact date, or replace it only when the new date is earlier.

    A non-date value already stored by the caller is left alone. The episode
    payload is never passed here.
    """
    if not proposed or rt.QDRANT_CLIENT is None:
        return
    raw = (point.payload or {}).get("expiration_date")
    if raw not in (None, ""):
        text = str(raw).strip()
        if len(text) != 10:
            return
        try:
            current_day = date.fromisoformat(text)
        except ValueError:
            return
        if date.fromisoformat(proposed) >= current_day:
            return
    rt.QDRANT_CLIENT.set_payload(
        collection_name=rt.COLLECTION,
        payload={"expiration_date": proposed},
        points=[str(point.id)],
        wait=True,
    )
    if isinstance(point.payload, dict):
        point.payload["expiration_date"] = proposed


def _fact_expiration(
    action: consolidate_lib.Action,
    episodes: Sequence[tuple[str, str]],
    anchors: Mapping[str, datetime | None],
) -> str | None:
    """Date for one distilled fact. Commands and path lines stay undated."""
    if policy.looks_like_command(action.text) or action.category == "command":
        return None
    episode_id = consolidate_lib.attribute_episode(action.text, episodes)
    return policy.relative_expiration(action.text, anchors.get(episode_id))


def _promote_reproduced_fact(point: Any, confidence: float, episode_ids: Sequence[str]) -> str:
    """Clear staging when another episode restates a fact. Keep the same point id."""
    payload = point.payload or {}
    point_id = str(point.id)
    stored = str(payload.get("episode_id") or "").strip()
    if not any(episode_id and episode_id != stored for episode_id in episode_ids):
        return point_id
    merged = _reproduced_confidence(payload.get("provenance_confidence"), confidence)
    if rt.QDRANT_CLIENT is not None:
        rt.QDRANT_CLIENT.set_payload(
            collection_name=rt.COLLECTION,
            payload={"provenance_confidence": merged},
            points=[point_id],
            wait=True,
        )
        rt.QDRANT_CLIENT.delete_payload(
            collection_name=rt.COLLECTION,
            keys=["staging", "staging_reason"],
            points=[point_id],
            wait=True,
        )
    rt.HYBRID_CACHE.upsert(
        scope_field.payload_scope(payload),
        point_id,
        rt._payload_text(payload),
    )
    rt._invalidate_brief_cache()
    return point_id


def _store_fact(
    user_id: str,
    scope: str,
    project: str | None,
    action: consolidate_lib.Action,
    episode_id: str,
    *,
    supersedes: str | None = None,
    vector: list[float] | None = None,
    sources: Sequence[str] = (),
    episode_ids: Sequence[str] = (),
    expiration_date: str | None = None,
    review_tool: str | None = None,
) -> str:
    if policy.looks_like_command(action.text) or action.category == "command":
        return ""
    expiration = _valid_expiration(expiration_date)
    confidence = policy.normalize_confidence(
        consolidate_lib.fact_confidence(action.text, sources, action.category)
    )
    existing = _find_active_fact(user_id, action.text)
    if existing is None and action.op == "confirm" and action.old_id:
        loaded = rt._load_point(action.old_id)
        if loaded is not None and not rt._is_hidden(loaded.payload or {}):
            existing = loaded
    if action.op == "confirm":
        if existing is None or confidence is None:
            return ""
        kept = _promote_reproduced_fact(existing, confidence, episode_ids)
        _tighten_fact_expiration(existing, expiration)
        return kept
    if (
        existing is not None
        and policy.is_fact_layer(existing.payload or {})
        and confidence is not None
    ):
        kept = _promote_reproduced_fact(existing, confidence, episode_ids)
        _tighten_fact_expiration(existing, expiration)
        return kept
    if existing is not None and policy.is_fact_layer(existing.payload or {}):
        return str(existing.id)
    contained = None
    if not supersedes:
        contained = _contained_fact_id(user_id, action.text)
        if contained:
            supersedes = contained
    metadata: dict[str, Any] = {
        "scope": scope,
        "project": project,
        "category": action.category,
        "source": consolidate_lib.FACT_SOURCE,
        "kind": consolidate_lib.KIND_FACT,
        "episode_id": episode_id,
        "norm_hash": rt._text_digest(action.text),
        "canonical_key": policy.canonical_key(user_id, action.text),
        "storage_tier": policy.STORAGE_HOT,
    }
    if confidence is not None:
        metadata["provenance_confidence"] = confidence
        if confidence < 0.6 and not policy.staging_excluded(
            {
                "category": action.category,
                "source": consolidate_lib.FACT_SOURCE,
                "data": action.text,
            }
        ):
            metadata["staging"] = True
    if supersedes:
        metadata["supersedes"] = supersedes
    if expiration:
        metadata["expiration_date"] = expiration
    metadata = {key: value for key, value in metadata.items() if value}
    result = rt.memory.add(
        [{"role": "user", "content": action.text}],
        user_id=user_id,
        metadata=metadata,
        vector=vector,
        expiration_date=expiration,
    )
    rows = write._add_results(result)
    memory_id = next((str(row["id"]) for row in rows if row.get("id")), "")
    if memory_id:
        rt.HYBRID_CACHE.upsert(user_id, memory_id, action.text)
        rt._invalidate_brief_cache()
        if review_tool:
            _queue_review(
                review_tool,
                memory_id,
                user_id=user_id,
                project=project,
                payload={**metadata, "data": action.text},
            )
    if contained and memory_id and memory_id != contained and rt.QDRANT_CLIENT is not None:
        write._hide_superseded(contained, memory_id, None)
    return memory_id


def _contained_fact_id(user_id: str, text: str) -> str | None:
    """Unhidden distilled fact whose normalized text is strictly inside `text`.

    The longest contained fact wins, so a short fragment does not hide a longer
    one. Core slots, summaries, and document chunks are not candidates.
    """
    if rt.QDRANT_CLIENT is None or not text:
        return None
    best_id = ""
    best_len = -1
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(
                key="kind", match=rt.models.MatchValue(value=consolidate_lib.KIND_FACT)
            ),
        ]
    )
    for point in _iter_collection_points(scroll_filter=scroll_filter):
        payload = point.payload or {}
        if not policy.is_fact_layer(payload) or rt._is_hidden(payload):
            continue
        old = rt._payload_text(payload)
        if not write._extends(text, old):
            continue
        length = len(policy.norm_text(old))
        if length > best_len:
            best_id = str(point.id)
            best_len = length
    return best_id or None


def _scroll_user_facts(user_id: str) -> list[consolidate_lib.ExistingFact]:
    """Load active facts for one scope. `kind` is filtered in Qdrant, not in Python."""
    facts: list[consolidate_lib.ExistingFact] = []
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(
                key="kind", match=rt.models.MatchValue(value=consolidate_lib.KIND_FACT)
            ),
        ]
    )
    for point in _iter_collection_points(scroll_filter=scroll_filter):
        payload = point.payload or {}
        if payload.get("kind") != consolidate_lib.KIND_FACT:
            continue
        if rt._is_hidden(payload) or policy.is_topic_card(payload):
            continue
        text = rt._payload_text(payload)
        if text:
            facts.append(consolidate_lib.ExistingFact(str(point.id), text))
    return facts


def _distill_group(user_id: str, episode_ids: Sequence[str]) -> dict[str, int]:
    """Turn one scope's new episodes into facts. Failures leave them unmarked."""
    counts = {"facts": 0, "links": 0, "promoted": 0}
    if rt.QDRANT_CLIENT is None or not episode_ids:
        return counts
    loaded = rt._load_points(list(episode_ids))
    episodes: list[tuple[str, str]] = []
    skip_stamp: list[str] = []
    project = None
    for memory_id in episode_ids:
        point = loaded.get(str(memory_id))
        if point is None:
            continue
        payload = point.payload or {}
        # The scan and the queue share one gate. A stray id is stamped so a
        # redelivery cannot call the model. Facts are not episodes and stay unstamped.
        if not _is_distill_episode(payload):
            kind = str(payload.get("kind") or "").strip()
            if not payload.get("distilled_on") and kind != consolidate_lib.KIND_FACT:
                skip_stamp.append(memory_id)
            continue
        text = rt._payload_text(payload)
        if project is None:
            project_name = payload.get("project")
            if isinstance(project_name, str) and project_name.strip():
                project = project_name.strip()
        screened = _screen_text(text, "distill")
        if screened is None:
            skip_stamp.append(memory_id)
            continue
        episodes.append((memory_id, screened))
    if skip_stamp:
        _mark_distilled(skip_stamp)
    if not episodes:
        return counts
    facts = _scroll_user_facts(user_id)
    scope = "global" if user_id == "global" else "project"
    label = project or ("global" if user_id == "global" else user_id)
    episode_texts = [text for _memory_id, text in episodes]
    raw = rt._llm_summary(
        consolidate_lib.build_prompt(label, episode_texts, [fact.text for fact in facts]),
        consolidate_lib.SYSTEM_PROMPT,
        task="distill",
    )
    planned = consolidate_lib.plan(
        facts,
        _screen_actions(consolidate_lib.parse_lines(raw), "distill"),
        sources=episode_texts,
        keep_secrets=_keep_secrets(),
        confirm_existing=True,
    )
    graph_facts: list[tuple[str, str, str]] = []
    links: list[consolidate_lib.Action] = []
    promotions: list[str] = []
    fact_id = ""
    fact_ids_by_episode: dict[str, list[str]] = {}
    core_update: tuple[str, str, str, str | None, str | None] | None = None
    edges: list[tuple[str, str, str]] = []
    store_actions = [
        action for action in planned if action.op not in {"link", "promote", "confirm"}
    ]
    confirm_actions: list[consolidate_lib.Action] = []
    seen_confirm: set[str] = set()
    for action in planned:
        if action.op != "confirm" or not action.old_id or action.old_id in seen_confirm:
            continue
        seen_confirm.add(action.old_id)
        confirm_actions.append(action)
    for action in planned:
        if action.op == "link":
            links.append(action)
        elif action.op == "promote":
            promotions.append(action.text)
    # Embed outside the write lock so background distill cannot stall memory_add.
    vectors: dict[int, list[float]] = {}
    try:
        embedded = _embed_texts([action.text for action in store_actions], "add")
    except Exception:
        rt.logger.exception("distill embed failed")
        return counts
    for action, vector in zip(store_actions, embedded, strict=True):
        vectors[id(action)] = vector
    core_point = write._find_core(user_id)
    current = rt._payload_text(core_point.payload or {}) if core_point is not None else ""
    merged = consolidate_lib.merge_core(
        current,
        promotions,
        max_chars=policy.core_slot_limit("who", rt.CORE_MAX_CHARS),
        keep_secrets=_keep_secrets(),
    )
    core_vector: list[float] | None = None
    if merged:
        try:
            core_vector = _embed_text(merged, "add")
        except Exception:
            rt.logger.exception("distill core embed failed")
            return counts
    anchors: dict[str, datetime | None] = {}
    for memory_id, _episode_text in episodes:
        point = loaded.get(str(memory_id))
        created = None if point is None else (point.payload or {}).get("created_at")
        anchors[memory_id] = policy.parse_ts(created)
    acquired = rt._acquire_write_lock("_distill_group")
    if not acquired:
        return counts
    core_retry: tuple[str, str] | None = None
    try:
        episode_ids = [memory_id for memory_id, _text in episodes]
        for action in store_actions:
            replaced = action.old_id if action.op == "supersede" else ""
            episode_id = consolidate_lib.attribute_episode(action.text, episodes)
            stored = _store_fact(
                user_id,
                scope,
                project,
                action,
                episode_id,
                supersedes=replaced or None,
                vector=vectors.get(id(action)),
                sources=episode_texts,
                episode_ids=episode_ids,
                expiration_date=_fact_expiration(action, episodes, anchors),
                review_tool="distill",
            )
            if not stored:
                continue
            fact_id = stored
            if episode_id:
                bucket = fact_ids_by_episode.setdefault(str(episode_id), [])
                if stored not in bucket:
                    bucket.append(stored)
            counts["facts"] += 1
            graph_facts.append((stored, action.text, action.category))
            if action.op == "supersede" and action.old_id:
                invalid_at = datetime.now(UTC).isoformat()
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={"superseded_by": stored, "invalid_at": invalid_at},
                    points=[action.old_id],
                    wait=True,
                )
                rt.HYBRID_CACHE.remove(action.old_id)
                edges.append((stored, action.old_id, invalid_at))
        for action in confirm_actions:
            _store_fact(
                user_id,
                scope,
                project,
                action,
                consolidate_lib.attribute_episode(action.text, episodes),
                sources=episode_texts,
                episode_ids=episode_ids,
                expiration_date=_fact_expiration(action, episodes, anchors),
            )
        apply_text, apply_vector, core_retry = _resolve_core_write(
            user_id, promotions, current=current, merged=merged, vector=core_vector
        )
        if apply_text:
            action, core_id, retired_id, invalid_at = write._apply_core(
                user_id, scope, project, apply_text, vector=apply_vector
            )
            if core_id and action != "same":
                core_update = (action, core_id, apply_text, retired_id, invalid_at)
                counts["promoted"] = 1
        _mark_distilled([memory_id for memory_id, _text in episodes])
    finally:
        rt.WRITE_LOCK.release()
    if core_retry is not None:
        retried = _apply_retried_core(user_id, scope, project, core_retry[0], core_retry[1])
        if retried is not None:
            core_update = retried
            counts["promoted"] = 1
    for memory_id, text, category in graph_facts:
        rt.GRAPH.upsert(
            memory_id=memory_id,
            user_id=user_id,
            scope=scope,
            text=text,
            category=category,
            project=project,
        )
    for new_id, old_id, invalid_at in edges:
        rt.GRAPH.supersede(new_id=new_id, old_id=old_id, invalid_at=invalid_at)
    if core_update is not None:
        action, core_id, core_text, retired_id, invalid_at = core_update
        write._sync_core_graph(
            user_id,
            scope,
            project,
            core_text,
            action,
            core_id,
            retired_id,
            invalid_at,
        )
    from app import graph_store

    if graph_store.current_name() == "graphiti":
        queued = 0
        for memory_id, text in episodes:
            found = fact_ids_by_episode.get(str(memory_id))
            anchor_ids = sorted(found) if found else [str(memory_id)]
            when = anchors.get(memory_id) or datetime.now(UTC)
            for anchor_id in anchor_ids:
                if _enqueue_graphiti(user_id, str(memory_id), str(anchor_id), text, when):
                    queued += 1
        if queued:
            rt.logger.info("graphiti queued=%s scope=%s", queued, user_id)
    else:
        anchor = fact_id or episodes[0][0]
        for action in links:
            rt.GRAPH.relate(
                user_id=user_id,
                source=action.source,
                relation=action.relation,
                target=action.target,
                fact_id=anchor,
            )
            counts["links"] += 1
    touched = {
        str(category).strip().lower()
        for _stored, _text, category in graph_facts
        if str(category).strip()
    }
    if touched:
        try:
            _schedule_topic_cards(user_id, touched)
        except Exception:
            rt.logger.exception("topic card schedule failed")
    return counts


def _topic_rows(user_id: str, category: str) -> list[tuple[str, str, str, str]]:
    """Eligible facts for one category, newest first, capped at the evidence limit.

    Each row is (id, text, created_at, project). Project is blank when unset.
    """
    wanted = (category or "").strip().lower()
    if not wanted or rt.QDRANT_CLIENT is None:
        return []
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(
                key="kind", match=rt.models.MatchValue(value=consolidate_lib.KIND_FACT)
            ),
        ]
    )
    rows: list[tuple[str, str, str, str]] = []
    for point in _iter_collection_points(scroll_filter=scroll_filter):
        payload = point.payload or {}
        if str(payload.get("category") or "").strip().lower() != wanted:
            continue
        if not policy.topic_fact_candidate(payload):
            continue
        text = rt._payload_text(payload)
        if not text:
            continue
        project = payload.get("project")
        project_name = project.strip() if isinstance(project, str) else ""
        rows.append((str(point.id), text, str(payload.get("created_at") or ""), project_name))
    rows.sort(key=lambda row: (row[2], row[0]), reverse=True)
    return rows[: consolidate_lib.TOPIC_EVIDENCE_CAP]


def _find_topic_card(user_id: str, category: str) -> Any | None:
    """Newest unhidden topic card for this scope and category."""
    wanted = (category or "").strip().lower()
    if not wanted or rt.QDRANT_CLIENT is None:
        return None
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(
                key="source", match=rt.models.MatchValue(value=consolidate_lib.TOPIC_SOURCE)
            ),
        ]
    )
    found = None
    found_stamp = ""
    for point in _iter_collection_points(scroll_filter=scroll_filter):
        payload = point.payload or {}
        if not policy.is_topic_card(payload) or rt._is_hidden(payload):
            continue
        if str(payload.get("category") or "").strip().lower() != wanted:
            continue
        stamp = str(payload.get("updated_at") or payload.get("created_at") or "")
        if found is None or stamp >= found_stamp:
            found = point
            found_stamp = stamp
    return found


def _queued_topic_category(memory_id: str) -> str | None:
    """Category of a topic queue message. A stored memory id is left for distill."""
    category = consolidate_lib.topic_task_category(memory_id)
    if category is None:
        return None
    if rt._load_point(memory_id) is not None:
        return None
    return category


def _schedule_topic_cards(user_id: str, categories: set[str]) -> None:
    """Enqueue one topic job per category that reached the threshold.

    The message is the scope, the category, and the task name. Fact text stays
    in Qdrant. When the distill thread is not the consumer, or the queue rejects
    the job, the card is written in this call.
    """
    for category in sorted(categories):
        task_id = consolidate_lib.topic_task_id(category)
        if not task_id:
            continue
        rows = _topic_rows(user_id, category)
        if len(rows) < consolidate_lib.TOPIC_MIN_FACTS:
            continue
        evidence = [row[0] for row in rows]
        existing = _find_topic_card(user_id, category)
        stored = None if existing is None else (existing.payload or {}).get("evidence_ids")
        if consolidate_lib.same_evidence(stored, evidence):
            continue
        queued = False
        if rt._DISTILL_ASYNC:
            try:
                queued = bool(rt._DISTILL_QUEUE.put(user_id, task_id))
            except Exception:
                rt.logger.warning("topic card enqueue failed", exc_info=True)
                queued = False
            if not queued:
                rt.logger.warning("topic card queue rejected a job; running it inline")
        if queued:
            rt.logger.info(
                "topic card queued scope=%s category=%s evidence=%s",
                user_id,
                category,
                len(evidence),
            )
            continue
        _write_topic_card(user_id, category)


def _write_topic_card(user_id: str, category: str) -> str:
    """Store or refresh one topic card. Same evidence ids do not call the model.

    Original facts are not deleted, superseded, or given invalid_at. A NONE
    reply or a failed secret screen leaves storage unchanged.
    """
    wanted = (category or "").strip().lower()
    rows = _topic_rows(user_id, wanted)
    if len(rows) < consolidate_lib.TOPIC_MIN_FACTS:
        return ""
    evidence = [row[0] for row in rows]
    existing = _find_topic_card(user_id, wanted)
    stored = None if existing is None else (existing.payload or {}).get("evidence_ids")
    if consolidate_lib.same_evidence(stored, evidence):
        return "" if existing is None else str(existing.id)
    project = next((row[3] for row in rows if row[3]), "")
    label = project or ("global" if user_id == "global" else user_id)
    try:
        raw = rt._llm_summary(
            consolidate_lib.build_topic_prompt(label, wanted, [row[1] for row in rows]),
            consolidate_lib.TOPIC_PROMPT,
            task="topic_card",
        )
    except Exception:
        rt.logger.exception("topic card model failed")
        return ""
    conclusion = consolidate_lib.topic_conclusion(raw)
    if conclusion is None:
        return ""
    screened = _screen_text(conclusion, "topic_card")
    if screened is None or policy.looks_like_command(screened):
        return ""
    try:
        vector = _embed_text(screened, "add")
    except Exception:
        rt.logger.exception("topic card embed failed")
        return ""
    scope = "global" if user_id == "global" else "project"
    metadata: dict[str, Any] = {
        "scope": scope,
        "category": wanted,
        "source": consolidate_lib.TOPIC_SOURCE,
        "kind": consolidate_lib.KIND_FACT,
        "evidence_ids": evidence,
        "norm_hash": rt._text_digest(screened),
        "canonical_key": policy.canonical_key(user_id, screened),
        "storage_tier": policy.STORAGE_HOT,
    }
    if project:
        metadata["project"] = project
    acquired = rt._acquire_write_lock("_write_topic_card")
    if not acquired:
        rt.logger.warning("topic card skipped; write lock busy")
        return ""
    try:
        current = _find_topic_card(user_id, wanted)
        if current is not None:
            memory_id = str(current.id)
            rt.memory.update(
                memory_id=memory_id,
                text=screened,
                metadata=metadata,
                vector=vector,
            )
        else:
            result = rt.memory.add(
                [{"role": "user", "content": screened}],
                user_id=user_id,
                metadata=metadata,
                vector=vector,
            )
            rows_added = write._add_results(result)
            memory_id = next((str(row["id"]) for row in rows_added if row.get("id")), "")
        if not memory_id:
            return ""
        rt.HYBRID_CACHE.upsert(user_id, memory_id, screened)
        rt._invalidate_brief_cache()
        rt.logger.info(
            "topic card stored scope=%s category=%s evidence=%s",
            user_id,
            wanted,
            len(evidence),
        )
        return memory_id
    finally:
        rt.WRITE_LOCK.release()


def _run_distill_batch(batch: Sequence[tuple[str, str]]) -> None:
    """Distill episode ids, then run topic jobs that shared the same batch."""
    episodes: list[tuple[str, str]] = []
    topics: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for user_id, memory_id in batch:
        category = _queued_topic_category(memory_id)
        if category is not None:
            key = (user_id, category)
            if key not in seen:
                seen.add(key)
                topics.append(key)
            continue
        episodes.append((user_id, memory_id))
    totals = {"facts": 0, "links": 0, "promoted": 0}
    if episodes:
        totals = _distill_ids(episodes)
    rt.logger.info(
        "distill facts=%s links=%s promoted=%s",
        totals["facts"],
        totals["links"],
        totals["promoted"],
    )
    for user_id, category in topics:
        try:
            _write_topic_card(user_id, category)
        except Exception:
            rt.logger.exception("topic card failed for scope %s", user_id)


ABSORB_MAX_FACTS = 6
ABSORB_MAX_TRANSCRIPT = 20000
ABSORB_ATTEMPTS = 3
ABSORB_LEASE_S = 120.0
ABSORB_RETRY_S = 60.0


def _enqueue_absorb(
    text: str,
    project: str | None,
    source: str,
    max_facts: int,
    provenance_writer: str,
) -> None:
    from app import audit_log

    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        connection.execute(
            """
            INSERT INTO absorb_job (
                created_at, transcript, project, source, max_facts, provenance_writer
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(UTC).isoformat(timespec="seconds"),
                text,
                project or "",
                (source or "hook:stop").strip()[:64],
                max(1, min(int(max_facts or ABSORB_MAX_FACTS), 12)),
                (provenance_writer or "hook").strip()[:64] or "hook",
            ),
        )
    finally:
        connection.close()


def _finish_absorb_job(job_id: int, attempts: int, *, ok: bool) -> None:
    from app import audit_log

    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        if ok or attempts >= ABSORB_ATTEMPTS:
            if not ok:
                rt.logger.error("absorb job %s dropped after %s attempts", job_id, attempts)
            connection.execute("DELETE FROM absorb_job WHERE id = ?", (job_id,))
        else:
            connection.execute(
                "UPDATE absorb_job SET not_before = ? WHERE id = ?",
                (time.time() + ABSORB_RETRY_S, job_id),
            )
    finally:
        connection.close()


def drain_absorb_job() -> dict[str, Any] | None:
    """Run one due absorb job. None when nothing is waiting."""
    from app import audit_log

    now = time.time()
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        row = connection.execute(
            """
            UPDATE absorb_job
            SET attempts = attempts + 1, not_before = ?
            WHERE id = (
                SELECT id FROM absorb_job
                WHERE not_before <= ?
                ORDER BY id
                LIMIT 1
            )
            RETURNING id, transcript, project, source, max_facts, provenance_writer, attempts
            """,
            (now + ABSORB_LEASE_S, now),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    job_id = int(row["id"])
    attempts = int(row["attempts"])
    try:
        result = _absorb_transcript(
            str(row["transcript"]),
            str(row["project"] or "") or None,
            str(row["source"]),
            int(row["max_facts"]),
            str(row["provenance_writer"]),
            dry_run=False,
            started=time.perf_counter(),
        )
    except Exception:
        rt.logger.exception("absorb job %s failed", job_id)
        _finish_absorb_job(job_id, attempts, ok=False)
        return {"ok": False, "error": "absorb job failed", "id": job_id}
    _finish_absorb_job(job_id, attempts, ok=bool(result.get("ok", True)))
    return result


def memory_absorb(
    transcript: str,
    project: str | None = None,
    source: str = "hook:stop",
    max_facts: int = ABSORB_MAX_FACTS,
    dry_run: bool = False,
    provenance_writer: str = "hook",
) -> dict[str, Any]:
    """把一段刚结束的会话交给后台抽事实。原始 transcript 不落库。

    正文够长时写入 SQLite 后立刻返回 `queued=true`。模型和入库仍由
    `_absorb_transcript` 完成，后台循环调用它。`dry_run` 仍在这次调用里出预览。
    短文本不入队。

    provenance_writer 默认 `hook`（内置低信誉）。历史导入传 `import`：这一次
    写入会把该名字并进低信誉名单，事实进 staging，不改进程启动时的名单。
    """
    started = time.perf_counter()
    text = (transcript or "").strip()
    result: dict[str, Any] = {"ok": True, "facts": 0, "skipped": 0, "ids": []}
    if len(text) < 120:
        result["reason"] = "transcript too short"
        return rt._finish(result, started, "memory_absorb")
    if len(text) > ABSORB_MAX_TRANSCRIPT:
        text = text[-ABSORB_MAX_TRANSCRIPT:]
    if dry_run:
        return _absorb_transcript(
            text,
            project,
            source,
            max_facts,
            provenance_writer,
            dry_run=True,
            started=started,
        )
    try:
        _enqueue_absorb(text, project, source, max_facts, provenance_writer)
    except Exception:
        rt.logger.exception("absorb enqueue failed")
        result.update(ok=False, error="absorb queue failed")
        return rt._finish(result, started, "memory_absorb")
    result["queued"] = True
    return rt._finish(result, started, "memory_absorb")


def _absorb_transcript(
    text: str,
    project: str | None,
    source: str,
    max_facts: int,
    provenance_writer: str,
    *,
    dry_run: bool,
    started: float,
) -> dict[str, Any]:
    """抽可复用事实并入库。调用方已经去掉过短文本并截断到上限。"""
    result: dict[str, Any] = {"ok": True, "facts": 0, "skipped": 0, "ids": []}
    label = project or "global"
    try:
        raw = rt._llm_summary(
            consolidate_lib.build_absorb_prompt(label, text),
            consolidate_lib.ABSORB_PROMPT,
            task="absorb",
        )
    except Exception as exc:  # noqa: BLE001 —— 模型侧失败不能让会话收尾报错
        rt.logger.exception("absorb llm failed")
        result.update(ok=False, error=f"llm failed: {exc}")
        return rt._finish(result, started, "memory_absorb")
    # parse_lines 把 FACT 行映射成 op="add"，PROMOTE 是「该进核心」的强事实，同样入库。
    actions = [a for a in consolidate_lib.parse_lines(raw) if a.op in {"add", "promote"}]
    if not actions:
        result["reason"] = "nothing durable"
        return rt._finish(result, started, "memory_absorb")
    actions = actions[: max(1, min(int(max_facts or ABSORB_MAX_FACTS), 12))]
    if dry_run:
        result["preview"] = [{"category": a.category, "text": a.text} for a in actions]
        return rt._finish(result, started, "memory_absorb")
    writer = (provenance_writer or "hook").strip()[:64] or "hook"
    for action in actions:
        screened = _screen_action(action, "absorb")
        if screened is None or policy.looks_like_command(screened.text):
            result["skipped"] += 1
            continue
        try:
            with rt.trust_low_extra(policy.import_trust_extra(writer)):
                written = write.memory_add(
                    text=screened.text,
                    project=project,
                    category=screened.category,
                    source=(source or "hook:stop").strip()[:64],
                    kind=consolidate_lib.KIND_FACT,
                    split=False,
                    dedupe=True,
                    provenance_writer=writer,
                    provenance_method="absorb",
                )
        except Exception:  # noqa: BLE001 —— 一条写失败不影响其余
            rt.logger.exception("absorb write failed")
            result["skipped"] += 1
            continue
        if isinstance(written, dict) and written.get("ok", True):
            result["facts"] += 1
            for memory_id in written.get("ids") or []:
                if isinstance(memory_id, str):
                    result["ids"].append(memory_id)
            scope_user, scope_label, _scope, _ref, _scope_error = rt._write_scope(project)
            for row in written.get("added") or []:
                if not isinstance(row, dict) or not row.get("id"):
                    continue
                _queue_review(
                    "absorb",
                    str(row["id"]),
                    user_id=scope_user,
                    project=scope_label,
                    payload={
                        "data": screened.text,
                        "category": screened.category,
                        "source": (source or "hook:stop").strip()[:64],
                        "kind": consolidate_lib.KIND_FACT,
                        # Kept so the review scope can read the writer: the
                        # payload here is the pre-write dict, and a later pass
                        # may clear `staging` on the point without rewriting it.
                        "provenance_writer": writer,
                    },
                )
            _enqueue_absorbed_graphiti(project, screened.text, written)
        else:
            result["skipped"] += 1
    return rt._finish(result, started, "memory_absorb")


def _distill_ids(pairs: Sequence[tuple[str, str]]) -> dict[str, int]:
    grouped: dict[str, list[str]] = {}
    for user_id, memory_id in pairs:
        grouped.setdefault(user_id, [])
        if memory_id not in grouped[user_id]:
            grouped[user_id].append(memory_id)
    totals = {"facts": 0, "links": 0, "promoted": 0}
    for user_id, memory_ids in grouped.items():
        try:
            counts = _distill_group(user_id, memory_ids[: rt.DISTILL_BATCH])
        except Exception:
            rt.logger.exception("distill failed for scope %s", user_id)
            continue
        for key, value in counts.items():
            totals[key] += value
    return totals


def _is_distill_episode(payload: dict[str, Any]) -> bool:
    """True when a point may be fed to the distill LLM as raw episode text."""
    if payload.get("distilled_on"):
        return False
    kind = str(payload.get("kind") or "").strip()
    if kind in _BACKFILL_SKIP_KINDS:
        return False
    if str(payload.get("category") or "").strip().lower() in _BACKFILL_SKIP_CATEGORIES:
        return False
    source = str(payload.get("source") or "").strip()
    if source in _BACKFILL_SKIP_SOURCES:
        return False
    if (
        policy.is_core(payload)
        or policy.is_protected(payload)
        or policy.is_private(payload)
        or rt._is_hidden(payload)
    ):
        return False
    text = rt._payload_text(payload)
    if not text or policy.looks_like_command(text):
        return False
    return True


def _is_relink_episode(payload: dict[str, Any]) -> bool:
    """Original episode text, including rows already stamped distilled_on."""
    if not payload.get("distilled_on"):
        return _is_distill_episode(payload)
    stripped = {key: value for key, value in payload.items() if key != "distilled_on"}
    return _is_distill_episode(stripped)


def _relink_batch(
    user_id: str,
    batch: Sequence[tuple[str, str, str | None]],
    facts: Sequence[consolidate_lib.LinkedFact],
) -> tuple[int, int]:
    """Ask for LINK lines only and write RELATES. Returns (written, skipped)."""
    kept: list[tuple[str, str]] = []
    project: str | None = None
    skipped = 0
    for memory_id, text, project_name in batch:
        screened = _screen_text(text, "relink")
        if screened is None:
            skipped += 1
            continue
        if project is None and project_name:
            project = project_name
        kept.append((memory_id, screened))
    if not kept:
        return 0, skipped
    scope_label = project or ("global" if user_id == "global" else user_id)
    try:
        raw = rt._llm_summary(
            consolidate_lib.build_link_prompt(scope_label, [text for _memory_id, text in kept]),
            consolidate_lib.LINK_PROMPT,
            task="relink",
        )
    except Exception:
        rt.logger.exception("relink model failed")
        return 0, skipped + len(kept)
    planned = consolidate_lib.plan(
        [],
        _screen_actions(consolidate_lib.only_links(consolidate_lib.parse_lines(raw)), "relink"),
        sources=[text for _memory_id, text in kept],
        keep_secrets=_keep_secrets(),
    )
    written = 0
    for action in planned:
        if not entity_key(action.source) or not entity_key(action.target):
            skipped += 1
            continue
        if entity_key(action.source) == entity_key(action.target):
            skipped += 1
            continue
        fact_id = consolidate_lib.attribute_link(action.source, action.target, kept, facts)
        if not fact_id:
            skipped += 1
            continue
        rt.GRAPH.relate(
            user_id=user_id,
            source=action.source,
            relation=action.relation,
            target=action.target,
            fact_id=fact_id,
        )
        written += 1
    return written, skipped


def _episode_when(payload: Mapping[str, Any]) -> datetime:
    """Episode reference time from the payload, or now when the stamp is unusable."""
    raw = payload.get("created_at") or payload.get("updated_at")
    text = str(raw or "").strip()
    if text:
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            moment = None
        if moment is not None:
            return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return datetime.now(UTC)


GRAPHITI_MAX_ATTEMPTS = 5
# The gateway drops connections and the model answers with an unparsable body
# every so often. Five tries spaced 5s / 20s / 80s / 300s ride out a few minutes
# of that; a fixed 5s gap burned all three tries inside one blip and lost the
# episode for good.
GRAPHITI_RETRY_BASE_S = 5.0
GRAPHITI_RETRY_FACTOR = 4.0
GRAPHITI_RETRY_CAP_S = 300.0
# A retry carries a not-before stamp and waits in memory. The poll is how often
# that list is checked while the consumer is also waiting on the queue. Putting
# the retry back on the queue made every parked task cost one poll of the
# consumer, so a burst of failures stalled the episodes behind them.
GRAPHITI_RETRY_POLL_S = 2.0
GRAPHITI_QUEUE_MAX = 4096
# Kept bodies are 8 KB at most; 8 MB holds about a thousand of them. Past that
# the writer stops: the gateway being down for days must not fill the disk.
GRAPHITI_DEAD_LETTER_MAX_BYTES = 8 * 1024 * 1024
_DEAD_LETTER_FULL: set[Path] = set()
# A backfill that mostly failed still exits 0 and logs one info line. Past this
# share of failures the run is not usable, so it must report failure instead.
GRAPHITI_BACKFILL_MAX_FAIL_RATIO = 0.2


def _graphiti_stat(key: str, count: int = 1) -> None:
    with rt._GRAPHITI_LOCK:
        rt._GRAPHITI_STATS[key] = rt._GRAPHITI_STATS.get(key, 0) + count


def graphiti_retry_delay(attempt: int) -> float:
    """Seconds to wait before try number ``attempt + 1``. Grows, then holds at the cap."""
    if attempt < 1:
        return 0.0
    return min(GRAPHITI_RETRY_BASE_S * GRAPHITI_RETRY_FACTOR ** (attempt - 1), GRAPHITI_RETRY_CAP_S)


def _graphiti_dead_letter_path(writer: str = "") -> Path:
    """One file per writer: the consumer, or one backfill shard.

    Appending an 8 KB line from three shards at once interleaves and mangles the
    line, and a mangled line cannot be replayed. ``writer`` keeps them apart;
    empty means the consumer's file.
    """
    suffix = f"-{writer}" if writer else ""
    return rt._GRAPHITI_STATE_PATH.parent / f"graphiti-dead-letter{suffix}.jsonl"


def _graphiti_dead_letter(
    user_id: str,
    episode_id: str,
    anchor_id: str,
    text: str,
    when: datetime,
    tries: int,
    reason: str,
    writer: str = "",
) -> None:
    """Keep an episode whose retries ran out, so it is not lost with the drop.

    Without this the only way back is a full replay of the collection. The line
    carries the text, so ``--dead-letter`` can retry it without touching Qdrant.
    """
    entry = {
        "at": datetime.now(UTC).isoformat(),
        "scope_id": user_id,
        "episode_id": episode_id,
        "anchor_id": anchor_id,
        "text": text,
        "when": when.isoformat(),
        "tries": tries,
        "reason": reason,
    }
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    path = _graphiti_dead_letter_path(writer)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size if path.exists() else 0
        if size + len(line.encode("utf-8")) > GRAPHITI_DEAD_LETTER_MAX_BYTES:
            # A gateway that is down for days would otherwise fill the disk with
            # bodies nobody replays. Stop at the cap, say so once.
            if path not in _DEAD_LETTER_FULL:
                _DEAD_LETTER_FULL.add(path)
                rt.logger.error(
                    "graphiti dead-letter %s is full (%s bytes); dropping further bodies",
                    path,
                    size,
                )
        else:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
            _graphiti_stat("dead_letter")
            _graphiti_drop(episode_id, reason, saved=True)
            return
    except OSError:
        rt.logger.warning("graphiti dead-letter write failed for %s", episode_id, exc_info=True)
    # The body is not on disk. Count it apart from dead_letter, which means a
    # line --dead-letter can still read.
    _graphiti_stat("unpersisted")
    _graphiti_drop(episode_id, reason)


def _graphiti_drop(episode_id: str, reason: str, *, saved: bool = False) -> None:
    """Count one dropped extraction. The first drop logs at ERROR, later ones at warning.

    One dropped episode is noise. The first is the only signal that the graph has
    started falling behind, and a warning hides among the ingest stacks. A saved
    body is replayed with ``python -m app.relink --dead-letter``. An unsaved body
    is not in that file, and ``memory_relink`` only rebuilds original episodes.
    """
    with rt._GRAPHITI_LOCK:
        first = rt._GRAPHITI_STATS.get("dropped", 0) == 0
        rt._GRAPHITI_STATS["dropped"] = rt._GRAPHITI_STATS.get("dropped", 0) + 1
    if first:
        hint = (
            "replay python -m app.relink --dead-letter"
            if saved
            else "body was not saved; memory_relink only rebuilds original episodes"
        )
        rt.logger.error(
            "graphiti dropped %s: %s (first drop; the graph is behind, %s)",
            episode_id,
            reason,
            hint,
        )
    else:
        rt.logger.warning("graphiti dropped %s: %s", episode_id, reason)


_GRAPHITI_STATE_MAX_AGE_S = 30.0
_GRAPHITI_STATE_TICK_S = 2.0


def _graphiti_depth() -> int:
    """Queued tasks as the store reports them. A dead server reads as 0."""
    try:
        return int(rt._GRAPHITI_QUEUE.depth() or 0)
    except Exception:
        rt.logger.warning("graphiti queue depth unavailable", exc_info=True)
        return 0


def _graphiti_state_snapshot() -> dict[str, Any]:
    """Counters as this process sees them. No I/O beyond the queue depth."""
    from app import graph_store

    with rt._GRAPHITI_LOCK:
        stats = dict(rt._GRAPHITI_STATS)
    return {
        "enabled": graph_store.current_name() == "graphiti",
        "async": rt._GRAPHITI_ASYNC,
        "queue": rt._GRAPHITI_QUEUE.name,
        "depth": _graphiti_depth(),
        "owner_pid": os.getpid(),
        "updated_at": datetime.now(UTC).isoformat(),
        "dead_letter": int(stats.pop("dead_letter", 0)),
        "unpersisted": int(stats.pop("unpersisted", 0)),
        **stats,
    }


def _graphiti_publish_state() -> None:
    """Write the parent's counters where the HTTP worker can read them.

    Only the process that runs the consumer has the real numbers. It writes them
    atomically so a reader never sees a half-written file.
    """
    snapshot = _graphiti_state_snapshot()
    path = rt._GRAPHITI_STATE_PATH
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(snapshot), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        rt.logger.warning("graphiti state publish failed", exc_info=True)
        tmp.unlink(missing_ok=True)


def _graphiti_state_loop() -> None:
    """Keep the published snapshot fresh for as long as the consumer runs."""
    while not rt._GRAPHITI_STOP.is_set():
        _graphiti_publish_state()
        rt._GRAPHITI_STOP.wait(_GRAPHITI_STATE_TICK_S)


def _read_graphiti_state() -> dict[str, Any] | None:
    """The parent's last published snapshot, or None when it is stale or absent."""
    path = rt._GRAPHITI_STATE_PATH
    try:
        if time.time() - path.stat().st_mtime > _GRAPHITI_STATE_MAX_AGE_S:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def graphiti_queue_health() -> dict[str, Any]:
    """Queue depth and counters for the health payload.

    Only the consumer process owns the counters. The Granian worker can read the
    same shared queue, so its depth is real, but its counters are zeros: report
    the parent's published counts instead of its own.
    """
    local = _graphiti_state_snapshot()
    if rt._GRAPHITI_OWNER:
        local["source"] = "self"
        return local
    published = _read_graphiti_state()
    if published is None:
        local["source"] = "self"
        return local
    return {
        "enabled": local["enabled"],
        "async": bool(published.get("async")),
        "queue": published.get("queue") or local["queue"],
        "depth": local["depth"] if local["async"] else int(published.get("depth") or 0),
        "submitted": int(published.get("submitted") or 0),
        "added": int(published.get("added") or 0),
        "exists": int(published.get("exists") or 0),
        "failed": int(published.get("failed") or 0),
        "dropped": int(published.get("dropped") or 0),
        "dead_letter": int(published.get("dead_letter") or 0),
        "unpersisted": int(published.get("unpersisted") or 0),
        "owner_pid": published.get("owner_pid"),
        "updated_at": published.get("updated_at"),
        "source": "parent",
    }


def _pack_graphiti(
    user_id: str,
    episode_id: str,
    anchor_id: str,
    text: str,
    when: datetime,
    due_at: float | None = None,
    tries: int = 0,
) -> str:
    """One extraction task as JSON in the queue's second field.

    The queue contract is `user_id` plus one opaque string, so the body rides in
    that string instead of needing a new payload format per backend. ``due_at``
    is the retry's not-before stamp (epoch seconds); absent means run it now.
    ``tries`` is how many failures this task has already had, so a restart does
    not give it a fresh set of five.
    """
    body: dict[str, Any] = {"e": episode_id, "a": anchor_id, "t": text, "w": when.isoformat()}
    if due_at is not None:
        body["n"] = due_at
    if tries:
        body["k"] = tries
    return json.dumps(body, ensure_ascii=False)


def _unpack_graphiti(payload: str) -> tuple[str, str, str, datetime, float] | None:
    """Episode id, anchor id, text, time, and due stamp; None when unreadable."""
    try:
        data = json.loads(payload)
        when = datetime.fromisoformat(str(data["w"]))
        due_at = float(data.get("n") or 0.0)
    except (TypeError, ValueError, KeyError):
        return None
    episode_id = str(data.get("e") or "")
    anchor_id = str(data.get("a") or "")
    text = data.get("t")
    if not episode_id or not anchor_id or not isinstance(text, str):
        return None
    return episode_id, anchor_id, text, when if when.tzinfo else when.replace(tzinfo=UTC), due_at


def _graphiti_attempt(payload: str) -> int:
    """Failures already spent on this task. Missing or junk counts as zero."""
    try:
        data = json.loads(payload)
        return max(0, int(data.get("k") or 0))
    except (TypeError, ValueError):
        return 0


def _graphiti_inflight_path() -> Path:
    """Tasks taken off the queue and not yet finished.

    NATS acknowledges on fetch and Redis removes on pop, so a crash during the
    extract would drop the body. This file is written before the extract and
    removed when the task is stored, skipped, or dead-lettered.
    """
    return rt._GRAPHITI_STATE_PATH.parent / "graphiti-inflight.json"


def _read_graphiti_inflight() -> list[dict[str, str]]:
    path = _graphiti_inflight_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    kept: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        user_id = str(item.get("scope_id") or item.get("user_id") or "")
        payload = item.get("payload")
        if user_id and isinstance(payload, str):
            kept.append({"scope_id": user_id, "payload": payload})
    return kept


def _write_graphiti_inflight(items: list[dict[str, str]]) -> None:
    path = _graphiti_inflight_path()
    if not items:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        rt.logger.warning("graphiti inflight write failed", exc_info=True)
        tmp.unlink(missing_ok=True)


def _remember_graphiti_inflight(user_id: str, payload: str, previous: str | None = None) -> None:
    drop = {payload}
    if previous:
        drop.add(previous)
    items = [item for item in _read_graphiti_inflight() if item["payload"] not in drop]
    items.append({"scope_id": user_id, "payload": payload})
    _write_graphiti_inflight(items)


def _forget_graphiti_inflight(payload: str) -> None:
    items = [item for item in _read_graphiti_inflight() if item["payload"] != payload]
    _write_graphiti_inflight(items)


def _recover_graphiti_inflight() -> None:
    """Put unfinished tasks back on the queue, then drop the copies that landed."""
    items = _read_graphiti_inflight()
    if not items:
        return
    kept: list[dict[str, str]] = []
    for item in items:
        if not rt._GRAPHITI_QUEUE.put(item["scope_id"], item["payload"]):
            kept.append(item)
    _write_graphiti_inflight(kept)


def _keep_failed_graphiti(
    user_id: str,
    episode_id: str,
    anchor_id: str,
    text: str,
    when: datetime,
    reason: str,
    tries: int,
) -> None:
    """Keep a body that never reached the consumer, so --dead-letter can retry it.

    Absorb and evolve facts are not original episodes. ``memory_relink`` does
    not scan them, so a drop here would be permanent.
    """
    if not user_id.strip() or not anchor_id.strip() or not text.strip():
        _graphiti_drop(episode_id or anchor_id or "?", reason)
        return
    _graphiti_dead_letter(
        user_id,
        episode_id or anchor_id,
        anchor_id,
        text,
        when,
        tries,
        reason,
    )


def _enqueue_graphiti(
    user_id: str,
    episode_id: str,
    anchor_id: str,
    text: str,
    when: datetime,
) -> bool:
    """Hand one episode to the graph consumer instead of waiting on it.

    Without a consumer thread this calls ``ingest_status`` directly: CLI paths
    and tests never start one, and a queued item there would never be read.
    A failed sync call and a refused queue both keep the body in the dead letter.
    """
    from app import graphiti_memory

    if not rt._GRAPHITI_ASYNC:
        status = graphiti_memory.ingest_status(user_id, anchor_id, text, when)
        if status == "failed":
            _keep_failed_graphiti(
                user_id,
                episode_id,
                anchor_id,
                text,
                when,
                "sync ingest failed",
                1,
            )
            return False
        return status == "added"
    if not rt._GRAPHITI_QUEUE.put(
        user_id, _pack_graphiti(user_id, episode_id, anchor_id, text, when)
    ):
        _keep_failed_graphiti(
            user_id,
            episode_id,
            anchor_id,
            text,
            when,
            "queue refused the task",
            0,
        )
        return False
    _graphiti_stat("submitted")
    return True


def _link_line(action: Any) -> str:
    source = str(getattr(action, "source", "") or "").strip()
    target = str(getattr(action, "target", "") or "").strip()
    relation = str(getattr(action, "relation", "") or "").strip()
    if not source or not target:
        return ""
    return f"{source} {relation} {target}".strip()


def _fact_id_for_link(facts: Sequence[Any], action: Any) -> str:
    """Fact whose text contains the link, not whichever fact happens to be first."""
    source = str(getattr(action, "source", "") or "").strip()
    target = str(getattr(action, "target", "") or "").strip()
    grounded: list[str] = []
    partial: list[str] = []
    for fact in facts:
        fact_id = str(getattr(fact, "id", "") or "").strip()
        text = str(getattr(fact, "text", "") or "")
        if not fact_id:
            continue
        source_in = consolidate_lib.grounded_in(source, (text,))
        target_in = consolidate_lib.grounded_in(target, (text,))
        if source_in and target_in:
            grounded.append(fact_id)
        elif source_in or target_in:
            partial.append(fact_id)
    if grounded:
        return sorted(grounded)[0]
    if partial:
        return sorted(partial)[0]
    for fact in facts:
        fact_id = str(getattr(fact, "id", "") or "").strip()
        if fact_id:
            return fact_id
    return ""


def _enqueue_evolved_graphiti(
    user_id: str,
    graph_facts: Sequence[tuple[str, str, str]],
    links: Sequence[Any],
    facts: Sequence[Any],
) -> None:
    """Send a revised fact, and any new link lines, to Graphiti.

    The projection is not written while Graphiti is selected. Link lines ride
    on the new fact so one extract sees both. A link with no new fact is named
    with the fact whose text contains both ends. The consumer treats a new body
    under that name as another episode, so the link is extracted even when the
    fact was already ingested.
    """
    when = datetime.now(UTC)
    if graph_facts:
        extra = "\n".join(line for action in links if (line := _link_line(action)))
        last = len(graph_facts) - 1
        for index, (memory_id, text, _category) in enumerate(graph_facts):
            body = f"{text}\n{extra}" if index == last and extra else text
            _enqueue_graphiti(user_id, str(memory_id), str(memory_id), body, when)
        return
    grouped: dict[str, list[str]] = {}
    for action in links:
        line = _link_line(action)
        fact_id = _fact_id_for_link(facts, action)
        if not line or not fact_id:
            continue
        rows = grouped.setdefault(fact_id, [])
        if line not in rows:
            rows.append(line)
    for fact_id in sorted(grouped):
        _enqueue_graphiti(user_id, fact_id, fact_id, "\n".join(grouped[fact_id]), when)


def _enqueue_absorbed_graphiti(project: str | None, text: str, written: Mapping[str, Any]) -> None:
    """Queue facts that absorb stored directly, since they never enter distill."""
    from app import graph_store

    if graph_store.current_name() != "graphiti":
        return
    user_id, _project, _scope, _ref, scope_error = rt._write_scope(project)
    if scope_error or not user_id:
        return
    when = datetime.now(UTC)
    for row in written.get("added") or []:
        if not isinstance(row, dict):
            continue
        memory_id = str(row.get("id") or "").strip()
        body = str(row.get("memory") or text or "").strip()
        if memory_id and body:
            _enqueue_graphiti(user_id, memory_id, memory_id, body, when)


def _consume_graphiti_task(
    user_id: str, payload: str, pending: list[tuple[float, str, str]]
) -> None:
    """Extract one journaled task. A failure waits in ``pending`` instead of the queue."""
    from app import graphiti_memory

    task = _unpack_graphiti(payload)
    if task is None:
        _forget_graphiti_inflight(payload)
        _graphiti_stat("dropped")
        rt.logger.warning("graphiti task dropped; the body was unreadable")
        return
    episode_id, anchor_id, text, when, _due_at = task
    status = graphiti_memory.ingest_status(user_id, anchor_id, text, when)
    if status != "failed":
        _forget_graphiti_inflight(payload)
        _graphiti_stat("exists" if status == "exists" else "added")
        return
    _graphiti_stat("failed")
    tries = _graphiti_attempt(payload) + 1
    if tries >= GRAPHITI_MAX_ATTEMPTS:
        _graphiti_dead_letter(
            user_id, episode_id, anchor_id, text, when, tries, f"{tries} failed tries"
        )
        _forget_graphiti_inflight(payload)
        return
    delay = graphiti_retry_delay(tries)
    rt.logger.info(
        "graphiti retry %s/%s for %s in %.0fs",
        tries,
        GRAPHITI_MAX_ATTEMPTS - 1,
        episode_id,
        delay,
    )
    retry_payload = _pack_graphiti(
        user_id,
        episode_id,
        anchor_id,
        text,
        when,
        due_at=time.time() + delay,
        tries=tries,
    )
    _remember_graphiti_inflight(user_id, retry_payload, previous=payload)
    pending.append((time.time() + delay, user_id, retry_payload))


def _graphiti_loop() -> None:
    """Extract one queued episode at a time; extraction is enhancement work.

    A task is journaled as soon as it leaves the queue. Retries that are not
    due yet sit in memory, so they do not stand in front of a task that can
    run. The journal is what a restart reads back.
    """
    embed_lane.use_background()
    _recover_graphiti_inflight()
    pending: list[tuple[float, str, str]] = []
    while not rt._GRAPHITI_STOP.is_set():
        if embed_lane.pause_for_foreground(rt._GRAPHITI_STOP):
            return
        now = time.time()
        due_index = next((index for index, item in enumerate(pending) if item[0] <= now), None)
        if due_index is not None:
            if embed_lane.pause_for_foreground(rt._GRAPHITI_STOP):
                return
            _due_at, user_id, payload = pending.pop(due_index)
            _consume_graphiti_task(user_id, payload, pending)
            continue
        timeout = 20.0
        if pending:
            soonest = min(item[0] for item in pending)
            timeout = min(GRAPHITI_RETRY_POLL_S, max(0.0, soonest - now))
        try:
            item = rt._GRAPHITI_QUEUE.get(timeout)
        except Exception:
            rt.logger.warning("graphiti queue read failed", exc_info=True)
            if rt._GRAPHITI_STOP.wait(5):
                return
            continue
        if item is None:
            continue
        user_id, payload = item
        _remember_graphiti_inflight(user_id, payload)
        task = _unpack_graphiti(payload)
        if task is None:
            _forget_graphiti_inflight(payload)
            _graphiti_stat("dropped")
            rt.logger.warning("graphiti task dropped; the body was unreadable")
            continue
        _episode_id, _anchor_id, _text, _when, due_at = task
        if due_at > time.time():
            pending.append((due_at, user_id, payload))
            continue
        if embed_lane.pause_for_foreground(rt._GRAPHITI_STOP):
            return
        _consume_graphiti_task(user_id, payload, pending)


def _ingest_with_retry(user_id: str, anchor_id: str, text: str, when: datetime) -> str:
    """``ingest_status`` with the same backoff as the consumer, inline.

    Backfill is sequential, so sleeping here holds one episode, not a queue.
    Without it a single gateway blip counted as a permanent failure and pushed
    the run over ``GRAPHITI_BACKFILL_MAX_FAIL_RATIO``.
    """
    from app import graphiti_memory

    status = "failed"
    for attempt in range(1, GRAPHITI_MAX_ATTEMPTS + 1):
        status = graphiti_memory.ingest_status(user_id, anchor_id, text, when)
        if status != "failed" or attempt == GRAPHITI_MAX_ATTEMPTS:
            return status
        delay = graphiti_retry_delay(attempt)
        rt.logger.info(
            "graphiti backfill retry %s/%s for %s in %.0fs",
            attempt,
            GRAPHITI_MAX_ATTEMPTS - 1,
            anchor_id,
            delay,
        )
        time.sleep(delay)
    return status


def _shard_users(episodes_by_user: dict[str, Any], shard: tuple[int, int] | None) -> dict[str, Any]:
    """Keep one slice of the user partitions so several processes can split the replay.

    Partitions are the unit of isolation: entity dedup compares candidates inside one
    group_id only, so two processes never touch the same user. Slicing by sorted key
    keeps the split stable between runs.
    """
    if shard is None:
        return episodes_by_user
    index, total = shard
    keep = sorted(episodes_by_user)[index::total]
    return {user_id: episodes_by_user[user_id] for user_id in keep}


def _replay_graphiti(shard: tuple[int, int] | None = None) -> dict[str, Any]:
    """Send original episodes to Graphiti. The episode name is the Qdrant id to retrieve."""
    counts = {"episodes": 0, "batches": 0, "links": 0, "skipped": 0, "failed": 0, "users": 0}
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "qdrant is required", **counts}
    episodes_by_user: dict[str, list[tuple[str, str, datetime]]] = {}
    fact_ids_by_episode: dict[str, dict[str, list[str]]] = {}
    for point in _iter_collection_points():
        payload = point.payload or {}
        user_id = scope_field.payload_scope(payload)
        text = rt._payload_text(payload)
        if payload.get("kind") == consolidate_lib.KIND_FACT and text and not rt._is_hidden(payload):
            episode_id = str(payload.get("episode_id") or "").strip()
            if episode_id:
                bucket = fact_ids_by_episode.setdefault(user_id, {}).setdefault(episode_id, [])
                point_id = str(point.id)
                if point_id not in bucket:
                    bucket.append(point_id)
        if not _is_relink_episode(payload):
            continue
        episodes_by_user.setdefault(user_id, []).append(
            (str(point.id), text, _episode_when(payload))
        )
    episodes_by_user = _shard_users(episodes_by_user, shard)
    writer = f"backfill-{shard[0]}of{shard[1]}" if shard else "backfill"
    for user_id, episodes in episodes_by_user.items():
        counts["users"] += 1
        counts["episodes"] += len(episodes)
        owned = fact_ids_by_episode.get(user_id, {})
        for memory_id, text, when in episodes:
            anchor_ids = sorted(owned.get(memory_id) or [memory_id])
            for anchor_id in anchor_ids:
                counts["batches"] += 1
                status = _ingest_with_retry(user_id, anchor_id, text, when)
                if status == "added":
                    counts["links"] += 1
                elif status == "exists":
                    counts["skipped"] += 1
                else:
                    counts["failed"] += 1
                    # A rerun costs an hour; a dead-letter replay costs seconds.
                    _graphiti_dead_letter(
                        user_id,
                        memory_id,
                        anchor_id,
                        text,
                        when,
                        GRAPHITI_MAX_ATTEMPTS,
                        "backfill retries exhausted",
                        writer=writer,
                    )
    total = counts["episodes"]
    ratio = counts["failed"] / total if total else 0.0
    rt.logger.info(
        "graphiti shard=%s episodes=%s links=%s skipped=%s failed=%s",
        f"{shard[0]}/{shard[1]}" if shard else "all",
        counts["episodes"],
        counts["links"],
        counts["skipped"],
        counts["failed"],
    )
    if ratio <= GRAPHITI_BACKFILL_MAX_FAIL_RATIO:
        return {"ok": True, **counts}
    return {
        "ok": False,
        "error": (
            f"{counts['failed']}/{total} episodes failed, over the "
            f"{GRAPHITI_BACKFILL_MAX_FAIL_RATIO:.0%} limit; check the gateway and 7688"
        ),
        **counts,
    }


def _dead_letter_entry(line: str) -> dict[str, Any] | None:
    """One usable line from the dead-letter file, or None when it is corrupt."""
    try:
        entry = json.loads(line)
        when = datetime.fromisoformat(str(entry["when"]))
    except (TypeError, ValueError, KeyError):
        return None
    if not isinstance(entry, dict):
        return None
    text = entry.get("text")
    user_id = str(entry.get("scope_id") or entry.get("user_id") or "")
    anchor_id = str(entry.get("anchor_id") or "")
    if not user_id or not anchor_id or not isinstance(text, str):
        return None
    entry["when"] = when if when.tzinfo else when.replace(tzinfo=UTC)
    return entry


def _write_dead_letter(path: Path, lines: list[str]) -> None:
    """Replace the file with what still failed. No file when nothing is left."""
    if not lines:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        rt.logger.warning("graphiti dead-letter rewrite failed", exc_info=True)
        tmp.unlink(missing_ok=True)


def _dead_letter_files() -> list[Path]:
    """Every writer's file: the consumer's plus one per backfill shard."""
    return sorted(_graphiti_dead_letter_path().parent.glob("graphiti-dead-letter*.jsonl"))


def replay_dead_letter() -> dict[str, Any]:
    """Retry the episodes whose retries ran out, keeping only those that fail again.

    Reads the bodies the writers kept, so this needs no Qdrant scan and no shard.
    """
    counts = {"files": 0, "entries": 0, "added": 0, "exists": 0, "failed": 0}
    directory = _graphiti_dead_letter_path().parent
    for path in _dead_letter_files():
        counts["files"] += 1
        try:
            lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            rt.logger.warning("graphiti dead-letter read failed for %s", path, exc_info=True)
            counts["files"] -= 1
            continue
        kept: list[str] = []
        for line in lines:
            entry = _dead_letter_entry(line)
            if entry is None:
                continue
            counts["entries"] += 1
            status = _ingest_with_retry(
                str(entry.get("scope_id") or entry.get("user_id") or ""),
                entry["anchor_id"],
                entry["text"],
                entry["when"],
            )
            if status == "failed":
                counts["failed"] += 1
                kept.append(line)
            else:
                counts["added" if status == "added" else "exists"] += 1
        _write_dead_letter(path, kept)
    rt.logger.info(
        "graphiti dead-letter files=%s entries=%s added=%s exists=%s failed=%s",
        counts["files"],
        counts["entries"],
        counts["added"],
        counts["exists"],
        counts["failed"],
    )
    result: dict[str, Any] = {"ok": counts["failed"] == 0, "dir": str(directory), **counts}
    if counts["failed"]:
        result["error"] = f"{counts['failed']}/{counts['entries']} still failed; file kept"
    return result


def replay_entity_links(shard: tuple[int, int] | None = None) -> dict[str, Any]:
    """Re-read original episodes and write entity edges for facts already stored.

    Does not add facts, supersede, promote, or change Qdrant payloads.
    When Graphiti has its own endpoint, each episode is ingested there and the
    episode name is the fact id, or the episode id when no fact exists.
    ``shard`` is ``(index, total)`` and replays only that slice of the user
    partitions, so a few processes can share the work without overlapping.
    """
    from app import graph_store

    if graph_store.current_name() == "graphiti":
        return _replay_graphiti(shard)
    counts = {"episodes": 0, "batches": 0, "links": 0, "skipped": 0, "users": 0}
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "qdrant is required", **counts}
    if not rt.GRAPH.enabled:
        return {"ok": False, "error": "neo4j is disabled", **counts}
    episodes_by_user: dict[str, list[tuple[str, str, str | None]]] = {}
    facts_by_user: dict[str, list[consolidate_lib.LinkedFact]] = {}
    for point in _iter_collection_points():
        payload = point.payload or {}
        user_id = scope_field.payload_scope(payload)
        text = rt._payload_text(payload)
        if payload.get("kind") == consolidate_lib.KIND_FACT and text and not rt._is_hidden(payload):
            facts_by_user.setdefault(user_id, []).append(
                consolidate_lib.LinkedFact(
                    str(point.id), text, str(payload.get("episode_id") or "").strip()
                )
            )
        if not _is_relink_episode(payload):
            continue
        project_name = payload.get("project")
        project = project_name.strip() if isinstance(project_name, str) else None
        episodes_by_user.setdefault(user_id, []).append((str(point.id), text, project))
    episodes_by_user = _shard_users(episodes_by_user, shard)
    for user_id, episodes in episodes_by_user.items():
        counts["users"] += 1
        counts["episodes"] += len(episodes)
        facts = facts_by_user.get(user_id, [])
        for start in range(0, len(episodes), rt.DISTILL_BATCH):
            written, skipped = _relink_batch(
                user_id, episodes[start : start + rt.DISTILL_BATCH], facts
            )
            counts["batches"] += 1
            counts["links"] += written
            counts["skipped"] += skipped
    rt.logger.info(
        "relink shard=%s episodes=%s batches=%s links=%s skipped=%s",
        f"{shard[0]}/{shard[1]}" if shard else "all",
        counts["episodes"],
        counts["batches"],
        counts["links"],
        counts["skipped"],
    )
    return {"ok": True, **counts}


def _empty_field(key: str) -> Any:
    from qdrant_client import models

    return models.IsEmptyCondition(is_empty=models.PayloadField(key=key))


def _scroll_page(
    *,
    scroll_filter: Any,
    limit: int,
    offset: Any = None,
    order_by: Any = None,
) -> tuple[list[Any], Any]:
    """One filtered page. Ordered reads omit `offset`; Qdrant rejects the pair."""
    kwargs: dict[str, Any] = {
        "collection_name": rt.COLLECTION,
        "scroll_filter": scroll_filter,
        "limit": limit,
        "with_payload": True,
        "with_vectors": False,
    }
    if order_by is not None:
        kwargs["order_by"] = order_by
    else:
        kwargs["offset"] = offset
    return rt.QDRANT_CLIENT.scroll(**kwargs)


def _backfill_filter() -> Any:
    """Points that might still be raw episodes. Python applies the final check."""
    from qdrant_client import models

    return models.Filter(
        must=[_empty_field("distilled_on")],
        must_not=[
            models.FieldCondition(
                key="kind",
                match=models.MatchAny(any=list(_BACKFILL_SKIP_KINDS)),
            ),
            models.FieldCondition(
                key="category",
                match=models.MatchAny(any=list(_BACKFILL_SKIP_CATEGORIES)),
            ),
            models.FieldCondition(
                key="source",
                match=models.MatchAny(any=list(_BACKFILL_SKIP_SOURCES)),
            ),
            models.FieldCondition(key="core", match=models.MatchValue(value=True)),
            models.FieldCondition(key="protected", match=models.MatchValue(value=True)),
            models.FieldCondition(key="sensitivity", match=models.MatchValue(value="private")),
        ],
    )


def _backfill_ids(limit: int) -> list[tuple[str, str]]:
    """Catch up to `limit` episodes the live queue missed.

    The filter drops facts and rows already stamped `distilled_on`, so a quiet
    library does not ship every payload. A full pass of rejects resumes from
    the next page; a hit stays on this page so the next tick sees what the
    stamp just removed.
    """
    found: list[tuple[str, str]] = []
    if rt.QDRANT_CLIENT is None or limit <= 0:
        return found
    offset = rt._BACKFILL_SCROLL_OFFSET
    pages = 0
    while len(found) < limit and pages < _BACKFILL_SCROLL_PAGES:
        page_offset = offset
        try:
            points, following = _scroll_page(
                scroll_filter=_backfill_filter(),
                limit=_MAINTENANCE_PAGE,
                offset=offset,
            )
        except Exception:
            rt.logger.debug("backfill scroll failed", exc_info=True)
            break
        pages += 1
        if not points:
            offset = None
            break
        for point in points:
            payload = point.payload or {}
            if not _is_distill_episode(payload):
                continue
            found.append((scope_field.payload_scope(payload), str(point.id)))
            if len(found) >= limit:
                break
        if len(found) >= limit:
            offset = page_offset
            break
        offset = following
        if offset is None:
            break
    rt._BACKFILL_SCROLL_OFFSET = offset
    return found


def _stamp_evolved(memory_ids: Sequence[str]) -> None:
    if rt.QDRANT_CLIENT is None or not memory_ids:
        return
    stamp = datetime.now(UTC).isoformat()
    try:
        rt.QDRANT_CLIENT.set_payload(
            collection_name=rt.COLLECTION,
            payload={"evolved_on": stamp},
            points=[str(memory_id) for memory_id in memory_ids],
            wait=True,
        )
    except Exception:
        rt.logger.debug("evolve stamp failed for %d ids", len(memory_ids), exc_info=True)


def _evolve_candidate(payload: Mapping[str, Any]) -> bool:
    if payload.get("kind") != consolidate_lib.KIND_FACT or rt._is_hidden(payload):
        return False
    if (
        policy.is_core(payload)
        or policy.is_protected(payload)
        or policy.is_private(payload)
        or policy.is_topic_card(payload)
        or payload.get("category") in _EVOLVE_SKIP_CATEGORIES
    ):
        return False
    return bool(rt._payload_text(payload))


def _take_evolve_page(
    points: Sequence[Any],
    limit: int,
    winner: str | None,
    chosen: list[tuple[str, str]],
) -> str | None:
    for point in points:
        payload = point.payload or {}
        if not _evolve_candidate(payload):
            continue
        user_id = scope_field.payload_scope(payload)
        if winner is None:
            winner = user_id
        if user_id != winner:
            continue
        chosen.append((user_id, str(point.id)))
        if len(chosen) >= limit:
            break
    return winner


def _evolve_filter(*, unstamped: bool, after: str | None = None) -> Any:
    from qdrant_client import models

    must: list[Any] = [
        models.FieldCondition(key="kind", match=models.MatchValue(value=consolidate_lib.KIND_FACT))
    ]
    must_not: list[Any] = [
        models.FieldCondition(
            key="category",
            match=models.MatchAny(any=list(_EVOLVE_SKIP_CATEGORIES)),
        ),
        models.FieldCondition(
            key="source",
            match=models.MatchValue(value=consolidate_lib.TOPIC_SOURCE),
        ),
        models.FieldCondition(key="core", match=models.MatchValue(value=True)),
        models.FieldCondition(key="protected", match=models.MatchValue(value=True)),
        models.FieldCondition(key="sensitivity", match=models.MatchValue(value="private")),
    ]
    if unstamped:
        must.append(_empty_field("evolved_on"))
    else:
        must_not.append(_empty_field("evolved_on"))
        if after is not None:
            must.append(
                models.FieldCondition(
                    key="evolved_on",
                    range=models.DatetimeRange(gt=after),
                )
            )
    return models.Filter(must=must, must_not=must_not)


def _collect_unstamped(limit: int) -> list[tuple[str, str]] | None:
    """Facts with no `evolved_on`. None means that set was fully scanned and empty."""
    chosen: list[tuple[str, str]] = []
    winner: str | None = None
    offset = rt._EVOLVE_UNSTAMPED_OFFSET
    pages = 0
    exhausted = False
    while len(chosen) < limit and pages < _EVOLVE_SCROLL_PAGES:
        try:
            points, following = _scroll_page(
                scroll_filter=_evolve_filter(unstamped=True),
                limit=_MAINTENANCE_PAGE,
                offset=offset,
            )
        except Exception:
            rt.logger.debug("evolve unstamped scroll failed", exc_info=True)
            rt._EVOLVE_UNSTAMPED_OFFSET = offset
            return []
        pages += 1
        if not points:
            exhausted = True
            break
        winner = _take_evolve_page(points, limit, winner, chosen)
        if len(chosen) >= limit:
            break
        if following is None:
            exhausted = True
            break
        offset = following
    if chosen:
        rt._EVOLVE_UNSTAMPED_OFFSET = None
        return chosen
    if exhausted:
        rt._EVOLVE_UNSTAMPED_OFFSET = None
        return None
    rt._EVOLVE_UNSTAMPED_OFFSET = offset
    return []


def _collect_stamped(limit: int) -> list[tuple[str, str]]:
    """Oldest stamped facts. A missing datetime index falls back to one full fact scan."""
    global _evolve_order_broken
    if _evolve_order_broken:
        return _evolution_batch_scan(limit)
    from qdrant_client import models

    chosen: list[tuple[str, str]] = []
    winner: str | None = None
    cursor = rt._EVOLVE_STAMPED_AFTER
    seen_stamp = cursor
    wrapped = False
    pages = 0
    try:
        while len(chosen) < limit and pages < _EVOLVE_SCROLL_PAGES:
            points, _following = _scroll_page(
                scroll_filter=_evolve_filter(unstamped=False, after=cursor),
                limit=_MAINTENANCE_PAGE,
                order_by=models.OrderBy(key="evolved_on", direction="asc"),
            )
            pages += 1
            if not points:
                if cursor is not None and not wrapped and not chosen:
                    cursor = None
                    seen_stamp = None
                    wrapped = True
                    pages -= 1
                    continue
                cursor = None
                break
            for point in points:
                payload = point.payload or {}
                stamp = str(payload.get("evolved_on") or "")
                if stamp:
                    seen_stamp = stamp
                if not _evolve_candidate(payload):
                    continue
                user_id = scope_field.payload_scope(payload)
                if winner is None:
                    winner = user_id
                if user_id != winner:
                    continue
                chosen.append((user_id, str(point.id)))
                if len(chosen) >= limit:
                    break
            if len(chosen) >= limit or len(points) < _MAINTENANCE_PAGE:
                break
            cursor = seen_stamp
    except Exception:
        rt.logger.warning("evolve ordered scroll failed", exc_info=True)
        _evolve_order_broken = True
        rt._EVOLVE_STAMPED_AFTER = None
        return _evolution_batch_scan(limit)
    # A hit starts the next tick at the new oldest, so a failed stamp is retried.
    # An empty pass keeps the last stamp and does not reread that prefix.
    if chosen or not seen_stamp or seen_stamp == rt._EVOLVE_STAMPED_AFTER:
        rt._EVOLVE_STAMPED_AFTER = None
    else:
        rt._EVOLVE_STAMPED_AFTER = seen_stamp
    return chosen


def _evolution_batch_scan(limit: int) -> list[tuple[str, str]]:
    """Same pick as the ordered path, reading every fact. Used only when order_by fails."""
    from qdrant_client import models

    by_user: dict[str, list[tuple[str, str]]] = {}
    fact_filter = models.Filter(
        must=[
            models.FieldCondition(
                key="kind", match=models.MatchValue(value=consolidate_lib.KIND_FACT)
            )
        ]
    )
    for point in _iter_collection_points(scroll_filter=fact_filter):
        payload = point.payload or {}
        if not _evolve_candidate(payload):
            continue
        user_id = scope_field.payload_scope(payload)
        stamp = str(payload.get("evolved_on") or "")
        by_user.setdefault(user_id, []).append((stamp, str(point.id)))
    if not by_user:
        return []
    user_id = min(by_user, key=lambda key: min(item[0] for item in by_user[key]))
    picked = sorted(by_user[user_id], key=lambda item: item[0])[:limit]
    return [(user_id, memory_id) for _stamp, memory_id in picked]


def _evolution_batch(limit: int) -> list[tuple[str, str]]:
    """Oldest untouched active facts in the scope that is furthest behind.

    Facts that have never been reviewed sort first and are read through the
    `evolved_on` emptiness filter. Once that set is empty, the datetime index
    returns the oldest stamped facts without loading the rest of the collection.
    """
    if rt.QDRANT_CLIENT is None or limit <= 0:
        return []
    pending = _collect_unstamped(limit)
    if pending is not None:
        return pending
    return _collect_stamped(limit)


def _evolve_group(user_id: str, fact_ids: Sequence[str]) -> dict[str, int]:
    """Revise one scope's active facts. A failed model call leaves them unstamped."""
    counts = {"facts": 0, "links": 0, "promoted": 0}
    if rt.QDRANT_CLIENT is None or not fact_ids:
        return counts
    loaded = rt._load_points(list(fact_ids))
    facts: list[consolidate_lib.ExistingFact] = []
    project = None
    for memory_id in fact_ids:
        point = loaded.get(str(memory_id))
        if point is None:
            continue
        payload = point.payload or {}
        text = rt._payload_text(payload)
        if not text or rt._is_hidden(payload):
            continue
        if project is None:
            project_name = payload.get("project")
            if isinstance(project_name, str) and project_name.strip():
                project = project_name.strip()
        facts.append(consolidate_lib.ExistingFact(memory_id, text))
    if not facts:
        return counts
    kept_facts: list[consolidate_lib.ExistingFact] = []
    rejected_ids: list[str] = []
    for fact in facts:
        screened = _screen_text(fact.text, "evolve")
        if screened is None:
            rejected_ids.append(fact.id)
            continue
        kept_facts.append(consolidate_lib.ExistingFact(fact.id, screened))
    if not kept_facts:
        _stamp_evolved(rejected_ids)
        return counts
    facts = kept_facts
    scope = "global" if user_id == "global" else "project"
    label = project or ("global" if user_id == "global" else user_id)
    fact_texts = [fact.text for fact in facts]
    raw = rt._llm_summary(
        consolidate_lib.build_evolve_prompt(label, fact_texts),
        consolidate_lib.EVOLVE_PROMPT,
        task="evolve",
    )
    planned = consolidate_lib.plan_evolution(
        facts,
        _screen_actions(consolidate_lib.parse_lines(raw), "evolve"),
        sources=fact_texts,
        keep_secrets=_keep_secrets(),
    )
    graph_facts: list[tuple[str, str, str]] = []
    links: list[consolidate_lib.Action] = []
    promotions: list[str] = []
    fact_id = ""
    core_update: tuple[str, str, str, str | None, str | None] | None = None
    edges: list[tuple[str, str, str]] = []
    stored_ids: list[str] = []
    store_actions = [action for action in planned if action.op == "supersede"]
    for action in planned:
        if action.op == "link":
            links.append(action)
        elif action.op == "promote":
            promotions.append(action.text)
    vectors: dict[int, list[float]] = {}
    try:
        embedded = _embed_texts([action.text for action in store_actions], "add")
    except Exception:
        rt.logger.exception("evolve embed failed")
        return counts
    for action, vector in zip(store_actions, embedded, strict=True):
        vectors[id(action)] = vector
    core_point = write._find_core(user_id)
    current = rt._payload_text(core_point.payload or {}) if core_point is not None else ""
    merged = consolidate_lib.merge_core(
        current,
        promotions,
        max_chars=policy.core_slot_limit("who", rt.CORE_MAX_CHARS),
        keep_secrets=_keep_secrets(),
    )
    core_vector: list[float] | None = None
    if merged:
        try:
            core_vector = _embed_text(merged, "add")
        except Exception:
            rt.logger.exception("evolve core embed failed")
            return counts
    acquired = rt._acquire_write_lock("_evolve_group")
    if not acquired:
        return counts
    core_retry: tuple[str, str] | None = None
    try:
        for action in store_actions:
            old_point = loaded.get(action.old_id) if action.old_id else None
            if old_point is not None and policy.is_protected(old_point.payload or {}):
                continue
            episode_id = action.old_id or facts[0].id
            if old_point is not None:
                raw_episode = (old_point.payload or {}).get("episode_id")
                if isinstance(raw_episode, str) and raw_episode.strip():
                    episode_id = raw_episode.strip()
            stored = _store_fact(
                user_id,
                scope,
                project,
                action,
                episode_id,
                supersedes=action.old_id or None,
                vector=vectors.get(id(action)),
                sources=fact_texts,
                review_tool="evolve",
            )
            if not stored:
                continue
            fact_id = stored
            stored_ids.append(stored)
            counts["facts"] += 1
            graph_facts.append((stored, action.text, action.category))
            if action.old_id:
                invalid_at = datetime.now(UTC).isoformat()
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={"superseded_by": stored, "invalid_at": invalid_at},
                    points=[action.old_id],
                    wait=True,
                )
                rt.HYBRID_CACHE.remove(action.old_id)
                edges.append((stored, action.old_id, invalid_at))
        apply_text, apply_vector, core_retry = _resolve_core_write(
            user_id, promotions, current=current, merged=merged, vector=core_vector
        )
        if apply_text:
            applied, core_id, retired_id, invalid_at = write._apply_core(
                user_id, scope, project, apply_text, vector=apply_vector
            )
            if core_id and applied != "same":
                core_update = (applied, core_id, apply_text, retired_id, invalid_at)
                counts["promoted"] = 1
        _stamp_evolved([fact.id for fact in facts] + stored_ids + rejected_ids)
    finally:
        rt.WRITE_LOCK.release()
    if core_retry is not None:
        retried = _apply_retried_core(user_id, scope, project, core_retry[0], core_retry[1])
        if retried is not None:
            core_update = retried
            counts["promoted"] = 1
    for memory_id, text, category in graph_facts:
        rt.GRAPH.upsert(
            memory_id=memory_id,
            user_id=user_id,
            scope=scope,
            text=text,
            category=category,
            project=project,
        )
    for new_id, old_id, invalid_at in edges:
        rt.GRAPH.supersede(new_id=new_id, old_id=old_id, invalid_at=invalid_at)
    if core_update is not None:
        action, core_id, core_text, retired_id, invalid_at = core_update
        write._sync_core_graph(
            user_id,
            scope,
            project,
            core_text,
            action,
            core_id,
            retired_id,
            invalid_at,
        )
    from app import graph_store

    if graph_store.current_name() == "graphiti":
        _enqueue_evolved_graphiti(user_id, graph_facts, links, facts)
    elif graph_store.projection_selected():
        anchor = fact_id or facts[0].id
        for action in links:
            rt.GRAPH.relate(
                user_id=user_id,
                source=action.source,
                relation=action.relation,
                target=action.target,
                fact_id=anchor,
            )
            counts["links"] += 1
    return counts


def _mark_cold_batch(limit: int = rt.COLD_BATCH) -> int:
    """Label a few decayed non-core points as cold. Returns how many were marked.

    Walks the collection with a persisted scroll cursor and a per-call page
    budget so an all-cold collection cannot force a full rescan every hour.
    """
    if not rt.COLD or rt.QDRANT_CLIENT is None or limit <= 0:
        return 0
    marked = 0
    pages = 0
    offset = rt._COLD_SCROLL_OFFSET
    while marked < limit and pages < rt.COLD_SCROLL_PAGES:
        try:
            points, offset = rt.QDRANT_CLIENT.scroll(
                collection_name=rt.COLLECTION,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            rt.logger.debug("cold scroll failed", exc_info=True)
            break
        pages += 1
        if not points:
            offset = None
            break
        for point in points:
            payload = point.payload or {}
            if policy.is_cold(payload):
                continue
            if not policy.should_cold(payload, after_days=rt.COLD_AFTER_DAYS):
                continue
            point_id = str(point.id)
            try:
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={"storage_tier": policy.STORAGE_COLD},
                    points=[point_id],
                    wait=True,
                )
                rt.HYBRID_CACHE.remove(point_id)
                marked += 1
            except Exception:
                rt.logger.debug("cold mark failed for %s", point_id, exc_info=True)
            if marked >= limit:
                break
        if marked >= limit or offset is None:
            break
    rt._COLD_SCROLL_OFFSET = offset
    return marked


def _purge_candidate(payload: Mapping[str, Any], *, now: datetime) -> bool:
    """True when a point is old enough to delete physically.

    Superseded rows are keyed off `invalid_at` (the real write path never sets
    `expiration_date`). Plain expired rows use `expiration_date` age.
    """
    if policy.is_protected(payload):
        return False
    if policy.is_superseded(payload):
        stamp = policy.parse_ts(
            payload.get("invalid_at") or payload.get("updated_at") or payload.get("created_at")
        )
        if stamp is None:
            return False
        return (now - stamp).total_seconds() / 86400.0 >= rt.PURGE_AFTER_DAYS
    if not policy.is_expired(payload, now=now):
        return False
    raw = payload.get("expiration_date")
    stamp = None
    if isinstance(raw, str) and len(raw.strip()) == 10:
        try:
            stamp = datetime.combine(
                date.fromisoformat(raw.strip()), datetime.min.time(), tzinfo=UTC
            )
        except ValueError:
            stamp = None
    if stamp is None:
        stamp = policy.parse_ts(raw) or policy.parse_ts(
            payload.get("updated_at") or payload.get("created_at")
        )
    if stamp is None:
        return False
    return (now - stamp).total_seconds() / 86400.0 >= rt.PURGE_AFTER_DAYS


def _iter_collection_points(*, scroll_filter: Any = None):
    """Scroll the collection page by page instead of materializing every payload."""
    if rt.QDRANT_CLIENT is None:
        return
    offset = None
    while True:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        if not points:
            return
        yield from points
        if offset is None:
            return


def _purge_filter() -> Any:
    """Points that might be old enough to delete. Age is still checked in Python."""
    from qdrant_client import models

    return models.Filter(
        should=[
            models.Filter(must_not=[_empty_field("superseded_by")]),
            models.Filter(must_not=[_empty_field("expiration_date")]),
        ]
    )


def _purge_batch(limit: int = rt.PURGE_BATCH) -> int:
    """Physically delete superseded / long-expired memories past the retention window."""
    return _purge_pass(limit).taken


def _purge_pass(limit: int = rt.PURGE_BATCH) -> Any:
    """One budgeted slice. `wrapped` means this cycle has seen every candidate."""
    from app import collection_scan

    if not rt.PURGE or rt.QDRANT_CLIENT is None or limit <= 0:
        return collection_scan.Pass(0, True, False, 0)
    now = datetime.now(UTC)

    def handle(point: Any) -> str:
        payload = point.payload or {}
        if not _purge_candidate(payload, now=now):
            return "skip"
        point_id = str(point.id)
        try:
            if hasattr(rt.memory, "delete"):
                rt.memory.delete(memory_id=point_id)
            else:
                from qdrant_client import models

                rt.QDRANT_CLIENT.delete(
                    collection_name=rt.COLLECTION,
                    points_selector=models.PointIdsList(points=[point_id]),
                    wait=True,
                )
            rt.HYBRID_CACHE.remove(point_id)
            rt.GRAPH.delete(point_id)
        except Exception:
            rt.logger.debug("purge failed for %s", point_id, exc_info=True)
            return "skip"
        return "take"

    result = collection_scan.budgeted_pass(
        "purge",
        scroll_filter=_purge_filter(),
        handle=handle,
        limit=limit,
    )
    if result.taken:
        rt._invalidate_brief_cache()
    return result


def _archive_expired() -> int:
    """Move pending rows past the TTL into the archive. Returns how many moved.

    The TTL is a page setting, so it is read at call time. Rows leave the queue
    and land in review_archive; the memories themselves are untouched.
    """
    hours = rt.REVIEW_TTL_HOURS
    if hours <= 0:
        return 0
    from app import review_archive

    moved = review_archive.expire(rt.BACKUP_HISTORY_DB, hours)
    schedule_state.record("review", f"归档 {moved} 条", stats={"moved": moved})
    if moved:
        rt.logger.info("review archived=%s ttl_hours=%s", moved, hours)
    return moved


def _expire_review_queue() -> bool:
    """True when the sweep moved rows. Failures stay quiet once per sweep."""
    try:
        return _archive_expired() > 0
    except Exception:
        rt.logger.warning("review archive expire failed", exc_info=True)
        schedule_state.record("review", "归档失败", ok=False)
        return False


def _triage_state_path() -> Path:
    """Last successful triage time, next to the queue database."""
    return rt.BACKUP_HISTORY_DB.parent / "triage-state.json"


def _triage_last_run() -> str:
    path = _triage_state_path()
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("last_run") or "")
    except Exception:
        return ""


def _triage_last_moment(now: datetime) -> datetime | None:
    """When the last pass finished. A bare date is the old daily 04:30 slot."""
    raw = _triage_last_run()
    if not raw:
        return None
    if "T" not in raw:
        try:
            day = datetime.fromisoformat(raw).date()
        except ValueError:
            return None
        return datetime(day.year, day.month, day.day, 4, 30, tzinfo=now.tzinfo)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=now.tzinfo)
    return parsed.astimezone(now.tzinfo)


def _triage_due(now: datetime) -> bool:
    """True when the configured interval has elapsed since the last pass.

    No history means the first pass is due. A page edit to the interval is
    picked up on the next check, which is about once a minute.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    last = _triage_last_moment(now)
    if last is None:
        return True
    wait = schedule_plan.wait_seconds("triage", rt.TRIAGE_INTERVAL)
    return now - last >= timedelta(seconds=wait)


def _run_triage_if_due() -> tuple[bool, float]:
    """Judge the queue once the interval has elapsed. Returns (ran, seconds until the next check).

    A failure retries in 30 minutes instead of every minute: the report and the
    log should show one problem, not a wall of them.
    """
    now = datetime.now().astimezone()
    if not _triage_due(now):
        return False, 60.0
    from app import scheduler

    try:
        outcome = scheduler.invoke("triage", manual=False)
    except Exception:
        rt.logger.warning("review triage failed", exc_info=True)
        return False, 1800.0
    return outcome.ran, 60.0


_workflow_review_next = 0.0
_REVIEW_MARKS = frozenset({"recheck", "promote_pending"})


def _review_age_days(payload: Mapping[str, Any], now: datetime) -> float | None:
    """Age of the review mark. Prefer its own stamp, then the point's write times."""
    for key in ("workflow_review_at", "updated_at", "created_at"):
        stamp = policy.parse_ts(payload.get(key))
        if stamp is not None:
            return (now - stamp).total_seconds() / 86400.0
    return None


def _clear_workflow_review(point_id: str) -> bool:
    """Drop the mark and its stamp. A busy lock is a skip, not a failure."""
    if rt.QDRANT_CLIENT is None or not rt.WRITE_LOCK.acquire(blocking=False):
        return False
    try:
        rt.QDRANT_CLIENT.delete_payload(
            collection_name=rt.COLLECTION,
            keys=["workflow_review", "workflow_review_at"],
            points=[point_id],
            wait=True,
        )
    except Exception:
        rt.logger.debug("workflow review clear failed for %s", point_id, exc_info=True)
        return False
    finally:
        rt.WRITE_LOCK.release()
    return True


def _sweep_promote_pending(point_id: str, payload: Mapping[str, Any]) -> str:
    """Try the empty task slot once. An occupied slot drops the mark."""
    from app import ai_memory_reflect as reflect

    text = rt._payload_text(payload).strip()
    if not text:
        return "cleared_pending" if _clear_workflow_review(point_id) else "deferred"
    user_id = scope_field.payload_scope(payload)
    state = reflect._task_slot_state(user_id, text)
    if state == "unknown":
        return "deferred"
    if state == "other":
        return "cleared_pending" if _clear_workflow_review(point_id) else "deferred"
    if state == "same":
        return "promoted" if _clear_workflow_review(point_id) else "deferred"
    project = payload.get("project")
    outcome = reflect._promote_workflow(
        reflect._WorkflowPromote(
            memory_id=point_id,
            user_id=user_id,
            scope=rt._scope_of(payload),
            project=project if isinstance(project, str) and project.strip() else None,
            text=text,
        )
    )
    if outcome in {"promoted", "same"}:
        return "promoted" if _clear_workflow_review(point_id) else "deferred"
    if outcome in {"pending", "skipped"}:
        return "cleared_pending" if _clear_workflow_review(point_id) else "deferred"
    return "deferred"


def _workflow_review_filter() -> Any:
    """Only points that carry a review mark. Unmarked rows stay on the server."""
    from qdrant_client import models

    return models.Filter(
        must=[
            models.FieldCondition(
                key="workflow_review",
                match=models.MatchAny(any=sorted(_REVIEW_MARKS)),
            )
        ]
    )


def _sweep_workflow_review() -> dict[str, int]:
    """Clear review marks older than the configured TTL. Bodies stay stored."""
    stats, _result = _workflow_pass()
    return stats


def _workflow_pass() -> tuple[dict[str, int], Any]:
    from app import collection_scan

    stats = {"scanned": 0, "cleared_recheck": 0, "promoted": 0, "cleared_pending": 0}
    if not rt.WORKFLOW_REVIEW_SWEEP or rt.QDRANT_CLIENT is None or rt.WORKFLOW_REVIEW_BATCH <= 0:
        return stats, collection_scan.Pass(0, True, False, 0)
    now = datetime.now(UTC)

    def handle(point: Any) -> str:
        payload = point.payload or {}
        review = payload.get("workflow_review")
        if not isinstance(review, str) or review.strip() not in _REVIEW_MARKS:
            return "skip"
        stats["scanned"] += 1
        age = _review_age_days(payload, now)
        if age is None or age < rt.WORKFLOW_REVIEW_TTL_DAYS:
            return "skip"
        if review.strip() == "recheck":
            outcome = "cleared_recheck" if _clear_workflow_review(str(point.id)) else "deferred"
        else:
            outcome = _sweep_promote_pending(str(point.id), payload)
        if outcome in stats:
            stats[outcome] += 1
        return "take"

    result = collection_scan.budgeted_pass(
        "workflow_review",
        scroll_filter=_workflow_review_filter(),
        handle=handle,
        limit=rt.WORKFLOW_REVIEW_BATCH,
    )
    if stats["promoted"]:
        rt._invalidate_brief_cache()
    return stats, result


def _workflow_review_text(stats: Mapping[str, int]) -> str:
    cleared = stats["cleared_recheck"] + stats["promoted"] + stats["cleared_pending"]
    return f"清理 {cleared} 条"


def _pull_workflow_review_deadline(now: float) -> None:
    """Move the next pass forward when the page saved a shorter interval.

    A longer interval leaves the deadline already armed for this pass.
    """
    global _workflow_review_next
    if _workflow_review_next <= 0:
        return
    sooner = now + float(rt.WORKFLOW_REVIEW_SWEEP_INTERVAL)
    if sooner < _workflow_review_next:
        _workflow_review_next = sooner


def _slice_deadline(now: float, *, wrapped: bool, failed: bool, interval: float) -> float:
    """A finished cycle waits out the job interval. A partial slice continues after the gap."""
    if failed:
        return now + 300
    if wrapped:
        return now + interval
    return now + float(rt.SCAN_GAP)


_tally_next = 0.0


def _run_due_maintenance(
    *,
    next_backfill: float,
    next_evolve: float,
    next_cold: float,
    next_purge: float,
) -> tuple[float, float, float, float, bool]:
    """Run due backfill / evolve / cold / purge / tally. Returns stamps and whether work ran."""
    from app import scheduler

    return scheduler.run_due(
        next_backfill=next_backfill,
        next_evolve=next_evolve,
        next_cold=next_cold,
        next_purge=next_purge,
    )


def run_schedule_now(key: str) -> dict[str, Any]:
    """Run one periodic job immediately, recording it like a clock tick would.

    Returns {"ok": bool, "text": str}. A manual run deliberately does not touch
    the daily bookkeeping (triage-state.json), so pressing the button in the
    morning does not cancel tonight's scheduled pass.
    """
    from app import scheduler

    return scheduler.run_now(key)


def _distill_loop() -> None:
    """Batch new episodes quickly; run backfill / evolve / cold / purge on their clocks.

    Maintenance is checked every loop turn, not only when the queue is empty, so a
    busy distill queue cannot starve cold / purge / evolve forever.
    """
    embed_lane.use_background()
    next_backfill = 0.0
    next_evolve = 0.0
    next_cold = 0.0
    next_purge = 0.0
    next_review_expire = 0.0
    next_triage = 0.0
    while not rt._DISTILL_STOP.is_set():
        if embed_lane.pause_for_foreground(rt._DISTILL_STOP):
            return
        try:
            drain_absorb_job()
        except Exception:
            rt.logger.exception("absorb drain failed")
        next_backfill, next_evolve, next_cold, next_purge, ran_idle = _run_due_maintenance(
            next_backfill=next_backfill,
            next_evolve=next_evolve,
            next_cold=next_cold,
            next_purge=next_purge,
        )
        if rt.REVIEW_TTL_HOURS > 0 and time.monotonic() >= next_review_expire:
            next_review_expire = time.monotonic() + float(rt.REVIEW_SWEEP_SECONDS)
            ran_idle = _expire_review_queue() or ran_idle
        if rt.TRIAGE and time.monotonic() >= next_triage:
            triage_ran, delay = _run_triage_if_due()
            next_triage = time.monotonic() + delay
            ran_idle = triage_ran or ran_idle
        if embed_lane.pause_for_foreground(rt._DISTILL_STOP):
            return
        batch: list[tuple[str, str]] = []
        # After idle work, poll briefly so the next due stamp is not delayed 20s.
        try:
            item = rt._DISTILL_QUEUE.get(timeout=1 if ran_idle else 20)
        except Exception:
            rt.logger.warning("distill queue read failed", exc_info=True)
            if rt._DISTILL_STOP.wait(5):
                return
            continue
        if item is None:
            continue
        batch.append(item)
        if rt._DISTILL_STOP.wait(1.5):
            return
        while len(batch) < rt.DISTILL_BATCH:
            try:
                nxt = rt._DISTILL_QUEUE.get_nowait()
            except Exception:
                rt.logger.warning("distill queue read failed", exc_info=True)
                break
            if nxt is None:
                break
            batch.append(nxt)
        _run_distill_batch(batch)


def _summary_slot(now: datetime) -> datetime:
    """Next local occurrence of `rt.SUMMARY_AT`, strictly after `now`.

    Read on every pass so a settings-page save moves the clock without a
    restart; the loop polls once a minute, so the change lands within a minute.
    """
    local = now.astimezone()
    hour, minute = rt.SUMMARY_AT
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot <= local:
        slot = slot + timedelta(days=1)
    return slot


def _daily_summary_loop() -> None:
    """Digest the last complete local day at the summary clock.

    Embeds from this thread stay behind a waiting foreground write.

    The switch is re-read each minute, so turning it off on the settings page
    stops the next run instead of needing a restart.
    """
    embed_lane.use_background()
    slot = _summary_slot(datetime.now().astimezone())
    while True:
        now = datetime.now().astimezone()
        if not rt.DAILY_SUMMARY:
            _summary_reset()
            slot = _summary_slot(now)
        elif now >= slot:
            day = _summary_walk_day or summary_lib.previous_local_day(now)
            try:
                finished, failed, result = _summary_slice(day)
            except Exception:
                rt.logger.exception("daily summary failed for %s", day.isoformat())
                schedule_state.record("summary", f"{day.isoformat()} 失败", ok=False)
                _summary_reset()
                # Retry this slot in half an hour instead of eating the day.
                slot = now + timedelta(minutes=30)
                continue
            if failed:
                schedule_state.record("summary", f"{day.isoformat()} 失败", ok=False)
                slot = now + timedelta(minutes=30)
                continue
            if not finished:
                schedule_state.record(
                    "summary",
                    f"{day.isoformat()} 续扫",
                    stats={"day": day.isoformat()},
                )
                if rt._SUMMARY_STOP.wait(max(0.0, float(rt.SCAN_GAP))):
                    return
                continue
            if result is None or result.get("ok") is False:
                schedule_state.record("summary", f"{day.isoformat()} 失败", ok=False)
                slot = now + timedelta(minutes=30)
                continue
            rt.logger.info(
                "daily summary day=%s stored=%s skipped=%s",
                day.isoformat(),
                result.get("count"),
                len(result.get("skipped") or []),
            )
            schedule_state.record(
                "summary",
                f"{day.isoformat()} 存 {result.get('count') or 0} 条",
                stats={"day": day.isoformat(), "stored": result.get("count")},
            )
            slot = _summary_slot(datetime.now().astimezone())
        wait = max(1.0, min(60.0, (slot - now).total_seconds()))
        if rt._SUMMARY_STOP.wait(wait):
            return


def memory_summarize(
    day: str | None = None,
    project: str | None = None,
    include_global: bool = True,
) -> dict[str, Any]:
    """Summarize memories created or updated on one local calendar day.

    day defaults to yesterday (`YYYY-MM-DD`). Without project, every scope that
    changed is summarized. With project, that scope is included, plus global
    when include_global is true. Each scope gets one summary memory (category
    `summary`); running the same day again replaces it.

    The service also writes this digest at local midnight. Call this tool when
    the user asks for a summary, not on every turn.
    """
    started = time.perf_counter()
    try:
        resolved, day_error = _resolve_summary_day(day)
        if day_error or resolved is None:
            return rt._finish(
                {"ok": False, "error": day_error or "day must be YYYY-MM-DD"},
                started,
                "memory_summarize",
            )
        if project is None and include_global:
            user_ids = None
        else:
            scopes, _ref, scope_error = rt._read_scopes(project, include_global=include_global)
            if scope_error:
                return rt._finish({"ok": False, "error": scope_error}, started, "memory_summarize")
            user_ids = {user_id for user_id, _scope_name in scopes}
        return rt._finish(_run_summary(resolved, user_ids), started, "memory_summarize")
    except Exception:
        return rt._internal_error(started, "memory_summarize")


def _run_backup(reason: str = "manual") -> dict[str, Any]:
    started_at = datetime.now(UTC)
    entry: dict[str, Any] = {
        "reason": reason,
        "ok": False,
        "target": rt.BACKUP.target or "local",
        "name": "",
        "bytes": 0,
        "count": 0,
        "local": "",
        "remote": "",
        "error": "",
    }
    try:
        problem = rt.backup_lib.requirement_error(rt.BACKUP)
        if problem:
            raise rt.backup_lib.BackupError(problem)
        key_problem = rt.backup_lib.remote_key_error(rt.BACKUP)
        if key_problem:
            raise rt.backup_lib.BackupError(key_problem)
        # Serialize backups against each other. The scroll stays outside WRITE_LOCK so
        # a large collection cannot stall memory_add for the whole read. A point written
        # mid-scroll may be missing from this archive; the next one picks it up.
        if not rt.BACKUP_LOCK.acquire(timeout=rt.BACKUP_LOCK_TIMEOUT):
            raise rt.backup_lib.BackupError("backup is already running, retry shortly")
        try:
            records = [
                {"id": str(point.id), "payload": dict(point.payload or {})}
                for point in rt._scroll_collection()
            ]
            # Optional legacy history.db snapshot; skip when unset or missing.
            history_path = getattr(rt, "HISTORY_DB", None)
            history = (
                rt.backup_lib.read_sqlite_snapshot(Path(history_path)) if history_path else None
            )
            created_at = datetime.now(UTC).isoformat()
            graph = rt.GRAPH.export() if rt.GRAPH.enabled else None
            plain = rt.backup_lib.build_archive(
                records, history, created_at=created_at, graph=graph
            )
            blob = rt.backup_lib.seal_archive(plain, rt.BACKUP.key)
            entry.update(bytes=len(blob), count=len(records))
            directory = Path(rt.BACKUP.directory)
            directory.mkdir(parents=True, exist_ok=True)
            # Reuse a pending multipart name only when the resume state matches this
            # blob. A digest mismatch must pick a fresh name so daily backups do not
            # forever overwrite one timestamp (single-PUT used to skip state checks).
            pending = rt.backup_lib.pending_upload_name(directory, rt.BACKUP.prefix)
            pending_state = directory / f"{pending}.upload.json" if pending else None
            if pending and rt.backup_lib.upload_state_matches(pending_state, blob):
                name = pending
            else:
                if pending and pending_state is not None and pending_state.is_file():
                    try:
                        rt.backup_lib.abandon_upload_state(rt.BACKUP, pending, pending_state)
                    except rt.backup_lib.BackupError:
                        # Keep the stale state so the next run can retry abort; still
                        # upload under a new name so prune retains multiple archives.
                        rt.logger.warning(
                            "stale backup upload state abandon failed name=%s",
                            pending,
                            exc_info=True,
                        )
                name = rt.backup_lib.archive_name(rt.BACKUP.prefix, datetime.now(UTC))
            local = directory / name
            local.write_bytes(blob)
            try:
                rt.backup_lib.write_checksum(directory, name, blob)
            except OSError:
                rt.logger.warning("backup checksum write failed name=%s", name, exc_info=True)
            entry.update(name=name, local=str(local))
            rt.backup_lib.prune_local(directory, rt.BACKUP.keep, prefix=rt.BACKUP.prefix)
            remote = ""
            if rt.BACKUP.target:
                try:
                    remote = rt.backup_lib.upload(
                        rt.BACKUP, name, blob, state_path=directory / f"{name}.upload.json"
                    )
                except rt.backup_lib.BackupError as exc:
                    raise rt.backup_lib.BackupError(str(exc), local=str(local)) from exc
                entry["remote"] = remote
                try:
                    rt.backup_lib.prune_remote(rt.BACKUP, rt.BACKUP.keep)
                except rt.backup_lib.BackupError:
                    rt.logger.warning("remote backup prune failed", exc_info=True)
            rt.backup_lib.record_success(
                rt.BACKUP_STATE, datetime.now(UTC), name=name, remote=remote
            )
            rt.logger.info(
                "backup archive name=%s bytes=%s memories=%s graph_nodes=%s graph_relationships=%s",
                name,
                len(blob),
                len(records),
                0 if graph is None else len(graph.get("nodes") or []),
                0 if graph is None else len(graph.get("relationships") or []),
            )
            entry["ok"] = True
            return {
                "ok": True,
                "target": rt.BACKUP.target or "local",
                "name": name,
                "bytes": len(blob),
                "count": len(records),
                "local": str(local),
                "remote": remote,
            }
        finally:
            rt.BACKUP_LOCK.release()
    except rt.backup_lib.BackupError as exc:
        entry["error"] = str(exc)
        if exc.local:
            entry["local"] = exc.local
        raise
    except Exception:
        entry["error"] = "internal error"
        raise
    finally:
        if not entry.get("ok"):
            try:
                from app import metrics

                metrics.record_backup_failure()
            except Exception:
                rt.logger.debug("backup metrics failed", exc_info=True)
        backup_history.record(
            rt.BACKUP_HISTORY_DB,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            **entry,
        )


def _run_typed_backup(kind: str, reason: str, runner: Any) -> dict[str, Any]:
    """Run one non-memory backup kind with the shared history and failure metric."""
    started_at = datetime.now(UTC)
    entry: dict[str, Any] = {
        "reason": kind,
        "ok": False,
        "target": rt.BACKUP.target or "local",
        "name": "",
        "bytes": 0,
        "count": 0,
        "local": "",
        "remote": "",
        "error": "",
    }
    try:
        result = runner()
        if not isinstance(result, Mapping):
            raise rt.backup_lib.BackupError("backup runner returned no result")
        entry.update(
            name=str(result.get("name") or ""),
            bytes=int(result.get("bytes") or 0),
            local=str(result.get("local") or ""),
            remote=str(result.get("remote") or ""),
        )
        entry["ok"] = True
        return dict(result)
    except rt.backup_lib.BackupError as exc:
        entry["error"] = str(exc)
        if exc.local:
            entry["local"] = exc.local
        raise
    except Exception:
        entry["error"] = "internal error"
        raise
    finally:
        if not entry.get("ok"):
            try:
                from app import metrics

                metrics.record_backup_failure()
            except Exception:
                rt.logger.debug("backup metrics failed", exc_info=True)
        backup_history.record(
            rt.BACKUP_HISTORY_DB,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            **entry,
        )


def _qdrant_backup_config() -> qdrant_backup.QdrantBackupConfig:
    verify: bool | ssl.SSLContext = True
    if rt.QDRANT_HTTPS and Path(rt.QDRANT_CA).is_file():
        verify = ssl.create_default_context(cafile=rt.QDRANT_CA)
        if not rt.QDRANT_TLS_VERIFY_HOSTNAME:
            verify.check_hostname = False
    scheme = "https" if rt.QDRANT_HTTPS else "http"
    return qdrant_backup.QdrantBackupConfig(
        base_url=f"{scheme}://{rt.QDRANT_HOST}:{rt.QDRANT_PORT}",
        api_key=os.getenv("AI_MEMORY_QDRANT_API_KEY", ""),
        collection=rt.COLLECTION,
        verify=verify,
    )


def _qdrant_backup_store() -> backup_artifacts.ArtifactStore:
    return backup_artifacts.ArtifactStore(
        rt.BACKUP,
        backup_artifacts.ArtifactSpec(
            kind="qdrant",
            suffix=qdrant_backup.ARTIFACT_SUFFIX,
            directory=Path(rt.BACKUP.directory) / "qdrant",
            keep=rt.BACKUP.keep,
        ),
    )


def _state_backup_paths() -> state_backup.StateBackupPaths:
    from app import secret_store

    return state_backup.StateBackupPaths(
        sqlite=Path(rt.BACKUP_HISTORY_DB),
        secrets=secret_store.secrets_path(),
        secrets_key=secret_store.key_path(),
        env=rt.ROOT / ".env",
        certs=rt.ROOT / "certs",
        data=rt.ROOT / "data",
    )


def _state_backup_store() -> backup_artifacts.ArtifactStore:
    return backup_artifacts.ArtifactStore(
        rt.BACKUP,
        backup_artifacts.ArtifactSpec(
            kind="state",
            suffix=state_backup.ARCHIVE_SUFFIX,
            directory=Path(rt.BACKUP.directory) / "state",
            keep=rt.BACKUP.keep,
        ),
    )


def _run_state_backup(reason: str = "manual") -> dict[str, Any]:
    return _run_typed_backup(
        "state",
        reason,
        lambda: state_backup.run_state_backup(
            rt.BACKUP, _state_backup_store(), _state_backup_paths()
        ),
    )


def _graphiti_backup_store() -> backup_artifacts.ArtifactStore:
    return backup_artifacts.ArtifactStore(
        rt.BACKUP,
        backup_artifacts.ArtifactSpec(
            kind="graphiti",
            suffix=graphiti_backup.ARTIFACT_SUFFIX,
            directory=Path(rt.BACKUP.directory) / "graphiti",
            keep=rt.BACKUP.keep,
        ),
    )


def _run_graphiti_backup(reason: str = "manual") -> dict[str, Any]:
    return _run_typed_backup(
        "graphiti",
        reason,
        lambda: graphiti_backup.run_graphiti_backup(
            rt.BACKUP,
            _graphiti_backup_store(),
            graphiti_backup.config_from_env(
                os.environ, graphiti_uri=os.getenv("AI_MEMORY_GRAPHITI_URI", "")
            ),
        ),
    )


def _run_qdrant_backup(reason: str = "manual") -> dict[str, Any]:
    return _run_typed_backup(
        "qdrant",
        reason,
        lambda: qdrant_backup.run_snapshot_backup(
            rt.BACKUP, _qdrant_backup_config(), _qdrant_backup_store()
        ),
    )


_BACKUP_RUNNERS: dict[str, Any] = {
    "memory": _run_backup,
    "qdrant": _run_qdrant_backup,
    "state": _run_state_backup,
    "graphiti": _run_graphiti_backup,
}


def _backup_kind_enabled(kind: str) -> bool:
    """Page switches decide which kind joins the unified scheduled run."""
    return {
        "memory": rt.BACKUP_MEMORY,
        "qdrant": rt.BACKUP_QDRANT,
        "state": rt.BACKUP_STATE_ARCHIVE,
        "graphiti": rt.BACKUP_GRAPHITI,
    }.get(kind, True)


def _backup_suite_state_path() -> Path:
    return Path(rt.BACKUP_STATE).with_name("backup-suite-state.json")


def _backup_suite_key(now: datetime) -> str:
    """Identify one scheduled slot so a retry never reruns an already-good kind."""
    if rt.BACKUP_AT is None:
        interval = max(1, int(rt.BACKUP.interval or 1))
        return f"interval:{int(now.timestamp()) // interval}"
    return f"daily:{now.date().isoformat()}:{rt.BACKUP_AT[0]:02d}:{rt.BACKUP_AT[1]:02d}"


def _load_backup_suite_state(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _save_backup_suite_state(path: Path, document: Mapping[str, Any]) -> None:
    """Replace the state atomically so a crash cannot leave half a JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(dict(document), ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _scheduled_backup(reason: str) -> bool:
    """Run every enabled backup kind once for the current scheduled slot.

    A failed kind is retried with the loop while successful kinds stay marked in
    the suite state, so one failure never duplicates every other artifact.
    """
    now = datetime.now().astimezone()
    path = _backup_suite_state_path()
    key = _backup_suite_key(now)
    previous = _load_backup_suite_state(path)
    kinds = previous.get("kinds") if previous.get("key") == key else {}
    if not isinstance(kinds, dict):
        kinds = {}
    document: dict[str, Any] = {"version": 1, "key": key, "kinds": dict(kinds)}
    failures: list[str] = []
    completed: list[str] = []
    total_bytes = 0
    for kind, runner in _BACKUP_RUNNERS.items():
        if not _backup_kind_enabled(kind):
            continue
        prior = document["kinds"].get(kind)
        if isinstance(prior, dict) and prior.get("ok") is True:
            continue
        try:
            result = runner(reason)
        except rt.backup_lib.BackupError as exc:
            rt.logger.warning("scheduled %s backup failed (%s): %s", kind, reason, exc)
            document["kinds"][kind] = {"ok": False, "error": str(exc)}
            failures.append(f"{kind}: {exc}")
        except Exception:
            rt.logger.exception("scheduled %s backup failed (%s)", kind, reason)
            document["kinds"][kind] = {"ok": False, "error": "internal error"}
            failures.append(f"{kind}: internal error")
        else:
            size = result.get("bytes") if isinstance(result, Mapping) else None
            if isinstance(size, int):
                total_bytes += size
            document["kinds"][kind] = {
                "ok": True,
                "at": datetime.now(UTC).isoformat(),
                "name": str(result.get("name") or "") if isinstance(result, Mapping) else "",
                "remote": str(result.get("remote") or "") if isinstance(result, Mapping) else "",
                "bytes": size if isinstance(size, int) else 0,
            }
            completed.append(kind)
            rt.logger.info(
                "backup kind=%s reason=%s target=%s bytes=%s",
                kind,
                reason,
                result.get("target") if isinstance(result, Mapping) else "",
                size,
            )
        _save_backup_suite_state(path, document)
    if failures:
        schedule_state.record("backup", "失败：" + "；".join(failures), ok=False)
        return False
    if not completed and not document["kinds"]:
        schedule_state.record("backup", "已关闭", ok=True)
        return True
    schedule_state.record(
        "backup",
        f"成功 · {_human_size(total_bytes)}" if total_bytes else "成功",
        stats={"bytes": total_bytes, "kinds": completed},
    )
    return True


def _human_size(size: Any) -> str:
    """Bytes for a one-line summary. Kept here so the record and the log agree."""
    if not isinstance(size, int) or size <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


# The loop calls through runtime so tests can replace the runner without importing this module.
rt._scheduled_backup = _scheduled_backup


def _backup_loop() -> None:
    if rt.BACKUP_AT is None and rt.BACKUP.interval <= 0:
        return
    if rt.BACKUP_AT is None:
        while not rt._BACKUP_STOP.wait(rt.BACKUP.interval):
            rt._scheduled_backup("interval")
        return

    skipped_for_load = False
    failed_at: datetime | None = None
    slot = rt._next_slot(datetime.now().astimezone())
    while True:
        now = datetime.now().astimezone()
        action = rt.next_backup_action(now, rt._last_backup_at(), slot, skipped_for_load)
        if action == "catch-up":
            allowed = rt.resources.load_allows(rt.BACKUP_MAX_CPU, rt.BACKUP_MAX_MEM)
            if allowed is False:
                skipped_for_load = True
                rt.logger.info(
                    "catch-up backup skipped: cpu or memory at or above %.0f%%/%.0f%%; "
                    "waiting for the %02d:%02d run",
                    rt.BACKUP_MAX_CPU,
                    rt.BACKUP_MAX_MEM,
                    rt.BACKUP_AT[0],
                    rt.BACKUP_AT[1],
                )
                action = "idle"
            elif allowed is None:
                rt.logger.warning("load probe unavailable; running the catch-up backup anyway")
        if action != "idle":
            blocked = failed_at is not None and (now - failed_at).total_seconds() < rt.BACKUP_RETRY
            if not blocked:
                if rt._scheduled_backup(action):
                    skipped_for_load = False
                    failed_at = None
                    # Any successful run (overdue / catch-up / first) advances the
                    # daily slot so we do not immediately fire a redundant daily.
                    slot = rt._next_slot(now)
                else:
                    failed_at = now
        if failed_at is not None:
            retry_in = rt.BACKUP_RETRY - (now - failed_at).total_seconds()
            delay = max(60.0, min(rt.BACKUP_TICK, retry_in if retry_in > 0 else rt.BACKUP_RETRY))
        else:
            delay = min(rt.BACKUP_TICK, max(1.0, (slot - now).total_seconds()))
        if rt._BACKUP_STOP.wait(delay):
            return


def _owned_archive(name: str) -> tuple[Path | None, str | None]:
    raw = (name or "").strip()
    if not raw or Path(raw).name != raw:
        return None, "archive name must be a file name"
    if not rt.backup_lib.owned_archive_name(raw, rt.BACKUP.prefix):
        return None, "archive name is not owned by this service"
    path = Path(rt.BACKUP.directory) / raw
    if not path.is_file():
        return None, "archive file is missing"
    return path, None


def memory_backup_verify(name: str) -> dict[str, Any]:
    """Check one local archive's sha256 sidecar and that memories.json opens."""
    started = time.perf_counter()
    try:
        path, error = _owned_archive(name)
        if error or path is None:
            return rt._finish(
                {"ok": False, "error": error or "archive file is missing"},
                started,
                "memory_backup_verify",
            )
        body = path.read_bytes()
        recorded = rt.backup_lib.read_checksum(path.parent, path.name)
        result = rt.backup_lib.verify_archive_bytes(body, recorded, key=rt.BACKUP.key)
        result["name"] = path.name
        return rt._finish(result, started, "memory_backup_verify")
    except Exception:
        return rt._internal_error(started, "memory_backup_verify")


def memory_backup_drill(name: str) -> dict[str, Any]:
    """Compare one archive with the live collection. Does not write memories back."""
    started = time.perf_counter()
    try:
        path, error = _owned_archive(name)
        if error or path is None:
            return rt._finish(
                {"ok": False, "error": error or "archive file is missing"},
                started,
                "memory_backup_drill",
            )
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "drill requires Qdrant"},
                started,
                "memory_backup_drill",
            )
        body = path.read_bytes()
        memories = rt.backup_lib.archive_memories(body, key=rt.BACKUP.key)
        current: dict[str, str] = {}
        for point in rt._scroll_collection():
            point_id = str(point.id or "")
            if not point_id:
                continue
            current[point_id] = rt._payload_text(dict(point.payload or {}))
        report = rt.backup_lib.drill_report(memories, current)
        report["ok"] = True
        report["name"] = path.name
        return rt._finish(report, started, "memory_backup_drill")
    except rt.backup_lib.BackupError as exc:
        return rt._finish({"ok": False, "error": str(exc)}, started, "memory_backup_drill")
    except Exception:
        return rt._internal_error(started, "memory_backup_drill")


def memory_backup() -> dict[str, Any]:
    """Snapshot memories and upload the archive to FTP, S3, or WebDAV.

    AI_MEMORY_BACKUP_TARGET selects ftp, s3 (oss is the same), or webdav (webdev is
    the same). Leave it empty to keep the archive on this machine. The archive
    contains memories.json and optional graph.json; a legacy history.db is
    included only if still present on disk. Vectors stay in Qdrant.
    """
    started = time.perf_counter()
    try:
        result = _run_backup()
        return rt._finish(result, started, "memory_backup")
    except rt.backup_lib.BackupError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.local:
            payload["local"] = exc.local
        return rt._finish(payload, started, "memory_backup")
    except Exception:
        return rt._internal_error(started, "memory_backup")


def memory_backup_gate() -> dict[str, Any]:
    """Check whether all four backup kinds are fresh and verified for a migration."""
    started = time.perf_counter()
    try:
        result = backup_gate.check(
            rt.BACKUP_HISTORY_DB,
            Path(rt.BACKUP.directory),
            prefix=rt.BACKUP.prefix,
        )
        return rt._finish(result, started, "memory_backup_gate")
    except backup_gate.BackupGateError as exc:
        return rt._finish({"ok": False, "error": str(exc)}, started, "memory_backup_gate")
    except Exception:
        return rt._internal_error(started, "memory_backup_gate")


def memory_backup_qdrant() -> dict[str, Any]:
    """Create, compress, encrypt, and upload one Qdrant collection snapshot."""
    started = time.perf_counter()
    try:
        return rt._finish(_run_qdrant_backup("manual"), started, "memory_backup_qdrant")
    except rt.backup_lib.BackupError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.local:
            payload["local"] = exc.local
        return rt._finish(payload, started, "memory_backup_qdrant")
    except Exception:
        return rt._internal_error(started, "memory_backup_qdrant")


def memory_backup_state() -> dict[str, Any]:
    """Archive SQLite state, secrets, environment, certificates, and key config."""
    started = time.perf_counter()
    try:
        return rt._finish(_run_state_backup("manual"), started, "memory_backup_state")
    except rt.backup_lib.BackupError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.local:
            payload["local"] = exc.local
        return rt._finish(payload, started, "memory_backup_state")
    except Exception:
        return rt._internal_error(started, "memory_backup_state")


def memory_backup_graphiti() -> dict[str, Any]:
    """Pull the newest Graphiti dump and upload it to the default object storage."""
    started = time.perf_counter()
    try:
        return rt._finish(_run_graphiti_backup("manual"), started, "memory_backup_graphiti")
    except rt.backup_lib.BackupError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.local:
            payload["local"] = exc.local
        return rt._finish(payload, started, "memory_backup_graphiti")
    except Exception:
        return rt._internal_error(started, "memory_backup_graphiti")


def _prepare_restore(
    actions: Sequence[Mapping[str, Any]],
) -> tuple[list[tuple[Mapping[str, Any], list[float]]], dict[str, int]]:
    """Embed restore payloads outside the write lock. Returns (rows, skip counts)."""
    prepared: list[tuple[Mapping[str, Any], list[float]]] = []
    counts = {"added": 0, "updated": 0, "skipped": 0}
    pending: list[Mapping[str, Any]] = []
    for action in actions:
        if str(action.get("op") or "") == "skip":
            counts["skipped"] += 1
            continue
        text = str(action.get("text") or "")
        screened = _screen_text(text, "memory_restore")
        if screened is None:
            counts["skipped"] += 1
            continue
        if screened != text:
            payload = dict(action.get("payload") or {})
            _put_payload_text(payload, screened)
            action = {**action, "text": screened, "payload": payload}
        pending.append(action)
    if pending:
        vectors = _embed_texts([str(action.get("text") or "") for action in pending], "update")
        for action, vector in zip(pending, vectors, strict=True):
            prepared.append((action, [float(value) for value in vector]))
    return prepared, counts


def _apply_restore(
    prepared: Sequence[tuple[Mapping[str, Any], list[float]]],
    counts: dict[str, int],
) -> dict[str, int]:
    if rt.QDRANT_CLIENT is None:
        raise rt.backup_lib.BackupError("restore requires Qdrant")
    batch: list[Any] = []
    for action, vector in prepared:
        operation = str(action.get("op") or "")
        payload = dict(action.get("payload") or {})
        text = str(action.get("text") or "")
        batch.append(
            rt.models.PointStruct(id=str(action.get("id")), vector=vector, payload=payload)
        )
        user_id = scope_field.payload_scope(payload)
        rt.HYBRID_CACHE.upsert(user_id, str(action.get("id")), text)
        if operation == "add":
            counts["added"] += 1
        else:
            counts["updated"] += 1
        if len(batch) >= 32:
            rt.QDRANT_CLIENT.upsert(collection_name=rt.COLLECTION, points=batch, wait=True)
            batch.clear()
    if batch:
        rt.QDRANT_CLIENT.upsert(collection_name=rt.COLLECTION, points=batch, wait=True)
    return counts


def _restore_memory_archive(
    raw: bytes,
    *,
    key: str,
    chosen: str,
    local: str,
    started: float,
    tool: str,
) -> dict[str, Any]:
    """Apply one already-loaded memory archive with an explicit decryption key."""
    memories = rt.backup_lib.archive_memories(raw, key=key)
    current: dict[str, str] = {}
    for row in memories:
        memory_id = str(row.get("id") or "")
        point = rt._load_point(memory_id)
        if point is not None:
            current[memory_id] = rt._payload_text(point.payload or {})
    actions = rt.backup_lib.replay_actions(memories, current)
    prepared, counts = _prepare_restore(actions)
    acquired = rt._acquire_write_lock("memory_restore")
    if not acquired:
        raise rt.backup_lib.BackupError("memory store is busy, retry shortly")
    try:
        counts = _apply_restore(prepared, counts)
    finally:
        rt.WRITE_LOCK.release()
    graph_nodes = graph_relationships = 0
    graph_bytes = rt.backup_lib.read_archive(rt.backup_lib.open_archive(raw, key)).get("graph.json")
    if graph_bytes and rt.GRAPH.enabled:
        graph_nodes, graph_relationships = rt.GRAPH.restore(json.loads(graph_bytes))
    rt.logger.info(
        "memory_restore name=%s added=%s updated=%s skipped=%s "
        "graph_nodes=%s graph_relationships=%s",
        chosen,
        counts.get("added"),
        counts.get("updated"),
        counts.get("skipped"),
        graph_nodes,
        graph_relationships,
    )
    result = {
        "ok": True,
        "name": chosen,
        "local": local,
        **counts,
        "graph_nodes": graph_nodes,
        "graph_relationships": graph_relationships,
    }
    rt._invalidate_brief_cache()
    return rt._finish(result, started, tool)


def memory_restore(name: str | None = None) -> dict[str, Any]:
    """Restore memories from a backup archive.

    Downloads the archive in chunks when it is not already local. A partial
    download resumes on the next call. Omit name to use the newest local
    archive, or the newest remote one when the local directory is empty.
    Points whose text already matches are left unchanged. Vectors are recomputed.
    """
    started = time.perf_counter()
    try:
        directory = Path(rt.BACKUP.directory)
        directory.mkdir(parents=True, exist_ok=True)
        chosen = _memory_restore_name(name or "")
        dest = directory / chosen
        if not dest.is_file():
            if not rt.BACKUP.target:
                raise rt.backup_lib.BackupError("no backup archive")
            rt.backup_lib.download(rt.BACKUP, chosen, dest)
        return _restore_memory_archive(
            dest.read_bytes(),
            key=rt.BACKUP.key,
            chosen=chosen,
            local=str(dest),
            started=started,
            tool="memory_restore",
        )
    except rt.backup_lib.BackupError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.local:
            payload["local"] = exc.local
        return rt._finish(payload, started, "memory_restore")
    except Exception:
        return rt._internal_error(started, "memory_restore")


def _memory_restore_name(name: str = "") -> str:
    chosen = (name or "").strip()
    if chosen:
        chosen = Path(chosen).name
        if not rt.backup_lib.owned_archive_name(chosen, rt.BACKUP.prefix):
            raise rt.backup_lib.BackupError("archive name is not owned by this service")
        return chosen
    directory = Path(rt.BACKUP.directory)
    local = [path.name for path in directory.glob("*.tar.gz")]
    if local:
        return rt.backup_lib.newest_archive(local)
    if rt.BACKUP.target:
        return rt.backup_lib.newest_archive(rt.backup_lib.list_remote_archives(rt.BACKUP))
    raise rt.backup_lib.BackupError("no backup archive")


def _restore_service_stopped() -> bool:
    return os.getenv("AI_MEMORY_BACKUP_RESTORE_SERVICE_STOPPED", "").strip() == "1"


def _restore_one(kind: str, name: str = "", *, confirm: bool) -> dict[str, Any]:
    """Plan or apply exactly one backup kind."""
    if kind == "memory":
        selected = _memory_restore_name(name)
        plan = {
            "ok": True,
            "dry_run": not confirm,
            "kind": "memory",
            "name": selected,
            "target": rt.COLLECTION,
            "rollback": "use the preceding memory archive or a Qdrant snapshot",
        }
        if not confirm:
            return plan
        restored = memory_restore(selected)
        if not restored.get("ok"):
            raise rt.backup_lib.BackupError(str(restored.get("error") or "memory restore failed"))
        plan.update({"dry_run": False, **restored})
        return plan
    if kind == "qdrant":
        if confirm and not _restore_service_stopped():
            raise rt.backup_lib.BackupError(
                "qdrant restore requires the ai-memory service to be stopped"
            )
        return qdrant_backup.restore_snapshot_backup(
            rt.BACKUP,
            _qdrant_backup_config(),
            _qdrant_backup_store(),
            name=name,
            confirm=confirm,
        )
    if kind == "state":
        return state_backup.restore_state_backup(
            rt.BACKUP,
            _state_backup_store(),
            _state_backup_paths(),
            name=name,
            confirm=confirm,
            service_stopped=_restore_service_stopped(),
        )
    if kind == "graphiti":
        return graphiti_backup.restore_graphiti_backup(
            rt.BACKUP,
            _graphiti_backup_store(),
            graphiti_backup.config_from_env(
                os.environ, graphiti_uri=os.getenv("AI_MEMORY_GRAPHITI_URI", "")
            ),
            name=name,
            confirm=confirm,
        )
    raise rt.backup_lib.BackupError(
        "backup restore kind must be memory, qdrant, state, or graphiti"
    )


def _reload_restore_runtime() -> None:
    """Re-read restored configuration before a later unified-restore layer runs."""
    from app import secret_store

    if not secret_store.overlay_process_environ():
        raise rt.backup_lib.BackupError("restored configuration could not be loaded")
    rt.QDRANT_HOST = env_config.read_str("AI_MEMORY_QDRANT_HOST", "127.0.0.1")
    rt.QDRANT_PORT = env_config.read_int("AI_MEMORY_QDRANT_PORT", 6333)
    rt.QDRANT_GRPC_PORT = env_config.read_int("AI_MEMORY_QDRANT_GRPC_PORT", 6334)
    rt.QDRANT_HTTPS = env_config.read_bool("AI_MEMORY_QDRANT_HTTPS", False)
    rt.QDRANT_CA = env_config.read_str(
        "AI_MEMORY_QDRANT_CA", str(rt.ROOT / "certs" / "qdrant-ca.pem")
    )
    rt.QDRANT_PREFER_GRPC = env_config.read_bool("AI_MEMORY_QDRANT_PREFER_GRPC", True)
    rt.QDRANT_TLS_VERIFY_HOSTNAME = env_config.read_bool(
        "AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME", True
    )
    rt.COLLECTION = env_config.read_str("AI_MEMORY_COLLECTION", "ai-memory")
    error = _reload_models()
    if error:
        raise rt.backup_lib.BackupError(error)


def _stage_restore_artifacts(
    steps: Sequence[Mapping[str, Any]],
    settings: Any,
    root: Path,
) -> dict[str, Any]:
    """Download, checksum, and decrypt every selected artifact before any write."""
    staged: dict[str, Any] = {}
    stores = {
        "state": _state_backup_store(),
        "qdrant": _qdrant_backup_store(),
        "graphiti": _graphiti_backup_store(),
    }
    for step in steps:
        kind = str(step.get("kind") or "")
        name = str(step.get("name") or "")
        if kind == "memory":
            destination = root / "memory" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            local = Path(settings.directory) / name
            if local.is_file():
                backup_artifacts.write_bytes_atomic(destination, local.read_bytes())
            else:
                rt.backup_lib.download(settings, name, destination)
            raw = destination.read_bytes()
            rt.backup_lib.archive_memories(raw, key=settings.key)
            staged[kind] = {"raw": raw, "local": str(destination), "name": name}
            continue
        store = stores[kind]
        artifact = store.download(name, root / kind / name)
        plain = root / kind / f"plain-{name}"
        backup_artifacts.open_backup_file(artifact, plain, settings.key)
        staged[kind] = {"artifact": plain, "name": name}
    return staged


def _restore_all(*, confirm: bool) -> dict[str, Any]:
    """Plan or apply the documented state -> Qdrant/memory -> Graphiti order."""
    kinds = ("state", "qdrant", "graphiti")
    steps: list[dict[str, Any]] = []
    for kind in kinds:
        try:
            steps.append(_restore_one(kind, confirm=False))
        except rt.backup_lib.BackupError as exc:
            if kind != "qdrant" or _qdrant_backup_store().available():
                raise
            fallback = _restore_one("memory", confirm=False)
            fallback["fallback_reason"] = str(exc)
            steps.append(fallback)
    plan = {
        "ok": True,
        "dry_run": not confirm,
        "order": ["state", "qdrant", "memory-fallback", "graphiti"],
        "steps": steps,
    }
    if not confirm:
        return plan
    if not _restore_service_stopped():
        raise rt.backup_lib.BackupError(
            "unified restore requires the ai-memory service to be stopped"
        )
    settings = rt.BACKUP
    staging = (
        Path(settings.directory) / "restore-staging" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    )
    staged = _stage_restore_artifacts(steps, settings, staging)
    completed: list[str] = []
    results: dict[str, Any] = {}
    try:
        results["state"] = state_backup.restore_state_backup(
            settings,
            _state_backup_store(),
            _state_backup_paths(),
            name=str(staged["state"]["name"]),
            confirm=True,
            service_stopped=True,
            artifact=staged["state"]["artifact"],
        )
        completed.append("state")
        _reload_restore_runtime()
        if "qdrant" in staged:
            results["qdrant"] = qdrant_backup.restore_snapshot_backup(
                settings,
                _qdrant_backup_config(),
                _qdrant_backup_store(),
                name=str(staged["qdrant"]["name"]),
                confirm=True,
                artifact=staged["qdrant"]["artifact"],
            )
            completed.append("qdrant")
        else:
            memory = staged["memory"]
            rt._open_qdrant()
            results["memory"] = _restore_memory_archive(
                memory["raw"],
                key=settings.key,
                chosen=str(memory["name"]),
                local=str(memory["local"]),
                started=time.perf_counter(),
                tool="memory_backup_restore_all",
            )
            completed.append("memory")
        results["graphiti"] = graphiti_backup.restore_graphiti_backup(
            settings,
            _graphiti_backup_store(),
            graphiti_backup.config_from_env(
                os.environ, graphiti_uri=os.getenv("AI_MEMORY_GRAPHITI_URI", "")
            ),
            name=str(staged["graphiti"]["name"]),
            confirm=True,
            artifact=staged["graphiti"]["artifact"],
        )
        completed.append("graphiti")
    except Exception as exc:
        schedule_state.record(
            "backup_restore",
            f"统一恢复停止：已完成 {'、'.join(completed) or '无'}；{exc}",
            ok=False,
        )
        raise rt.backup_lib.BackupError(
            f"unified restore stopped after {', '.join(completed) or 'nothing'}: {exc}"
        ) from exc
    schedule_state.record(
        "backup_restore",
        f"统一恢复完成：{'、'.join(completed)}",
        ok=True,
        stats={"completed": completed},
    )
    plan.update(
        {
            "dry_run": False,
            "completed": completed,
            "results": results,
            "staging": str(staging),
        }
    )
    return plan


def memory_backup_restore(
    kind: str,
    name: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """Restore one backup kind; confirm=False only returns the impact plan."""
    started = time.perf_counter()
    try:
        result = _restore_one(str(kind or "").strip().lower(), name, confirm=bool(confirm))
        return rt._finish(result, started, "memory_backup_restore")
    except rt.backup_lib.BackupError as exc:
        return rt._finish({"ok": False, "error": str(exc)}, started, "memory_backup_restore")
    except Exception:
        return rt._internal_error(started, "memory_backup_restore")


def memory_backup_restore_all(confirm: bool = False) -> dict[str, Any]:
    """Restore every backup layer in order; confirm=False only returns the plan."""
    started = time.perf_counter()
    try:
        return rt._finish(_restore_all(confirm=bool(confirm)), started, "memory_backup_restore_all")
    except rt.backup_lib.BackupError as exc:
        return rt._finish({"ok": False, "error": str(exc)}, started, "memory_backup_restore_all")
    except Exception:
        return rt._internal_error(started, "memory_backup_restore_all")


def _ensure_payload_indexes() -> None:
    """Indexes for the filters every scroll and dedupe lookup uses.

    `evolved_on` is a datetime so automatic review can read the oldest facts
    first. `workflow_review`, `superseded_by`, and `expiration_date` are
    keywords so cleanup and the review sweep can filter. The other fields
    stay keywords too.
    """
    client = rt.QDRANT_CLIENT
    if client is None or not hasattr(client, "create_payload_index"):
        return
    schema = getattr(rt.models, "PayloadSchemaType", None)
    field_schema = getattr(schema, "KEYWORD", "keyword")
    for field in _PAYLOAD_INDEX_FIELDS:
        _create_payload_index(client, field, field_schema)
    _create_payload_index(client, "evolved_on", getattr(schema, "DATETIME", "datetime"))


def _create_payload_index(client: Any, field: str, field_schema: Any) -> None:
    try:
        client.create_payload_index(
            collection_name=rt.COLLECTION,
            field_name=field,
            field_schema=field_schema,
            wait=True,
        )
    except Exception:
        rt.logger.debug("payload index %s already present or refused", field, exc_info=True)


def _ensure_collection() -> None:
    """Create the configured collection when it does not exist yet."""
    names = {item.name for item in rt.QDRANT_CLIENT.get_collections().collections}
    if rt.COLLECTION not in names:
        rt.QDRANT_CLIENT.create_collection(
            collection_name=rt.COLLECTION,
            vectors_config=rt.models.VectorParams(
                size=rt.EMBED_DIMS, distance=rt.models.Distance.COSINE
            ),
        )
        rt.logger.info("collection created name=%s dims=%s", rt.COLLECTION, rt.EMBED_DIMS)
    _ensure_payload_indexes()


def _exports_root() -> Path:
    directory = (rt.ROOT / "data" / "exports").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _confine_export_path(
    path: str | None,
    *,
    suffix: str | None = None,
    default_name: str | None = None,
) -> tuple[Path | None, str | None]:
    """Accept only a relative file name under data/exports. Absolute paths and `..` are refused.

    `suffix` limits an explicit name (Markdown passes `.md`). The gzip export
    leaves it unset. `default_name` replaces the gzip default when path is blank.
    """
    root = _exports_root()
    if path is None or not str(path).strip():
        if default_name:
            return root / default_name, None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return root / f"{rt.COLLECTION}-{stamp}.json.gz", None
    raw = str(path).strip()
    if "\x00" in raw:
        return None, "path must stay inside data/exports"
    candidate = Path(raw).expanduser()
    if candidate.is_absolute() or ".." in candidate.parts:
        return None, "path must stay inside data/exports"
    if suffix and candidate.suffix.lower() != suffix.lower():
        return None, f"path must end with {suffix}"
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None, "path must stay inside data/exports"
    if resolved == root:
        return None, "path must name a file inside data/exports"
    return resolved, None


def _read_export_document(source: Path) -> dict[str, Any]:
    raw = source.read_bytes()
    if len(raw) > MAX_EXPORT_BYTES:
        raise ValueError("export file is too large")
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_EXPORT_BYTES:
                raise ValueError("export file expands too far")
            chunks.append(block)
    document = json.loads(b"".join(chunks).decode())
    if not isinstance(document, dict):
        raise ValueError("export file is not a JSON object")
    return document


def memory_export(path: str | None = None) -> dict[str, Any]:
    """Write every point in the current collection to a gzipped JSON file, without vectors.

    Use it before switching AI_MEMORY_COLLECTION or the embedding model: the file is the
    rollback copy. Vectors are left out because they are rebuilt from the text by
    memory_import. The file is always under data/exports/. Pass a file name, not an
    absolute path.
    """
    started = time.perf_counter()
    try:
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "export requires Qdrant"}, started, "memory_export"
            )
        target, path_error = _confine_export_path(path)
        if path_error or target is None:
            return rt._finish(
                {"ok": False, "error": path_error or "path must stay inside data/exports"},
                started,
                "memory_export",
            )
        records = [
            {"id": str(point.id), "payload": dict(point.payload or {})}
            for point in rt._scroll_collection()
        ]
        document = {
            "version": 1,
            "collection": rt.COLLECTION,
            "model": rt.EMBED_MODEL,
            "dims": rt.EMBED_DIMS,
            "exported_at": datetime.now(UTC).isoformat(),
            "count": len(records),
            "points": records,
        }
        body = json.dumps(document, ensure_ascii=False, default=str).encode()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(gzip.compress(body, 6))
        rt.logger.info(
            "memory_export collection=%s count=%s bytes=%s path=%s",
            rt.COLLECTION,
            len(records),
            target.stat().st_size,
            target,
        )
        return rt._finish(
            {
                "ok": True,
                "collection": rt.COLLECTION,
                "count": len(records),
                "bytes": target.stat().st_size,
                "path": str(target),
            },
            started,
            "memory_export",
        )
    except Exception:
        return rt._internal_error(started, "memory_export")


def memory_import(path: str) -> dict[str, Any]:
    """Load a memory_export file into the current collection, re-embedding every text.

    Points keep their exported ids and payloads. A missing collection is created with
    AI_MEMORY_EMBED_DIMS. Use this for rollback after switching AI_MEMORY_COLLECTION.
    `path` is a file name under data/exports, not an absolute path.
    """
    started = time.perf_counter()
    try:
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "import requires Qdrant"}, started, "memory_import"
            )
        if not (path or "").strip():
            return rt._finish(
                {"ok": False, "error": "export file not found"}, started, "memory_import"
            )
        source, path_error = _confine_export_path(path)
        if path_error or source is None:
            return rt._finish(
                {"ok": False, "error": path_error or "path must stay inside data/exports"},
                started,
                "memory_import",
            )
        if not source.is_file():
            return rt._finish(
                {"ok": False, "error": "export file not found"}, started, "memory_import"
            )
        try:
            document = _read_export_document(source)
        except ValueError as exc:
            return rt._finish({"ok": False, "error": str(exc)}, started, "memory_import")
        rows = [row for row in document.get("points") or [] if isinstance(row, dict)]
        if not rows:
            return rt._finish(
                {"ok": False, "error": "export has no points"}, started, "memory_import"
            )
        _ensure_collection()
        imported = skipped = failed = 0
        prepared: list[tuple[str, dict[str, Any], str]] = []
        for row in rows:
            memory_id = str(row.get("id") or "")
            payload = dict(row.get("payload") or {})
            text = rt._payload_text(payload)
            if not memory_id or not text:
                skipped += 1
                continue
            screened = _screen_text(text, "memory_import")
            if screened is None:
                skipped += 1
                continue
            if screened != text:
                _put_payload_text(payload, screened)
                text = screened
            scope_field.normalize_payload(payload)
            prepared.append((memory_id, payload, text))
        vectors: list[list[float] | None] = []
        try:
            vectors = list(_embed_texts([text for _memory_id, _payload, text in prepared], "add"))
        except Exception:
            rt.logger.exception("memory_import batch embed failed")
            vectors = []
            for memory_id, _payload, text in prepared:
                try:
                    vectors.append(_embed_text(text, "add"))
                except Exception:
                    failed += 1
                    vectors.append(None)
                    rt.logger.exception("memory_import embed failed id=%s", memory_id)
        batch: list[Any] = []
        for (memory_id, payload, _text), vector in zip(prepared, vectors, strict=True):
            if vector is None:
                continue
            if len(vector) != rt.EMBED_DIMS:
                return rt._finish(
                    {
                        "ok": False,
                        "error": f"vector size {len(vector)} != AI_MEMORY_EMBED_DIMS "
                        f"{rt.EMBED_DIMS}",
                    },
                    started,
                    "memory_import",
                )
            batch.append(rt.models.PointStruct(id=memory_id, vector=vector, payload=payload))
        if batch:
            acquired = rt._acquire_write_lock("memory_import")
            if not acquired:
                return rt._finish(
                    {"ok": False, "error": "memory store is busy, retry shortly"},
                    started,
                    "memory_import",
                )
            try:
                for start in range(0, len(batch), 32):
                    chunk = batch[start : start + 32]
                    rt.QDRANT_CLIENT.upsert(collection_name=rt.COLLECTION, points=chunk, wait=True)
                    imported += len(chunk)
                    rt.logger.info("memory_import progress %s/%s", imported, len(rows))
            finally:
                rt.WRITE_LOCK.release()
        rt.HYBRID_CACHE.invalidate()
        rt._invalidate_brief_cache()
        rt.logger.info(
            "memory_import collection=%s imported=%s skipped=%s failed=%s source=%s",
            rt.COLLECTION,
            imported,
            skipped,
            failed,
            source,
        )
        return rt._finish(
            {
                "ok": True,
                "collection": rt.COLLECTION,
                "imported": imported,
                "skipped": skipped,
                "failed": failed,
                "source": str(source),
            },
            started,
            "memory_import",
        )
    except Exception:
        return rt._internal_error(started, "memory_import")


def memory_health() -> dict[str, Any]:
    """Return memory service health and storage configuration without exposing secrets."""
    started = time.perf_counter()
    try:
        qdrant_counts = {"points": None, "indexed": None, "segments": None}
        if rt.QDRANT_CLIENT is not None:
            qdrant_counts = vectors_lib.collection_counts(
                rt.QDRANT_CLIENT.get_collection(rt.COLLECTION)
            )
        try:
            distill_queued = rt._DISTILL_QUEUE.depth()
        except Exception:
            rt.logger.warning("distill queue depth failed", exc_info=True)
            distill_queued = None
        result = {
            "ok": True,
            "service": "ai-memory-memory",
            "pid": os.getpid(),
            "host": rt.HOST,
            "port": rt.PORT,
            "llm_model": rt.LLM_MODEL,
            "embed_model": rt.EMBED_MODEL,
            "embed_dims": rt.EMBED_DIMS,
            "embed_cache": rt.EMBED_CACHE.name,
            "collection": rt.COLLECTION,
            "vector_store": rt.VECTOR_STORE,
            "qdrant_points": qdrant_counts.get("points"),
            "qdrant_indexed": qdrant_counts.get("indexed"),
            "qdrant_segments": qdrant_counts.get("segments"),
            "hybrid_enabled": rt.HYBRID_ENABLED
            and rt.VECTOR_STORE == "qdrant"
            and rt.QDRANT_CLIENT is not None,
            "rrf_k": rt.HYBRID_RRF_K,
            "onnx": onnx_status.health_payload(),
            "small_llm": _small_llm_status(),
            "llm": _llm_observe_status(),
            "dedupe_enabled": rt.DEDUPE_ENABLED,
            "auth_required": bool(rt.ACCESS_TOKEN),
            "daily_summary": rt.DAILY_SUMMARY,
            "summary_at": f"{rt.SUMMARY_AT[0]:02d}:{rt.SUMMARY_AT[1]:02d}",
            "backfill_interval": rt.BACKFILL_INTERVAL,
            "evolve_interval": rt.EVOLVE_INTERVAL,
            "cold_interval": rt.COLD_INTERVAL,
            "purge_interval": rt.PURGE_INTERVAL,
            "evolve": rt.EVOLVE,
            "cold": rt.COLD,
            "triage": rt.TRIAGE,
            "triage_interval": rt.TRIAGE_INTERVAL,
            "dedupe_scan": rt.DEDUPE_SCAN,
            "dedupe_scan_interval": rt.DEDUPE_SCAN_INTERVAL,
            "dedupe_auto_merge": rt.DEDUPE_AUTO_MERGE,
            "triage_buckets": list(rt.TRIAGE_BUCKETS),
            "triage_suggest_confidence": rt.TRIAGE_SUGGEST_CONFIDENCE,
            "advisory_auto_apply": rt.ADVISORY_AUTO_APPLY,
            "triage_llm_review": rt.TRIAGE_LLM_REVIEW,
            "auto_apply_cross_scope": rt.AUTO_APPLY_CROSS_SCOPE,
            "auto_apply_dedupe": rt.AUTO_APPLY_DEDUPE,
            "auto_apply_conflict": rt.AUTO_APPLY_CONFLICT,
            "conflict_archive_low": rt.CONFLICT_ARCHIVE_LOW,
            "conflict_archive_low_score": rt.CONFLICT_ARCHIVE_LOW_SCORE,
            "conflict_archive_low_layer_score": rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE,
            "auto_apply_entity_review": rt.AUTO_APPLY_ENTITY_REVIEW,
            "ai_decision": rt.AI_DECISION,
            "triage_last_run": _triage_last_run() or None,
            "cold_after_days": rt.COLD_AFTER_DAYS,
            "reflexion": rt.REFLEXION,
            "self_evo": rt.SELF_EVO,
            "rerank_learn": rt.RERANK_LEARN,
            "rerank_weights": asdict(rt.RERANK.weights),
            "neo4j": rt.GRAPH.enabled,
            "neo4j_connected": rt.GRAPH.connected() if rt.GRAPH.enabled else None,
            "backup": rt.BACKUP.target or "local",
            "backup_tls": rt.BACKUP.tls,
            "backup_at": None
            if rt.BACKUP_AT is None
            else f"{rt.BACKUP_AT[0]:02d}:{rt.BACKUP_AT[1]:02d}",
            "backup_interval": rt.BACKUP.interval,
            "backup_last_ok": (
                None
                if (stamp := rt._last_backup_at()) is None
                else stamp.astimezone(UTC).isoformat()
            ),
            "backup_max_cpu": rt.BACKUP_MAX_CPU,
            "backup_max_mem": rt.BACKUP_MAX_MEM,
            "distill_queue": rt._DISTILL_QUEUE.name,
            "distill_queued": distill_queued,
            "graphiti_queue": graphiti_queue_health(),
            "available": not rt.missing_service_config(),
            "missing": rt.missing_service_config(),
            "max_http_content_length": rt.MAX_HTTP_CONTENT_LENGTH,
            "max_query_chars": rt.MAX_QUERY_CHARS,
            "hybrid_index": rt.HYBRID_CACHE.stats(),
            "time": datetime.now(UTC).isoformat(),
        }
        if rt.VECTOR_STORE == "qdrant":
            result.update(
                {
                    "qdrant_host": rt.QDRANT_HOST,
                    "qdrant_port": rt.QDRANT_PORT,
                }
            )
        return rt._finish(result, started, "memory_health")
    except Exception:
        return rt._internal_error(started, "memory_health")


def _small_llm_status() -> dict[str, Any]:
    try:
        from app import small_llm

        return small_llm.status()
    except Exception:
        rt.logger.warning("small llm status read failed", exc_info=True)
        return {"enabled": False, "error": "status_unavailable"}


def _llm_observe_status() -> dict[str, Any]:
    try:
        from app import metrics

        return metrics.llm_snapshot()
    except Exception:
        rt.logger.warning("llm observation status read failed", exc_info=True)
        return {"error": "status_unavailable"}


def _mcp_transport_security() -> Any:
    """Explicit Host/Origin allow-list for non-loopback binds; SDK defaults on loopback."""
    from mcp.server.transport_security import TransportSecuritySettings

    host = (rt.HOST or "").strip() or "127.0.0.1"
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if is_loopback:
        return None
    allowed_hosts: list[str] = []
    extra_hosts = _env("AI_MEMORY_ALLOWED_HOSTS", "").strip()
    if extra_hosts:
        allowed_hosts.extend(item.strip() for item in extra_hosts.split(",") if item.strip())
    if host not in {"0.0.0.0", "::", ""}:
        allowed_hosts.extend([host, f"{host}:{rt.PORT}"])
    # Certificate SAN often uses the machine hostname (e.g. Z423-BADK); include it
    # when available instead of hard-coding a public mapped IP.
    hostname = (socket.gethostname() or "").strip()
    if hostname and hostname.lower() not in {"localhost", "127.0.0.1"}:
        allowed_hosts.extend([hostname, f"{hostname}:{rt.PORT}"])
    hosts = list(dict.fromkeys(allowed_hosts))
    allowed_origins: list[str] = []
    extra_origins = _env("AI_MEMORY_ALLOWED_ORIGINS", "").strip()
    if extra_origins:
        allowed_origins.extend(item.strip() for item in extra_origins.split(",") if item.strip())
    else:
        for entry in hosts:
            for scheme in ("https", "http"):
                allowed_origins.append(f"{scheme}://{entry}")
                # Host without an explicit port also accepts the listen port form.
                if entry.count(":") == 0 or (entry.startswith("[") and entry.endswith("]")):
                    allowed_origins.append(f"{scheme}://{entry}:{rt.PORT}")
    origins = list(dict.fromkeys(allowed_origins))
    rt.logger.info("MCP transport allowed_hosts=%s allowed_origins=%s", hosts, origins)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


# Gates created with the ASGI app. Settings saves update these in place.
_http_guards: dict[str, Any] = {"ip": None, "bearers": []}


def _build_asgi_app() -> Any:
    """Wrap the MCP transport with auth and body-size guards."""
    security = _mcp_transport_security()
    streamable = mcp.streamable_http_app
    try:
        params = inspect.signature(streamable).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_stateless = "stateless_http" in params
    accepts_security = "transport_security" in params
    if security is not None and params and not accepts_security:
        raise RuntimeError(
            "MCP SDK rejected transport_security; refuse to start without Host protection"
        )

    app: Any = None
    kwargs: dict[str, Any] = {}
    if accepts_stateless or not params:
        kwargs["stateless_http"] = True
    if security is not None:
        kwargs["transport_security"] = security
    try:
        app = streamable(**kwargs) if kwargs else streamable()
    except TypeError as first:
        settings = getattr(mcp, "settings", None)
        if settings is not None and hasattr(settings, "stateless_http"):
            settings.stateless_http = True
        try:
            fallback: dict[str, Any] = {}
            if security is not None:
                fallback["transport_security"] = security
            app = streamable(**fallback) if fallback else streamable()
        except TypeError as second:
            if security is not None:
                raise RuntimeError(
                    "MCP SDK rejected transport_security; refuse to start without Host protection"
                ) from second
            app = streamable()
            del first
    if app is None:
        raise RuntimeError("MCP streamable_http_app failed to initialize")
    from app import client_nodes

    app = client_nodes.NodeReportMiddleware(app)
    app = http_limits.BodySizeLimitMiddleware(app, rt.MAX_HTTP_CONTENT_LENGTH)
    limiter = None
    from app import access_tokens

    token_hooks = {
        "resolver": access_tokens.accept_credential,
        "on_admin": access_tokens.adopt_admin,
        "on_clear": access_tokens.clear_grant,
    }
    if rt.RATE_LIMIT:
        # Inside auth when a token is configured: only verified traffic shares the
        # bearer bucket. Forged Authorization values collapse to the client IP.
        # The same bucket covers /activity and /dashboard, which are served
        # before this wrapper.
        limiter = http_limits.TokenBucketRateLimitMiddleware(
            app,
            rate=rt.RATE_LIMIT_PER_SEC,
            capacity=rt.RATE_LIMIT_BURST,
            auth_token=rt.ACCESS_TOKEN or None,
            previous_token=rt.PREVIOUS_TOKEN or None,
            previous_until=rt.PREVIOUS_TOKEN_UNTIL if rt.PREVIOUS_TOKEN else None,
            **token_hooks,
        )
        app = limiter
    auth_gate = None
    if rt.ACCESS_TOKEN:
        auth_gate = http_limits.BearerAuthMiddleware(
            app,
            rt.ACCESS_TOKEN,
            previous_token=rt.PREVIOUS_TOKEN,
            previous_until=rt.PREVIOUS_TOKEN_UNTIL if rt.PREVIOUS_TOKEN else None,
            **token_hooks,
        )
        app = auth_gate
    activity_site = activity_lib.ActivitySite(
        app,
        rt.ACTIVITY,
        token=rt.ACCESS_TOKEN,
        previous_token=rt.PREVIOUS_TOKEN,
        previous_until=rt.PREVIOUS_TOKEN_UNTIL if rt.PREVIOUS_TOKEN else None,
        origins=rt.ACTIVITY_ORIGINS,
        limiter=limiter,
        **token_hooks,
    )
    from app.static_site import StaticSite

    site = StaticSite(activity_site, rt.WEB_DIST)
    # Always present so a later settings save can tighten or clear the lists.
    ip_filter = http_limits.IPFilterMiddleware(site, allow=rt.IP_ALLOWLIST, deny=rt.IP_DENYLIST)
    bearers: list[Any] = [activity_site._tokens]
    if auth_gate is not None:
        bearers.append(auth_gate._tokens)
    if limiter is not None and limiter._tokens is not None:
        bearers.append(limiter._tokens)
    _http_guards["ip"] = ip_filter
    _http_guards["bearers"] = bearers
    return ip_filter


def _warmup_retrieval() -> None:
    """Prebuild the global BM25 index and fill the embed cache after listen starts.

    Failures stay soft: a cold first search is preferable to blocking startup.
    """
    try:
        rt.HYBRID_CACHE.index_for("global")
        rt.logger.info("warmup hybrid index ready for global")
    except Exception:
        rt.logger.warning("warmup hybrid index failed", exc_info=True)
    try:
        vector = rt._embed_query("warmup")
        if vector is None:
            rt.logger.warning("warmup embedding returned empty")
        else:
            rt.logger.info("warmup embedding cache primed")
    except Exception:
        rt.logger.warning("warmup embedding failed", exc_info=True)


def _open_embed_cache(prefix: str) -> Any:
    maxsize = max(1, env_config.read_int("AI_MEMORY_EMBED_CACHE_MAX", rt.EMBED_CACHE_MAX))
    return embed_cache_lib.open_embed_cache(
        _env("AI_MEMORY_EMBED_CACHE_BACKEND", "memory"),
        maxsize=maxsize,
        ttl=lambda: rt.EMBED_CACHE_TTL,
        redis_url=os.getenv("AI_MEMORY_REDIS_URL", ""),
        garnet_url=os.getenv("AI_MEMORY_GARNET_URL", ""),
        sqlite_path=_env("AI_MEMORY_SQLITE_PATH", str(rt.ROOT / "data" / "ai-memory.sqlite")),
        prefix=prefix,
        socket_timeout=_EMBED_CACHE_SOCKET_TIMEOUT,
    )


def _configure_embed_cache() -> None:
    """Use Redis or Garnet when asked. A missing server keeps the memory cache.

    Document chunks use the same backend and a separate prefix.
    """
    rt.EMBED_CACHE = _open_embed_cache(_env("AI_MEMORY_EMBED_CACHE_PREFIX", "ai-memory:embed"))
    rt.DOC_EMBED_CACHE = _open_embed_cache("ai-memory:doc-embed")


def _reload_embed_cache() -> None:
    """Swap the query cache now. Cached vectors are reusable by either store."""
    previous = rt.EMBED_CACHE
    previous_doc = rt.DOC_EMBED_CACHE
    _configure_embed_cache()
    if rt.EMBED_CACHE is not previous:
        rt.logger.info("embed cache switched %s -> %s", previous.name, rt.EMBED_CACHE.name)
        previous.close()
    if rt.DOC_EMBED_CACHE is not previous_doc:
        rt.logger.info(
            "document embed cache switched %s -> %s",
            previous_doc.name,
            rt.DOC_EMBED_CACHE.name,
        )
        previous_doc.close()


def _configure_distill_queue() -> None:
    """Use Redis when asked. A missing or unreachable Redis keeps the memory queue."""
    opened = distill_queue_lib.open_distill_queue(
        _env("AI_MEMORY_DISTILL_BACKEND", "memory"),
        redis_url=os.getenv("AI_MEMORY_REDIS_URL", ""),
        key=_env("AI_MEMORY_REDIS_QUEUE_KEY", "ai-memory:distill"),
        nats_url=os.getenv("AI_MEMORY_NATS_URL", ""),
        nats_stream=_env("AI_MEMORY_NATS_STREAM", "ai-memory-distill"),
        nats_subject=_env("AI_MEMORY_NATS_SUBJECT", "ai-memory.distill"),
        nats_durable=_env("AI_MEMORY_NATS_DURABLE", "ai-memory-distill"),
        sqlite_path=_env("AI_MEMORY_SQLITE_PATH", str(rt.ROOT / "data" / "ai-memory.sqlite")),
        socket_timeout=_REDIS_SOCKET_TIMEOUT,
    )
    current = rt._DISTILL_QUEUE
    if not isinstance(current, distill_queue_lib.SwitchableDistillQueue):
        current = distill_queue_lib.SwitchableDistillQueue(current)
        rt._DISTILL_QUEUE = current
    current.request(opened)


def _configure_graphiti_queue() -> None:
    """Open the extraction queue on whatever the config table selects for queues.

    Backend, addresses and defaults come from the distill queue entries:
    `AI_MEMORY_DISTILL_BACKEND`, `AI_MEMORY_NATS_*`, `AI_MEMORY_REDIS_URL`, `AI_MEMORY_SQLITE_PATH`.
    Only the three NATS names take a `-graphiti` suffix: one JetStream work queue
    hands each message to a single consumer, so the distill loop would otherwise
    eat these. Redis and SQLite separate by key instead.
    """
    stream = _env("AI_MEMORY_NATS_STREAM", "ai-memory-distill")
    subject = _env("AI_MEMORY_NATS_SUBJECT", "ai-memory.distill")
    durable = _env("AI_MEMORY_NATS_DURABLE", "ai-memory-distill")
    opened = distill_queue_lib.open_distill_queue(
        _env("AI_MEMORY_DISTILL_BACKEND", "memory"),
        maxsize=GRAPHITI_QUEUE_MAX,
        redis_url=os.getenv("AI_MEMORY_REDIS_URL", ""),
        key=_env("AI_MEMORY_REDIS_QUEUE_KEY", "ai-memory:distill") + ":graphiti",
        nats_url=os.getenv("AI_MEMORY_NATS_URL", ""),
        nats_stream=f"{stream}-graphiti",
        nats_subject=f"{subject}.graphiti",
        nats_durable=f"{durable}-graphiti",
        sqlite_path=_env("AI_MEMORY_SQLITE_PATH", str(rt.ROOT / "data" / "ai-memory.sqlite")),
        socket_timeout=_REDIS_SOCKET_TIMEOUT,
    )
    # An in-process store is only reachable from the process that filled it, and
    # the HTTP worker has no consumer. Keep extraction on the distill path there.
    shared = not isinstance(opened, distill_queue_lib.MemoryDistillQueue)
    rt._GRAPHITI_ASYNC = shared
    current = rt._GRAPHITI_QUEUE
    if not isinstance(current, distill_queue_lib.SwitchableDistillQueue):
        current = distill_queue_lib.SwitchableDistillQueue(current, label="graphiti")
        rt._GRAPHITI_QUEUE = current
    # A saved switch sends new tasks to the new store at once; the consumer keeps
    # draining the old one and swaps after it reports empty.
    current.request(opened)
    rt.logger.info(
        "graphiti queue uses %s%s",
        opened.name,
        "" if shared else "; extraction stays on the distill path",
    )


def _configure_doc_ingest_queue() -> None:
    """Open the document queue on the same backend as the distill queue."""
    from app import document_ingest

    opened = document_ingest.open_queue(socket_timeout=_REDIS_SOCKET_TIMEOUT)
    current = rt._DOC_INGEST_QUEUE
    if not isinstance(current, distill_queue_lib.SwitchableDistillQueue):
        current = distill_queue_lib.SwitchableDistillQueue(current)
        rt._DOC_INGEST_QUEUE = current
    current.request(opened)


def _doc_ingest_loop() -> None:
    """Write queued document files. The scan call returns before this finishes."""
    from app import document_ingest

    embed_lane.use_background()
    rt._DOC_INGEST_ASYNC = True
    while not rt._DOC_INGEST_STOP.is_set():
        try:
            item = rt._DOC_INGEST_QUEUE.get(timeout=20)
        except Exception:
            rt.logger.warning("document ingest queue read failed", exc_info=True)
            if rt._DOC_INGEST_STOP.wait(5):
                return
            continue
        if item is None:
            continue
        _user, payload = item
        document_ingest.handle_queued(payload)


def _reload_models() -> str | None:
    """Apply the selected llm/embedding rows.

    Endpoint and key changes apply at once. A different embedding model or
    width needs every stored vector rebuilt, which only the startup path does,
    so those two keep the old settings and ask for a restart.
    """
    dims = env_config.read_int("AI_MEMORY_EMBED_DIMS", rt.EMBED_DIMS)
    if dims != rt.EMBED_DIMS:
        return "嵌入维度已变化，需要重启并重跑 --reembed"
    if _env("AI_MEMORY_EMBED_MODEL", rt.EMBED_MODEL) != rt.EMBED_MODEL:
        return "嵌入模型已变化，需要重启并重建向量"
    rt.API_KEY = _env("AI_MEMORY_API_KEY", "")
    rt.BASE_URL = _env("AI_MEMORY_BASE_URL", "").rstrip("/")
    rt.LLM_MODEL = _env("AI_MEMORY_LLM_MODEL", rt.LLM_MODEL)
    rt.EMBED_MODEL = _env("AI_MEMORY_EMBED_MODEL", rt.EMBED_MODEL)
    rt.EMBED_BASE_URL = _env("AI_MEMORY_EMBED_BASE_URL", rt.BASE_URL).rstrip("/")
    rt.EMBED_API_KEY = _env("AI_MEMORY_EMBED_API_KEY", rt.API_KEY)
    rt.memory.reset()
    rt.logger.info(
        "model config applied llm=%s embed=%s dims=%s",
        rt.LLM_MODEL,
        rt.EMBED_MODEL,
        rt.EMBED_DIMS,
    )
    return None


_LIVE_GROUPS = {
    "llm": "models",
    "small_llm": "small_llm",
    "rerank": "rerank",
    "embedding": "models",
    "cache": "cache",
    "redis": "cache",
    "garnet": "cache",
    "queue": "queue",
    "nats": "queue",
    "parser": "parser",
    "runtime": "runtime",
    "retrieval": "runtime",
    "hybrid": "runtime",
    "summary": "runtime",
    "ingest": "runtime",
    "app": "app",
    "alert": "alert",
    "audit": "audit",
    "access": "access",
}
_RUNTIME_HOT = frozenset(
    {
        "AI_MEMORY_REVIEW_GATE",
        "AI_MEMORY_REVIEW_SCOPE",
        "AI_MEMORY_REVIEW_TTL_HOURS",
        "AI_MEMORY_TRIAGE",
        "AI_MEMORY_TRIAGE_INTERVAL",
        "AI_MEMORY_TRIAGE_BUCKETS",
        "AI_MEMORY_TRIAGE_LIMIT",
        "AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE",
        "AI_MEMORY_ADVISORY_AUTO_APPLY",
        "AI_MEMORY_TRIAGE_LLM_REVIEW",
        "AI_MEMORY_TRIAGE_LLM_LIMIT",
        "AI_MEMORY_TRIAGE_LLM_BATCH",
        "AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS",
        "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE",
        "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE",
        "AI_MEMORY_AUTO_APPLY_DEDUPE",
        "AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE",
        "AI_MEMORY_AUTO_APPLY_CONFLICT",
        "AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE",
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW",
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE",
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE",
        "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW",
        "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE",
        "AI_MEMORY_AI_DECISION",
        "AI_MEMORY_AI_DECISION_INTERVAL",
        "AI_MEMORY_AI_DECISION_LIMIT",
        "AI_MEMORY_AI_DECISION_CONFIDENCE",
        "AI_MEMORY_RERANK_BUCKET_LEARN",
        "AI_MEMORY_TRUST_DEFAULT",
        "AI_MEMORY_TRUST_LOW",
        "AI_MEMORY_TRUST_HIGH",
        "AI_MEMORY_GAP_COSINE_MIN",
        "AI_MEMORY_GAP_RRF_MIN",
        "AI_MEMORY_GAP_KEEP_DAYS",
        # Idle loops read these globals every pass; reload_operator_switches rewrites them.
        "AI_MEMORY_EVOLVE",
        "AI_MEMORY_EVOLVE_INTERVAL",
        "AI_MEMORY_DAILY_SUMMARY",
        "AI_MEMORY_SUMMARY_AT",
        "AI_MEMORY_COLD",
        "AI_MEMORY_COLD_INTERVAL",
        "AI_MEMORY_PURGE",
        "AI_MEMORY_PURGE_INTERVAL",
        "AI_MEMORY_WORKFLOW_REVIEW_SWEEP",
        "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL",
        "AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS",
        "AI_MEMORY_WORKFLOW_REVIEW_BATCH",
        "AI_MEMORY_BACKFILL_INTERVAL",
        "AI_MEMORY_STAGGER_MINUTES",
        "AI_MEMORY_BACKUP_MEMORY",
        "AI_MEMORY_BACKUP_QDRANT",
        "AI_MEMORY_BACKUP_STATE",
        "AI_MEMORY_BACKUP_GRAPHITI",
        "AI_MEMORY_HEALTH_CHECK_INTERVAL",
        "AI_MEMORY_EVAL_FEEDBACK_INTERVAL",
        "AI_MEMORY_DEDUPE_SCAN",
        "AI_MEMORY_DEDUPE_SCAN_INTERVAL",
        "AI_MEMORY_DEDUPE_AUTO_MERGE",
        "AI_MEMORY_TAG_SUGGEST",
        "AI_MEMORY_TAG_SUGGEST_INTERVAL",
        "AI_MEMORY_TAG_SUGGEST_LIMIT",
        "AI_MEMORY_ENTITY_ALIGN",
        "AI_MEMORY_ENTITY_ALIGN_INTERVAL",
        "AI_MEMORY_ENTITY_ALIGN_LIMIT",
        "AI_MEMORY_PII_SUGGEST",
        "AI_MEMORY_PII_SUGGEST_INTERVAL",
        "AI_MEMORY_PII_SUGGEST_LIMIT",
        "AI_MEMORY_FACT_AUDIT",
        "AI_MEMORY_FACT_AUDIT_INTERVAL",
        "AI_MEMORY_FACT_AUDIT_LIMIT",
        "AI_MEMORY_TUNING_SUGGEST",
        "AI_MEMORY_TUNING_SUGGEST_INTERVAL",
        "AI_MEMORY_TUNING_SUGGEST_LIMIT",
        "AI_MEMORY_GAP_QUESTIONS",
        "AI_MEMORY_GAP_QUESTIONS_INTERVAL",
        "AI_MEMORY_GAP_QUESTIONS_LIMIT",
        "AI_MEMORY_GIT_IMPORT",
        "AI_MEMORY_DIGEST",
        "AI_MEMORY_DIGEST_TTL",
        "AI_MEMORY_CROSS_SCOPE",
        "AI_MEMORY_CROSS_SCOPE_INTERVAL",
        "AI_MEMORY_CROSS_SCOPE_LIMIT",
        "AI_MEMORY_PII_REDACT",
        "AI_MEMORY_ACTIVITY",
        # Logging and write-lock timing: read at call time, so no restart.
        "AI_MEMORY_LOG_LEVEL",
        "AI_MEMORY_WRITE_LOCK_TIMEOUT",
        "AI_MEMORY_WRITE_LOCK_WARN_S",
        # Ranking: ai_memory_search reads these off `rt.` per query.
        "AI_MEMORY_RRF_K",
        "AI_MEMORY_RRF_W_DENSE",
        "AI_MEMORY_RRF_W_BM25",
        "AI_MEMORY_RRF_W_ENTITY",
        "AI_MEMORY_MMR_LAMBDA",
        "AI_MEMORY_DENSE_MIN_SCORE",
        "AI_MEMORY_ABSTAIN_COSINE_MIN",
        "AI_MEMORY_MAX_QUERY_CHARS",
        # Hybrid pool and tokenizer: queried per search; a tokenizer flip drops
        # the BM25 indexes inside reload_operator_switches.
        "AI_MEMORY_HYBRID_ENABLED",
        "AI_MEMORY_HYBRID_POOL",
        "AI_MEMORY_HYBRID_MAX_POOL",
        "AI_MEMORY_HYBRID_MAX_SCOPES",
        "AI_MEMORY_HYBRID_TTL",
        "AI_MEMORY_BM25_CJK_UNIGRAM",
        # Write path and summary budgets.
        "AI_MEMORY_DEDUPE_ENABLED",
        "AI_MEMORY_DEDUPE_COSINE",
        "AI_MEMORY_CORE_MAX_CHARS",
        "AI_MEMORY_EMBED_CACHE_TTL",
        "AI_MEMORY_SUMMARY_MAX_ITEMS",
        "AI_MEMORY_SUMMARY_MAX_SCOPES",
        "AI_MEMORY_BRIEF_CACHE_TTL",
        "AI_MEMORY_BRIEF_CACHE_MAX",
        "AI_MEMORY_BRIEF_HALF_LIFE_DAYS",
        "AI_MEMORY_ACCESS_HALF_LIFE_DAYS",
        # Local ONNX rerank and injection marking: read per request.
        "AI_MEMORY_ONNX_RERANK",
        "AI_MEMORY_ONNX_RERANK_DIR",
        "AI_MEMORY_ONNX_RERANK_TOP_N",
        "AI_MEMORY_ONNX_RERANK_TIMEOUT_MS",
        "AI_MEMORY_ONNX_RERANK_MAX_LENGTH",
        "AI_MEMORY_ONNX_RERANK_THREADS",
        "AI_MEMORY_RERANK_PROVIDER",
        "AI_MEMORY_RERANK_TIMEOUT_MS",
        "AI_MEMORY_RERANK_CACHE",
        "AI_MEMORY_RERANK_CACHE_TTL",
        "AI_MEMORY_RERANK_CACHE_MAX",
        "AI_MEMORY_RERANK_KEEPALIVE",
        "AI_MEMORY_INJECTION_WRITE",
        "AI_MEMORY_INJECTION_SEARCH",
        "AI_MEMORY_INJECTION_DIR",
        "AI_MEMORY_INJECTION_THRESHOLD",
        "AI_MEMORY_INJECTION_HIGH",
        "AI_MEMORY_INJECTION_TIMEOUT_MS",
        "AI_MEMORY_INJECTION_MAX_LENGTH",
        "AI_MEMORY_INJECTION_THREADS",
        "AI_MEMORY_QUERY_REWRITE",
        "AI_MEMORY_QUERY_REWRITE_MODE",
        "AI_MEMORY_QUERY_REWRITE_COUNT",
        "AI_MEMORY_QUERY_REWRITE_TIMEOUT_MS",
        "AI_MEMORY_BRIEF_COMPRESS",
        "AI_MEMORY_BRIEF_COMPRESS_TIMEOUT_MS",
        "AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL",
        "AI_MEMORY_BRIEF_COMPRESS_MAX_TOKENS",
        "AI_MEMORY_SKILL_DRAFT",
        "AI_MEMORY_SKILL_DRAFT_INTERVAL",
        "AI_MEMORY_SKILL_DRAFT_LLM",
        "AI_MEMORY_SKILL_DRAFT_TIMEOUT_MS",
        "AI_MEMORY_SKILL_DRAFT_MIN",
        "AI_MEMORY_SKILL_DRAFT_DIR",
        "AI_MEMORY_SMALL_LLM",
        "AI_MEMORY_SMALL_LLM_RATIO",
        "AI_MEMORY_SMALL_LLM_TASKS",
        "AI_MEMORY_SMALL_LLM_TIMEOUT_MS",
        "AI_MEMORY_SMALL_LLM_FALLBACK",
        "AI_MEMORY_SMALL_LLM_MAX_TOKENS",
        "AI_MEMORY_REWRITE_EVAL",
        "AI_MEMORY_REWRITE_EVAL_INTERVAL",
        "AI_MEMORY_REWRITE_EVAL_LIMIT",
        "AI_MEMORY_REWRITE_EVAL_MODES",
        "AI_MEMORY_INJECTION_EVAL",
        "AI_MEMORY_INJECTION_EVAL_INTERVAL",
        "AI_MEMORY_GAP_CLUSTER_DRAFT",
    }
)
_LIVE_ENV_KEYS = {
    "models": (
        "AI_MEMORY_API_KEY",
        "AI_MEMORY_BASE_URL",
        "AI_MEMORY_LLM_MODEL",
        "AI_MEMORY_EMBED_API_KEY",
        "AI_MEMORY_EMBED_BASE_URL",
        "AI_MEMORY_EMBED_MODEL",
        "AI_MEMORY_EMBED_DIMS",
    ),
    "small_llm": (
        "AI_MEMORY_SMALL_LLM_PROVIDER",
        "AI_MEMORY_SMALL_LLM_MODEL",
        "AI_MEMORY_SMALL_LLM_BASE_URL",
        "AI_MEMORY_SMALL_LLM_DIR",
        "AI_MEMORY_SMALL_LLM_CHAT_FORMAT",
        "AI_MEMORY_SMALL_LLM_API_KEY",
    ),
    "rerank": (
        "AI_MEMORY_RERANK_MODEL",
        "AI_MEMORY_RERANK_BASE_URL",
        "AI_MEMORY_RERANK_API_KEY",
    ),
    "cache": ("AI_MEMORY_EMBED_CACHE_BACKEND", "AI_MEMORY_REDIS_URL", "AI_MEMORY_GARNET_URL"),
    "queue": (
        "AI_MEMORY_DISTILL_BACKEND",
        "AI_MEMORY_REDIS_URL",
        "AI_MEMORY_REDIS_QUEUE_KEY",
        "AI_MEMORY_NATS_URL",
        "AI_MEMORY_NATS_STREAM",
        "AI_MEMORY_NATS_SUBJECT",
        "AI_MEMORY_NATS_DURABLE",
        "AI_MEMORY_SQLITE_PATH",
    ),
    "parser": ("AI_MEMORY_DOC_PARSER", "AI_MEMORY_DOC_DIR", "AI_MEMORY_DOC_SUFFIXES"),
    "app": ("AI_MEMORY_IP_ALLOWLIST", "AI_MEMORY_IP_DENYLIST"),
    "alert": (
        "AI_MEMORY_ALERT_WEBHOOK_URL",
        "AI_MEMORY_ALERT_WEBHOOK_SECRET",
        "AI_MEMORY_ALERT_SEARCH_MS",
        "AI_MEMORY_ALERT_ABSTAIN_MIN",
        "AI_MEMORY_ALERT_ABSTAIN_RATIO",
        "AI_MEMORY_ALERT_QUEUE_DEPTH",
        "AI_MEMORY_ALERT_COOLDOWN_S",
    ),
    "audit": ("AI_MEMORY_AUDIT_WEBHOOK_URL", "AI_MEMORY_AUDIT_WEBHOOK_SECRET"),
    "access": (
        "AI_MEMORY_ACCESS_TOKEN",
        "AI_MEMORY_PREVIOUS_TOKEN",
        "AI_MEMORY_PREVIOUS_TOKEN_UNTIL",
    ),
    "runtime": (
        "AI_MEMORY_SECRET_POLICY",
        "AI_MEMORY_EVOLVE",
        "AI_MEMORY_DAILY_SUMMARY",
        "AI_MEMORY_COLD",
        "AI_MEMORY_PURGE",
        "AI_MEMORY_BACKUP_INTERVAL",
        "AI_MEMORY_ACTIVITY",
        "AI_MEMORY_ACTIVITY_ORIGINS",
        *_RUNTIME_HOT,
    ),
}
_APP_RESTART_KEYS = (
    "AI_MEMORY_HOST",
    "AI_MEMORY_PORT",
    "AI_MEMORY_TLS_CERT",
    "AI_MEMORY_TLS_KEY",
    "AI_MEMORY_LOG_DIR",
    "AI_MEMORY_ALLOWED_HOSTS",
    "AI_MEMORY_ALLOWED_ORIGINS",
)


def _restore_env(before: dict[str, str]) -> None:
    for key, value in before.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def _reload_ip_lists() -> None:
    allow = os.getenv("AI_MEMORY_IP_ALLOWLIST", "")
    deny = os.getenv("AI_MEMORY_IP_DENYLIST", "")
    rt.IP_ALLOWLIST = allow
    rt.IP_DENYLIST = deny
    filt = _http_guards.get("ip")
    if filt is not None:
        filt.replace(allow, deny)


def _reload_access() -> bool:
    """Push the saved admin token into the live gates. False means restart to install auth."""
    token = os.getenv("AI_MEMORY_ACCESS_TOKEN", "").strip()
    previous = os.getenv("AI_MEMORY_PREVIOUS_TOKEN", "").strip()
    if previous == token:
        previous = ""
    until = 0.0
    if previous:
        until = rt._previous_token_deadline(
            os.getenv("AI_MEMORY_PREVIOUS_TOKEN_UNTIL", ""), now=time.time()
        )
    rt.ACCESS_TOKEN = token
    rt.PREVIOUS_TOKEN = previous
    rt.PREVIOUS_TOKEN_UNTIL = until
    bearers = list(_http_guards.get("bearers") or [])
    if token and not bearers:
        return False
    deadline = until if previous else None
    for gate in bearers:
        gate.replace(token, previous, deadline)
    return True


def _apply_saved_gate(
    group: str, before: dict[str, str], restart_before: dict[str, str]
) -> tuple[bool, str | None]:
    from app import secret_store

    values = secret_store.export_selected()
    if values is None:
        _restore_env(before)
        return False, "配置没能应用到进程环境"
    for key in _LIVE_ENV_KEYS[group]:
        if key not in values:
            os.environ.pop(key, None)
    try:
        if group == "app":
            _reload_ip_lists()
        elif group == "alert":
            from app import metrics

            metrics.reload()
        elif group == "audit":
            rt.reload_audit_webhook()
        elif not _reload_access():
            return False, None
    except ValueError as exc:
        _restore_env(before)
        if group == "app":
            try:
                _reload_ip_lists()
            except ValueError:
                pass
        return False, str(exc)
    if group == "app":
        changed = any(
            restart_before.get(key, "") != os.getenv(key, "") for key in _APP_RESTART_KEYS
        )
        return (not changed), None
    return True, None


def apply_live_config(kind: str) -> tuple[bool, str | None]:
    """Apply one just-saved configuration kind without restarting.

    Returns (applied, error). Kinds this process cannot switch in place report
    False so the caller keeps telling the user a restart is needed. A cache
    swap is immediate; a queue swap only takes over consumption after the old
    queue drains.
    """
    from app import secret_store

    group = _LIVE_GROUPS.get(kind)
    if group is None or secret_store.overlay_disabled():
        return False, None
    keys = _LIVE_ENV_KEYS[group]
    before = {key: os.getenv(key, "") for key in keys}
    restart_before = (
        {key: os.getenv(key, "") for key in _APP_RESTART_KEYS} if group == "app" else {}
    )
    if not secret_store.overlay_process_environ():
        return False, "配置没能应用到进程环境"
    if group in {"app", "alert", "audit", "access"}:
        return _apply_saved_gate(group, before, restart_before)
    if group == "runtime":
        values = secret_store.export_selected()
        if values is None:
            return False, "配置没能应用到进程环境"
        for key in _RUNTIME_HOT:
            if key not in values:
                os.environ.pop(key, None)
        try:
            rt.reload_operator_switches()
        except RuntimeError as exc:
            for key, value in before.items():
                if value:
                    os.environ[key] = value
                else:
                    os.environ.pop(key, None)
            rt.reload_operator_switches()
            return False, str(exc)
        after = {key: os.getenv(key, "") for key in keys}
        cold_changed = any(
            before.get(key, "") != after.get(key, "") for key in keys if key not in _RUNTIME_HOT
        )
        if rt.ONNX_RERANK or rt.INJECTION_WRITE or rt.INJECTION_SEARCH:
            import threading

            from app import onnx_status

            threading.Thread(
                target=onnx_status.warmup_all,
                name="ai-memory-warmup-onnx",
                daemon=True,
            ).start()
        return (not cold_changed), None
    after = {key: os.getenv(key, "") for key in keys}
    if group == "small_llm":
        if after != before:
            rt.reload_operator_switches()
            from app import small_llm

            small_llm.reset_provider()
        return True, None
    if group == "rerank":
        if after != before:
            rt.reload_operator_switches()
            from app import local_rerank

            local_rerank.reset_service()
        return True, None
    if after == before:
        return True, None
    if group == "models":
        error = _reload_models()
        return error is None, error
    if group == "cache":
        _reload_embed_cache()
        return True, None
    if group == "parser":
        error = _reload_parser()
        if error:
            for key, value in before.items():
                if value:
                    os.environ[key] = value
                else:
                    os.environ.pop(key, None)
            return False, error
        return True, None
    _configure_distill_queue()
    _configure_doc_ingest_queue()
    _configure_graphiti_queue()
    return True, None


def _reload_parser() -> str | None:
    """Switch the in-memory parser. An invalid directory leaves the previous one."""
    from app import document_parser

    document_parser.ensure_registered()
    strategy = os.getenv("AI_MEMORY_DOC_PARSER", "").strip() or document_parser.DEFAULT_STRATEGY
    directory = os.getenv("AI_MEMORY_DOC_DIR", "").strip()
    raw_suffixes = os.getenv("AI_MEMORY_DOC_SUFFIXES", "").strip()
    if strategy not in document_parser.names():
        return "文档解析策略无效"
    if directory:
        try:
            document_parser.validate_doc_dir(directory)
        except document_parser.ParserError as exc:
            return str(exc)
    try:
        document_parser.normalize_suffixes(raw_suffixes)
    except document_parser.ParserError as exc:
        return str(exc)
    document_parser.set_active(strategy)
    if directory:
        document_parser.set_doc_dir(directory)
    else:
        document_parser.clear_doc_dir()
    document_parser.set_suffixes(raw_suffixes)
    from app import parser_schedule

    parser_schedule.wake()
    return None


def _coerce_vector(vector: Any) -> list[float]:
    return [float(value) for value in vector]


def _reembed_collection() -> None:
    """Replace every vector with the current embedding model. Ids and payloads stay."""
    if rt.QDRANT_CLIENT is None:
        rt.logger.error("reembed requires Qdrant")
        raise RuntimeError("reembed requires Qdrant")
    vectors_lib.require_dims(rt.QDRANT_CLIENT, rt.COLLECTION, rt.EMBED_DIMS)
    state_path = rt.ROOT / "data" / "reembed.json"
    done, reset = vectors_lib.load_reembed_done(
        state_path, model=rt.EMBED_MODEL, dims=rt.EMBED_DIMS
    )
    if reset:
        rt.logger.info(
            "reembed progress reset collection=%s model=%s dims=%s",
            rt.COLLECTION,
            rt.EMBED_MODEL,
            rt.EMBED_DIMS,
        )
    rows = [
        (str(point.id), rt._payload_text(point.payload or {})) for point in rt._scroll_collection()
    ]
    pending, skipped = vectors_lib.reembed_targets(rows, done)
    for point_id in skipped:
        rt.logger.info("reembed skip id=%s reason=empty", point_id)
        done.add(point_id)
    if skipped:
        vectors_lib.save_reembed_done(
            state_path, model=rt.EMBED_MODEL, dims=rt.EMBED_DIMS, done=done
        )
    rt.logger.info(
        "reembed start collection=%s model=%s dims=%s total=%s pending=%s done=%s",
        rt.COLLECTION,
        rt.EMBED_MODEL,
        rt.EMBED_DIMS,
        len(rows),
        len(pending),
        len(done),
    )
    updated = 0
    failed = 0

    def _write_reembed(point_id: str, vector: list[float], index: int) -> None:
        nonlocal updated, failed
        if len(vector) != rt.EMBED_DIMS:
            rt.logger.error(
                "reembed id=%s vector size is %s, AI_MEMORY_EMBED_DIMS is %s; stopping",
                point_id,
                len(vector),
                rt.EMBED_DIMS,
            )
            raise RuntimeError(
                f"reembed vector size is {len(vector)}, AI_MEMORY_EMBED_DIMS is {rt.EMBED_DIMS}"
            )
        try:
            rt.QDRANT_CLIENT.update_vectors(
                collection_name=rt.COLLECTION,
                points=[rt.models.PointVectors(id=point_id, vector=vector)],
                wait=True,
            )
        except Exception:
            failed += 1
            rt.logger.exception("reembed failed id=%s", point_id)
            return
        done.add(point_id)
        vectors_lib.save_reembed_done(
            state_path, model=rt.EMBED_MODEL, dims=rt.EMBED_DIMS, done=done
        )
        updated += 1
        rt.logger.info("reembed %s/%s id=%s", index, len(pending), point_id)

    for start in range(0, len(pending), 32):
        chunk = pending[start : start + 32]
        try:
            vectors = [
                _coerce_vector(vector)
                for vector in _embed_texts([text for _id, text in chunk], "update")
            ]
        except Exception:
            rt.logger.exception("reembed batch embed failed at %s", start)
            vectors = []
            for point_id, text in chunk:
                try:
                    vectors.append(_coerce_vector(_embed_text(text, "update")))
                except Exception:
                    failed += 1
                    vectors.append([])
                    rt.logger.exception("reembed failed id=%s", point_id)
        for offset, ((point_id, _text), vector) in enumerate(zip(chunk, vectors, strict=True)):
            if not vector:
                continue
            _write_reembed(point_id, vector, start + offset + 1)
    rt.logger.info(
        "reembed finished updated=%s skipped=%s failed=%s",
        updated,
        len(skipped),
        failed,
    )
    if failed:
        raise RuntimeError(f"reembed failed for {failed} points")


def _embed_config_path() -> Path:
    return rt.ROOT / "data" / "embed.json"


def _save_embed_config() -> None:
    path = _embed_config_path()
    vectors_lib.save_embed_config(path, model=rt.EMBED_MODEL, dims=rt.EMBED_DIMS)
    rt.logger.info("embed config set to %s/%s", rt.EMBED_MODEL, rt.EMBED_DIMS)


def _persist_embed_env() -> None:
    """Keep the model and width used for this reembed across later starts."""
    updates = {"AI_MEMORY_EMBED_MODEL": rt.EMBED_MODEL, "AI_MEMORY_EMBED_DIMS": str(rt.EMBED_DIMS)}
    env_config.set_env_file(rt.ROOT / ".env", updates)
    os.environ.update(updates)
    rt.logger.info("environment set to %s/%s", rt.EMBED_MODEL, rt.EMBED_DIMS)


def _ensure_embed_vectors() -> None:
    """Compare data/embed.json with AI_MEMORY_EMBED_MODEL and AI_MEMORY_EMBED_DIMS."""
    if rt.QDRANT_CLIENT is None:
        return
    listed = rt.QDRANT_CLIENT.get_collections()
    names = {item.name for item in listed.collections}
    if rt.COLLECTION not in names:
        return
    _ensure_payload_indexes()
    points = vectors_lib.point_count(rt.QDRANT_CLIENT.get_collection(rt.COLLECTION))
    stored_model, stored_dims = vectors_lib.load_embed_config(_embed_config_path())
    action = vectors_lib.embed_action(
        stored_model=stored_model,
        stored_dims=stored_dims,
        model=rt.EMBED_MODEL,
        dims=rt.EMBED_DIMS,
        points=points,
    )
    if action == "skip":
        rt.logger.info("embed config matches %s/%s", rt.EMBED_MODEL, rt.EMBED_DIMS)
        return
    if action == "reembed":
        rt.logger.info(
            "embed config is %s/%s, environment is %s/%s, points=%s; reembedding",
            stored_model,
            stored_dims,
            rt.EMBED_MODEL,
            rt.EMBED_DIMS,
            points,
        )
        _reembed_collection()
        _persist_embed_env()
    _save_embed_config()
