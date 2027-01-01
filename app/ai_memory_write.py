from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import consolidate as consolidate_lib
from app import embed_cache as embed_cache_lib
from app import policy, scope_field
from app.retrieval import cosine_similarity

_WRITE_TIMING: contextvars.ContextVar[_WriteTiming | None] = contextvars.ContextVar(
    "ai_memory_write_timing", default=None
)


@dataclass
class _WriteTiming:
    """Wall time of the hops memory_add waits on before it returns. Log only."""

    exact_ms: float = 0.0
    embed_ms: float = 0.0
    lock_ms: float = 0.0
    near_ms: float = 0.0
    upsert_ms: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, name: str, started: float) -> None:
        delta = (time.perf_counter() - started) * 1000.0
        with self.lock:
            setattr(self, name, getattr(self, name) + delta)

    def line(self) -> str:
        with self.lock:
            return (
                f"exact_ms={self.exact_ms:.1f} embed_ms={self.embed_ms:.1f} "
                f"lock_ms={self.lock_ms:.1f} near_ms={self.near_ms:.1f} "
                f"upsert_ms={self.upsert_ms:.1f}"
            )


def _timing_add(name: str, started: float) -> None:
    bucket = _WRITE_TIMING.get()
    if bucket is not None:
        bucket.add(name, started)


def _find_duplicate(user_ids: Sequence[str], text: str) -> dict[str, Any] | None:
    """Exact-text dedupe via md5 `hash` plus normalized `norm_hash`.

    Hidden (expired or superseded) points do not count, so a re-add can bring
    a fact back. Every user id of the project is checked, including the
    case-folded path scope.
    """
    if not rt.DEDUPE_ENABLED or rt.QDRANT_CLIENT is None or not user_ids:
        return None
    scroll_filter = rt.models.Filter(must=[rt._user_filter(user_ids), rt._text_match_filter(text)])
    try:
        points, _offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=16,
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        rt.logger.warning("dedupe lookup failed, storing anyway", exc_info=True)
        return None
    for point in points:
        payload = point.payload or {}
        if rt._is_hidden(payload):
            continue
        return {"id": str(point.id), "memory": rt._payload_text(payload), "event": "DEDUPED"}
    return None


def _promote_low_trust_restatement(point_id: str, tier: str) -> None:
    """A normal or high writer repeating the sentence lifts a low-trust hold.

    Confidence staging has no staging_reason of low_trust, so this leaves it
    for the existing second-episode and feedback paths. The same low writer
    repeating the sentence does not promote it.
    """
    if tier == "low" or not point_id or rt.QDRANT_CLIENT is None:
        return
    point = rt._load_point(point_id)
    if point is None:
        return
    payload = point.payload or {}
    if not policy.is_staged(payload):
        return
    if str(payload.get("staging_reason") or "") != policy.STAGING_LOW_TRUST:
        return
    try:
        rt.QDRANT_CLIENT.delete_payload(
            collection_name=rt.COLLECTION,
            keys=["staging", "staging_reason"],
            points=[point_id],
            wait=True,
        )
    except Exception:
        rt.logger.warning("low-trust promote failed for %s", point_id, exc_info=True)
        return
    text = rt._payload_text(payload)
    if text:
        rt.HYBRID_CACHE.upsert(scope_field.payload_scope(payload), point_id, text)
    rt._invalidate_brief_cache()


def _as_vector(value: Any) -> list[float] | None:
    if isinstance(value, dict):
        if len(value) != 1:
            return None
        value = next(iter(value.values()))
    if not isinstance(value, (list, tuple)) or not value:
        return None
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        return None


def near_matches(
    user_ids: Sequence[str],
    vector: Sequence[float],
    *,
    exclude_id: str = "",
    threshold: float | None = None,
    limit: int = 8,
) -> list[dict[str, Any]] | None:
    """Same-scope neighbors at or above the cosine threshold, in search order.

    Exact text is a separate check and does not need an embedding. Search scores
    are not trusted: cosine is recomputed from the stored vector. A missing
    vector does not match. Hidden points and `exclude_id` are omitted. None
    means the vector read failed; an empty list means nothing was close enough.
    This does not consult DEDUPE_ENABLED. The write path checks that itself.
    `limit` is the Qdrant neighbor count. Writes keep the default of 8.
    """
    floor = float(rt.DEDUPE_COSINE if threshold is None else threshold)
    try:
        neighbor_limit = max(1, min(int(limit), 64))
    except (TypeError, ValueError):
        neighbor_limit = 8
    if (
        floor <= 0.0
        or floor > 1.0
        or rt.QDRANT_CLIENT is None
        or not user_ids
        or not vector
        or not hasattr(rt.memory, "vector_store")
    ):
        return []
    filters: dict[str, Any] = (
        {"scope_id": user_ids[0]} if len(user_ids) == 1 else {"scope_id": {"in": list(user_ids)}}
    )
    try:
        raw = rt.memory.vector_store.search(
            "", list(vector), neighbor_limit, filters, with_vectors=True
        )
    except Exception:
        rt.logger.warning("near dedupe search failed", exc_info=True)
        return None
    rows = raw.get("results") if isinstance(raw, dict) else raw
    if not isinstance(rows, (list, tuple)):
        rows = []
    ready: list[tuple[str, Mapping[str, Any], Any]] = []
    missing: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            point_id = str(row.get("id") or "")
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else None
            stored = row.get("vector")
        else:
            point_id = str(getattr(row, "id", "") or "")
            payload = getattr(row, "payload", None)
            stored = getattr(row, "vector", None)
            if not isinstance(payload, dict):
                payload = None
        if not point_id or point_id == "None":
            continue
        if payload is not None and _as_vector(stored) is not None:
            ready.append((point_id, payload, stored))
        else:
            missing.append(point_id)
    if missing:
        if rt.QDRANT_CLIENT is None:
            return None
        try:
            points = rt.QDRANT_CLIENT.retrieve(
                collection_name=rt.COLLECTION,
                ids=missing,
                with_payload=True,
                with_vectors=True,
            )
        except Exception:
            rt.logger.warning("near dedupe retrieve failed, storing anyway", exc_info=True)
            return None
        for point in points:
            ready.append((str(point.id), point.payload or {}, getattr(point, "vector", None)))
    if not ready:
        return []
    query = _as_vector(vector)
    if query is None:
        return []
    found: list[dict[str, Any]] = []
    skipped = (exclude_id or "").strip()
    for point_id, payload, stored_vector in ready:
        if point_id == skipped or rt._is_hidden(payload):
            continue
        stored = _as_vector(stored_vector)
        if stored is None:
            continue
        score = cosine_similarity(query, stored)
        if score is None or score < floor:
            continue
        core = policy.is_core(payload)
        found.append(
            {
                "id": point_id,
                "memory": rt._payload_text(payload),
                "cosine": float(score),
                "updated_at": str(payload.get("updated_at") or ""),
                "project": str(payload.get("project") or ""),
                "core": core,
                "protected": policy.is_protected(payload),
                "source": str(payload.get("source") or ""),
                "category": str(payload.get("category") or ""),
                "slot": policy.core_slot_of(payload) if core else "",
            }
        )
    return found


def _find_near_duplicate(user_ids: Sequence[str], vector: Sequence[float]) -> dict[str, Any] | None:
    """Reuse a same-scope memory when its stored vector is close enough.

    Exact text is handled separately and does not need an embedding. This only
    runs after a vector exists. The last neighbor at the highest cosine wins,
    including a tie at the threshold.
    """
    threshold = float(rt.DEDUPE_COSINE)
    if not rt.DEDUPE_ENABLED or threshold <= 0.0 or threshold > 1.0:
        return None
    hits = near_matches(user_ids, vector, threshold=threshold)
    if not hits:
        return None
    best = hits[0]
    best_score = threshold
    for hit in hits:
        score = float(hit["cosine"])
        if score < best_score:
            continue
        best = hit
        best_score = score
    rt.logger.info("dedupe near id=%s cosine=%.3f", best["id"], best_score)
    return {"id": best["id"], "memory": best["memory"], "event": "DEDUPED"}


def _extends(new_text: str, old_text: str) -> bool:
    """True when folded new text strictly contains the folded old text."""
    new_norm = policy.norm_text(new_text)
    old_norm = policy.norm_text(old_text)
    if not old_norm or new_norm == old_norm:
        return False
    return old_norm in new_norm


def _hide_superseded(old_id: str, new_id: str, valid_at: datetime | None) -> tuple[str, str, str]:
    """Point the old memory at the new one and drop it from the keyword index."""
    invalid_at = datetime.now(UTC).isoformat()
    valid_to = valid_at.isoformat() if valid_at is not None else invalid_at
    rt.QDRANT_CLIENT.set_payload(
        collection_name=rt.COLLECTION,
        payload={
            "superseded_by": new_id,
            "invalid_at": invalid_at,
            "valid_to": valid_to,
        },
        points=[old_id],
        wait=True,
    )
    rt.HYBRID_CACHE.remove(old_id)
    return new_id, old_id, invalid_at


def _add_results(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in rt._result_list(payload):
        rows.append(
            {
                "id": item.get("id"),
                "memory": item.get("memory") or item.get("data") or "",
                "event": item.get("event") or "ADD",
            }
        )
    return rows


def _secret_fields(result: policy.ScreenResult) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "secret_policy": result.policy,
        "redacted": result.action == "redact",
        "redactions": list(result.redactions),
    }
    if result.redaction_counts:
        fields["redaction_counts"] = dict(result.redaction_counts)
    return fields


def _screen_stored(content: str, tool: str) -> tuple[policy.ScreenResult, dict[str, Any]]:
    result = rt.screen_secret(content, tool)
    return result, _secret_fields(result)


def _pointer_suffix(
    secret_fields: dict[str, Any], text: str, secret_ref: str | None
) -> tuple[str, str | None, bool]:
    """Handle the pointer for a text that already went through screening.

    Returns (suffix, error, missing). The suffix attaches whenever the text still
    carries a redaction marker, so passing an older mangled text back through
    memory_update repairs it too. The ref is where the value lives, so a secret
    inside it is refused: otherwise this field smuggles back what was removed.
    """
    if not policy.carries_redaction(text):
        return "", None, False
    ref = (secret_ref or "").strip()
    if not ref:
        secret_fields["pointer_required"] = True
        return "", None, True
    if policy.contains_secret(ref):
        return "", "secret_ref must point at the value, not contain it", False
    secret_fields["pointer"] = ref[: policy.POINTER_MAX_CHARS]
    return policy.pointer_note(ref), None, False


def _embed_cached(texts: list[str], cache: Any) -> list[list[float]]:
    """Reuse vectors from `cache`. Missing texts go through one embed call."""
    keys = [embed_cache_lib.cache_key(rt.EMBED_MODEL, rt.EMBED_DIMS, text) for text in texts]
    found: list[list[float] | None] = [cache.get(key) for key in keys]
    missing = [index for index, vector in enumerate(found) if not vector]
    if missing:
        fresh = _embed_new_items([texts[index] for index in missing])
        for index, vector in zip(missing, fresh, strict=True):
            cache.put(keys[index], vector)
            found[index] = vector
    return [vector or [] for vector in found]


def _embed_new_items(texts: list[str]) -> list[list[float]]:
    """Embed texts that still need a vector. Several texts share one request."""
    embedder = rt.memory.embedding_model
    if len(texts) == 1:
        return [list(embedder.embed(texts[0], "add"))]
    many = getattr(embedder, "embed_many", None)
    if not callable(many):
        return [list(embedder.embed(text, "add")) for text in texts]
    vectors = [list(vector) for vector in many(texts, "add")]
    if len(vectors) != len(texts):
        raise RuntimeError(
            f"embedding batch length mismatch: {len(vectors)} vectors for {len(texts)} texts"
        )
    return vectors


def _sync_added(user_id: str, scope: str, project: str | None, category: str, rows: list) -> None:
    for row in rows:
        memory_id = row.get("id")
        if not memory_id:
            continue
        rt.GRAPH.upsert(
            memory_id=str(memory_id),
            user_id=user_id,
            scope=scope,
            text=str(row.get("memory") or ""),
            category=category,
            project=project,
        )


def memory_add(
    text: str,
    project: str | None = None,
    category: str = "fact",
    source: str = "unknown",
    kind: str = consolidate_lib.KIND_EPISODE,
    split: bool = True,
    dedupe: bool = True,
    expiration_date: str | None = None,
    supersedes: str | None = None,
    valid_from: str | None = None,
    sensitivity: str = "normal",
    provenance_writer: str | None = None,
    provenance_method: str | None = None,
    provenance_confidence: float | None = None,
    provenance_ref: str | None = None,
    secret_ref: str | None = None,
    document_path: str | None = None,
    protected: bool = False,
    group: str | None = None,
    staged: bool = False,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Store one durable memory verbatim (no LLM rewrite on write).

    The text is upserted to Qdrant as-is. Background distill may later extract
    short facts from non-command episodes; that does not change this write path.

    project: git remote (`git@host:org/repo.git`, `https://host/org/repo`, or
    `host/org/repo`), SVN URL (`svn://host/repo`, `svn+ssh://host/repo`), a stable
    slug such as `ai-memory`, or — for memories already stored under a path — the
    absolute repository path. Omit it for global preferences.
    New memories should use a remote/SVN URL or a slug. A path still writes the old path scope.
    category: preference|decision|gotcha|command|fact|workflow, or auto to infer from text.
    source: short free-form origin label (max 64 chars).
    kind: `episode` (default) stores the raw text; `fact` marks an already-distilled
    one-line fact, which skips background distill and ranks higher for prose queries.
    split: when the text is a dash or star list of up to 24 items, store each item
    as its own memory. A numbered procedure (`1.` / `1)` / `1、`, 2–24 steps) stays
    one memory. `category=workflow` also stays whole. Longer dumps are stored whole.
    dedupe: skip an exact duplicate, and a same-scope neighbor at or above
    AI_MEMORY_DEDUPE_COSINE, and return the existing id instead. When that neighbor's
    normalized text is a strict subset of the new text, the new text is stored
    and the neighbor is superseded the same way as `supersedes`, so the extra
    words are not dropped. `ids` includes both newly stored ids and deduped ids.
    expiration_date: `YYYY-MM-DD`. The memory stays visible through that UTC date.
    supersedes: id of the memory this one replaces. That id disappears from search,
    brief, and list once its world-time ends. Requires a single memory (no multi-item split).
    valid_from: when this fact became true (`YYYY-MM-DD` or ISO). The replaced
    memory stays visible until that moment. Omit it to end the old one at write time.
    sensitivity: `normal` (default) or `private`. Private memories must name a
    project, stay out of brief, and are omitted from search unless
    include_private=true. Omit expiration_date and a private memory expires in
    90 UTC days. Distill, summary, and reflect do not read private text.
    provenance_*: optional writer/method/confidence/ref; bound to this scope automatically.
    A low-trust writer (builtin hook and untrusted, plus AI_MEMORY_TRUST_LOW) is stored
    with staging and staging_reason=low_trust, so brief and default search skip it.
    memory_absorb with provenance_writer=import unions that name into the low set
    for the write, then restores it, so a missing AI_MEMORY_TRUST_LOW still stages.
    Commands, documents, core slots, and daily summaries are not staged. A later
    exact re-add from a normal or high writer clears that low-trust hold. The same
    low writer repeating the sentence does not. Confidence staging is a separate
    hold and is not cleared here. Omit provenance_writer and the tier is
    AI_MEMORY_TRUST_DEFAULT (normal).
    secret_ref: where the real value lives (e.g. `1Password: prod-db`), used only when
    a credential was redacted. The memory then ends with `→ 真实值：<ref>` so it is not
    a dangling `[REDACTED:key]`. Omit it and the response carries
    pointer_required=true plus `pointer_missing` on the payload.
    Credentials follow AI_MEMORY_SECRET_POLICY: reject, redact, or store unchanged.
    protected: when true, the memory stays hot, is not distilled, and evolve will
    not supersede it.
    group: slug stored in the group scope only when project is omitted. A project
    write stays in that project. Bind the project with memory_group_bind so
    search reads project, then the group, then global.
    tags: optional labels (max 12, each at most 32 chars, stored lowercase).
    memory_search and memory_list accept `tags` and require every requested tag
    to be present (AND).
    """
    started = time.perf_counter()
    timing_token = _WRITE_TIMING.set(_WriteTiming())
    try:
        content = (text or "").strip()
        if not content:
            return rt._finish({"ok": False, "error": "text is empty"}, started, "memory_add")
        if len(content) > rt.MAX_ADD_CHARS:
            return rt._finish(
                {"ok": False, "error": f"text is too long (max {rt.MAX_ADD_CHARS} characters)"},
                started,
                "memory_add",
            )
        screened, secret_fields = _screen_stored(content, "memory_add")
        if screened.action == "reject":
            return rt._finish(
                {"ok": False, "error": "refusing to store secret-like content", **secret_fields},
                started,
                "memory_add",
            )
        content = screened.text
        suffix, pointer_error, pointer_missing = _pointer_suffix(secret_fields, content, secret_ref)
        if pointer_error:
            return rt._finish(
                {"ok": False, "error": pointer_error, **secret_fields},
                started,
                "memory_add",
            )
        try:
            expiration = policy.normalize_expiration_date(expiration_date)
        except ValueError as exc:
            return rt._finish({"ok": False, "error": str(exc)}, started, "memory_add")
        try:
            policy.normalize_confidence(provenance_confidence)
        except ValueError as exc:
            return rt._finish({"ok": False, "error": str(exc)}, started, "memory_add")
        replaced_id = (supersedes or "").strip() or None
        sensitivity_name = policy.parse_sensitivity(sensitivity)
        if sensitivity_name is None:
            return rt._finish(
                {"ok": False, "error": "sensitivity must be normal or private"},
                started,
                "memory_add",
            )
        valid_at, valid_error = policy.parse_valid_from(valid_from)
        if valid_error:
            return rt._finish({"ok": False, "error": valid_error}, started, "memory_add")
        wanted_tags, tags_error = rt._optional_tags(tags)
        if tags_error:
            return rt._finish({"ok": False, "error": tags_error}, started, "memory_add")

        user_id, project_clean, scope, ref, scope_error = rt._write_scope(project, group)
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_add")
        if sensitivity_name == "private" and scope != "project":
            return rt._finish(
                {"ok": False, "error": "private memories must belong to a project"},
                started,
                "memory_add",
            )
        if sensitivity_name == "private" and expiration is None:
            expiration = policy.private_expiration()
        scope_key = project_clean or "global"
        provenance = policy.provenance_fields(
            writer=provenance_writer,
            method=provenance_method or "typed",
            confidence=provenance_confidence,
            source_ref=provenance_ref,
            scope_key=scope_key,
        )
        trust = policy.trust_tier(
            provenance.get("provenance_writer"),
            high=rt.TRUST_HIGH,
            low=rt.trust_low_names(),
            default=rt.TRUST_DEFAULT,
        )
        raw_category = (category or "fact").strip().lower()
        if not policy.is_valid_category(raw_category):
            allowed = ", ".join(sorted(policy.CATEGORIES))
            return rt._finish(
                {"ok": False, "error": f"category must be one of: auto, {allowed}"},
                started,
                "memory_add",
            )
        resolved_category = rt._infer_category(content) if raw_category == "auto" else raw_category
        procedure = policy.is_numbered_procedure(content)
        if procedure and resolved_category == "fact":
            resolved_category = "workflow"
        if not split or resolved_category == "workflow" or procedure:
            items = [content]
        else:
            items = rt._split_memories(content)
        if suffix:
            # Only the items that actually lost a credential get the pointer.
            items = [policy.with_pointer(item, suffix) for item in items]
        item_detections: list[Any] | None = None
        if bool(getattr(rt, "INJECTION_WRITE", False)):
            from app import injection_guard

            try:
                item_detections = injection_guard.scan_write(items)
            except Exception:
                rt.logger.debug("injection write scan failed", exc_info=True)
                item_detections = None
        if replaced_id:
            if len(items) != 1:
                return rt._finish(
                    {
                        "ok": False,
                        "error": "supersedes requires a single memory; pass split=false",
                    },
                    started,
                    "memory_add",
                )
            if rt.QDRANT_CLIENT is None:
                return rt._finish(
                    {"ok": False, "error": "supersedes requires Qdrant"},
                    started,
                    "memory_add",
                )
            target = rt._load_point(replaced_id)
            if target is None:
                return rt._finish(
                    {"ok": False, "error": "supersedes target was not found"},
                    started,
                    "memory_add",
                )
            allowed_users = set(rt._dedupe_user_ids(user_id, ref))
            owner = scope_field.payload_scope(target.payload or {}, default="")
            if owner not in allowed_users:
                return rt._finish(
                    {"ok": False, "error": "supersedes target is outside this scope"},
                    started,
                    "memory_add",
                )

        added: list[dict[str, Any]] = []
        duplicates: list[dict[str, Any]] = []
        supersede_error = None
        pending_supersedes: list[tuple[str, str, str]] = []
        auto_links: list[tuple[str, str]] = []
        # Embed outside the write lock so a slow 429 retry cannot stall other writers.
        # Check for an exact duplicate first: a re-added sentence is common, and each
        # one used to burn a paid embedding request. `None` means "not embedded yet".
        dedupe_ids = rt._dedupe_user_ids(user_id, ref)
        prepared: list[tuple[str, list[float] | None]] = []
        pending_at: list[int] = []
        pending_texts: list[str] = []
        for item_text in items:
            exact_started = time.perf_counter()
            duplicate = _find_duplicate(dedupe_ids, item_text) if dedupe else None
            if dedupe:
                _timing_add("exact_ms", exact_started)
            if duplicate is not None:
                prepared.append((item_text, None))
                continue
            pending_at.append(len(prepared))
            pending_texts.append(item_text)
            prepared.append((item_text, None))
        if pending_texts:
            embed_started = time.perf_counter()
            try:
                if (source or "").strip() == "document":
                    vectors = _embed_cached(pending_texts, rt.DOC_EMBED_CACHE)
                else:
                    vectors = _embed_new_items(pending_texts)
            except Exception:
                _timing_add("embed_ms", embed_started)
                rt.logger.exception("embed failed before write lock")
                return rt._internal_error(started, "memory_add")
            _timing_add("embed_ms", embed_started)
            for index, vector in zip(pending_at, vectors, strict=True):
                prepared[index] = (prepared[index][0], vector)
        lock_started = time.perf_counter()
        acquired = rt._acquire_write_lock("memory_add")
        _timing_add("lock_ms", lock_started)
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_add",
            )
        try:
            for prepared_index, (item_text, vector) in enumerate(prepared):
                link_old: str | None = None
                if dedupe:
                    exact_started = time.perf_counter()
                    duplicate = _find_duplicate(dedupe_ids, item_text)
                    _timing_add("exact_ms", exact_started)
                    if duplicate is not None:
                        _promote_low_trust_restatement(str(duplicate["id"]), trust)
                        duplicates.append(duplicate)
                        continue
                    if vector is not None:
                        near_started = time.perf_counter()
                        near = _find_near_duplicate(dedupe_ids, vector)
                        _timing_add("near_ms", near_started)
                        if near is not None:
                            longer = _extends(item_text, str(near.get("memory") or ""))
                            if longer and replaced_id is None:
                                link_old = str(near["id"])
                            elif not longer:
                                duplicates.append(near)
                                continue
                if vector is None:
                    # Pre-checked as a duplicate but the original vanished while we
                    # waited for the lock. Rare path: embed here rather than skip.
                    embed_started = time.perf_counter()
                    try:
                        vector = rt.memory.embedding_model.embed(item_text, "add")
                    except Exception:
                        _timing_add("embed_ms", embed_started)
                        rt.logger.exception("embed failed after dedupe changed")
                        return rt._internal_error(started, "memory_add")
                    _timing_add("embed_ms", embed_started)
                doc_path = (document_path or "").strip().replace("\\", "/")[:512]
                metadata: dict[str, Any] = {
                    "scope": scope,
                    "project": None if scope == "group" else project_clean,
                    "category": resolved_category,
                    "source": (source or "unknown").strip()[:64],
                    "kind": (kind or consolidate_lib.KIND_EPISODE).strip(),
                    "storage_tier": policy.STORAGE_HOT,
                    "norm_hash": rt._text_digest(item_text),
                    **provenance,
                }
                if doc_path:
                    metadata["document_path"] = doc_path
                if replaced_id:
                    metadata["supersedes"] = replaced_id
                elif link_old:
                    metadata["supersedes"] = link_old
                if valid_at is not None:
                    metadata["valid_from"] = valid_at.isoformat()
                if sensitivity_name == "private":
                    metadata["sensitivity"] = "private"
                    if expiration:
                        metadata["expiration_date"] = expiration
                if pointer_missing:
                    metadata["pointer_missing"] = True
                if scope == "group" and project_clean:
                    metadata["group"] = project_clean
                if wanted_tags:
                    metadata["tags"] = wanted_tags
                if protected:
                    metadata["protected"] = True
                item_mark = (
                    item_detections[prepared_index]
                    if item_detections is not None and prepared_index < len(item_detections)
                    else None
                )
                if item_mark is not None:
                    metadata["injection_risk"] = item_mark.risk
                    metadata["injection_score"] = round(item_mark.score, 6)
                    if item_mark.model:
                        metadata["injection_model"] = item_mark.model
                if (
                    policy.stages_for_trust(
                        trust,
                        {
                            "category": resolved_category,
                            "source": metadata["source"],
                            "kind": metadata["kind"],
                            "data": item_text,
                        },
                    )
                    or staged
                ):
                    metadata["staging"] = True
                    metadata["staging_reason"] = (
                        "gap_cluster" if staged else policy.STAGING_LOW_TRUST
                    )
                upsert_started = time.perf_counter()
                result = rt.memory.add(
                    [{"role": "user", "content": item_text}],
                    user_id=user_id,
                    metadata={key: value for key, value in metadata.items() if value is not None},
                    expiration_date=expiration,
                    vector=vector,
                )
                _timing_add("upsert_ms", upsert_started)
                rows = _add_results(result)
                added.extend(rows)
                for row in rows:
                    new_id = row.get("id")
                    if not new_id:
                        continue
                    if item_mark is not None:
                        from app import injection_guard

                        injection_guard.record(
                            rt.BACKUP_HISTORY_DB,
                            memory_id=str(new_id),
                            stage="write",
                            detection=item_mark,
                        )
                    rt.HYBRID_CACHE.upsert(user_id, str(new_id), row["memory"])
                    if link_old:
                        auto_links.append((str(new_id), link_old))
            if replaced_id:
                survivor = next(
                    (row.get("id") for row in [*added, *duplicates] if row.get("id")),
                    None,
                )
                if survivor is None:
                    supersede_error = "nothing was stored, so the previous memory was left active"
                elif str(survivor) == replaced_id:
                    supersede_error = "refusing to mark a memory as superseded by itself"
                else:
                    try:
                        pending_supersedes.append(
                            _hide_superseded(replaced_id, str(survivor), valid_at)
                        )
                    except Exception:
                        rt.logger.exception("failed to mark %s superseded", replaced_id)
                        supersede_error = "stored the new memory but could not hide the old one"
            for new_id, old_id in auto_links:
                if new_id == old_id:
                    supersede_error = "refusing to mark a memory as superseded by itself"
                    continue
                try:
                    pending_supersedes.append(_hide_superseded(old_id, new_id, valid_at))
                except Exception:
                    rt.logger.exception("failed to mark %s superseded", old_id)
                    supersede_error = "stored the new memory but could not hide the old one"
                    break
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()

        for new_id, old_id, invalid_at in pending_supersedes:
            rt.GRAPH.supersede(new_id=new_id, old_id=old_id, invalid_at=invalid_at)
        _sync_added(user_id, scope, project_clean, resolved_category, added)
        origin = (source or "unknown").strip()[:64]
        stored_kind = (kind or consolidate_lib.KIND_EPISODE).strip()
        if (
            origin != "document"
            and origin != "user-decision"
            and sensitivity_name != "private"
            and resolved_category != "command"
            and stored_kind != consolidate_lib.KIND_FACT
        ):
            for row in added:
                if row.get("id") and not policy.looks_like_command(str(row.get("memory") or "")):
                    rt._enqueue_distill(user_id, str(row["id"]))

        ids = [row["id"] for row in [*added, *duplicates] if row.get("id")]
        rt.logger.info(
            "memory_add scope=%s category=%s items=%d added=%d deduped=%d pointer_missing=%s",
            scope,
            resolved_category,
            len(items),
            len(added),
            len(duplicates),
            pointer_missing,
        )
        from app import memory_audit

        memory_audit.remember(
            "add",
            [row.get("id") for row in added],
            tool="memory_add",
            scope=scope,
            project="" if scope == "group" else (project_clean or ""),
        )
        memory_audit.remember(
            "supersede",
            [old_id for _new_id, old_id, _invalid_at in pending_supersedes],
            tool="memory_add",
            scope=scope,
            project="" if scope == "group" else (project_clean or ""),
        )
        payload: dict[str, Any] = {
            "ok": True,
            "scope": scope,
            "project": None if scope == "group" else project_clean,
            "group": project_clean if scope == "group" else None,
            "project_kind": None if ref is None else ref.kind,
            "category": resolved_category,
            "count": len(added),
            "added": added,
            "deduped": duplicates,
            "ids": ids,
        }
        if expiration:
            payload["expiration_date"] = expiration
        if sensitivity_name == "private":
            payload["sensitivity"] = "private"
        if replaced_id:
            payload["supersedes"] = replaced_id
            payload["superseded"] = supersede_error is None
            if supersede_error:
                payload["supersede_error"] = supersede_error
        elif auto_links:
            if len(auto_links) == 1:
                payload["supersedes"] = auto_links[0][1]
            payload["superseded"] = supersede_error is None
            if supersede_error:
                payload["supersede_error"] = supersede_error
        payload.update(secret_fields)
        finished = rt._finish(payload, started, "memory_add")
        bucket = _WRITE_TIMING.get()
        if bucket is not None:
            rt.logger.info("memory_add timing %s", bucket.line())
        return finished
    except Exception:
        return rt._internal_error(started, "memory_add")
    finally:
        _WRITE_TIMING.reset(timing_token)


def memory_update(
    memory_id: str,
    text: str | None = None,
    category: str | None = None,
    expiration_date: str | None = None,
    clear_expiration: bool = False,
    secret_ref: str | None = None,
    embed_cache: str = "",
    protected: bool | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Change the text, category, expiration, protection, or tags of one memory.

    Pass only the fields that should change. category is a concrete label
    (not "auto") unless text is also provided, in which case "auto" re-infers.
    expiration_date is `YYYY-MM-DD`. clear_expiration removes the date.
    secret_ref works as in memory_add: after a redaction it is appended as
    `→ 真实值：<ref>`, and without it the response carries pointer_required=true.
    Rewriting the body also clears a stale `pointer_missing` flag when the new
    text no longer needs a pointer. Category, tags, expiration, and protection
    updates leave that flag alone.
    protected true pins the memory: it is marked hot, skipped by distill, and
    evolve will not supersede it. protected false clears the pin. Omit it to
    leave the flag alone.
    tags replaces the label list; pass an empty list to clear it. Omit it to
    leave the tags unchanged.
    """
    started = time.perf_counter()
    try:
        content = (text or "").strip()
        if not memory_id:
            return rt._finish(
                {"ok": False, "error": "memory_id is required"}, started, "memory_update"
            )
        if content and len(content) > rt.MAX_ADD_CHARS:
            return rt._finish(
                {"ok": False, "error": f"text is too long (max {rt.MAX_ADD_CHARS} characters)"},
                started,
                "memory_update",
            )
        secret_fields = {
            "secret_policy": rt.SECRET_POLICY,
            "redacted": False,
            "redactions": [],
        }
        pointer_missing = False
        if content:
            screened, secret_fields = _screen_stored(content, "memory_update")
            if screened.action == "reject":
                return rt._finish(
                    {
                        "ok": False,
                        "error": "refusing to store secret-like content",
                        **secret_fields,
                    },
                    started,
                    "memory_update",
                )
            content = screened.text
            suffix, pointer_error, pointer_missing = _pointer_suffix(
                secret_fields, content, secret_ref
            )
            if pointer_error:
                return rt._finish(
                    {"ok": False, "error": pointer_error, **secret_fields},
                    started,
                    "memory_update",
                )
            content = policy.with_pointer(content, suffix)
        if clear_expiration and expiration_date:
            return rt._finish(
                {
                    "ok": False,
                    "error": "pass either expiration_date or clear_expiration, not both",
                },
                started,
                "memory_update",
            )
        try:
            expiration = (
                None if clear_expiration else policy.normalize_expiration_date(expiration_date)
            )
        except ValueError as exc:
            return rt._finish({"ok": False, "error": str(exc)}, started, "memory_update")

        resolved_category = None
        if category and str(category).strip():
            raw_category = str(category).strip().lower()
            if raw_category == "auto":
                if not content:
                    return rt._finish(
                        {"ok": False, "error": "category auto requires text"},
                        started,
                        "memory_update",
                    )
                resolved_category = rt._infer_category(content)
            elif raw_category not in policy.CATEGORIES:
                allowed = ", ".join(sorted(policy.CATEGORIES))
                return rt._finish(
                    {"ok": False, "error": f"category must be one of: auto, {allowed}"},
                    started,
                    "memory_update",
                )
            else:
                resolved_category = raw_category

        if protected is not None and not isinstance(protected, bool):
            return rt._finish(
                {"ok": False, "error": "protected must be true or false"},
                started,
                "memory_update",
            )
        wanted_tags, tags_error = rt._optional_tags(tags)
        if tags_error:
            return rt._finish({"ok": False, "error": tags_error}, started, "memory_update")
        unchanged = (
            resolved_category is None
            and expiration is None
            and not clear_expiration
            and protected is None
            and tags is None
        )
        if not content and unchanged:
            return rt._finish(
                {"ok": False, "error": "pass text, category, expiration_date, protected, or tags"},
                started,
                "memory_update",
            )

        metadata: dict[str, Any] = {}
        if content:
            metadata["norm_hash"] = rt._text_digest(content)
        update_detection = None
        injection_checked = False
        if content and bool(getattr(rt, "INJECTION_WRITE", False)):
            from app import injection_guard

            try:
                update_detections = injection_guard.scan_write([content])
            except Exception:
                rt.logger.debug("injection update scan failed", exc_info=True)
                update_detections = None
            if update_detections is not None:
                injection_checked = True
                update_detection = update_detections[0] if update_detections else None
        if injection_checked:
            if update_detection is not None:
                metadata["injection_risk"] = update_detection.risk
                metadata["injection_score"] = round(update_detection.score, 6)
                if update_detection.model:
                    metadata["injection_model"] = update_detection.model
            else:
                metadata["injection_risk"] = ""
                metadata["injection_score"] = 0.0
                metadata["injection_model"] = ""
        if resolved_category:
            metadata["category"] = resolved_category
        if pointer_missing:
            metadata["pointer_missing"] = True
        if protected is True:
            metadata["protected"] = True
            metadata["storage_tier"] = policy.STORAGE_HOT
        elif protected is False:
            metadata["protected"] = False
        if tags is not None:
            metadata["tags"] = wanted_tags or []
        update_kwargs: dict[str, Any] = {"memory_id": memory_id}
        if content:
            update_kwargs["text"] = content
        if metadata:
            update_kwargs["metadata"] = metadata
        if clear_expiration:
            update_kwargs["expiration_date"] = None
        elif expiration:
            update_kwargs["expiration_date"] = expiration

        precomputed: list[float] | None = None
        if content:
            try:
                if embed_cache == "document":
                    precomputed = _embed_cached([content], rt.DOC_EMBED_CACHE)[0]
                else:
                    precomputed = list(rt.memory.embedding_model.embed(content, "update"))
            except Exception:
                rt.logger.exception("embed failed before write lock")
                return rt._internal_error(started, "memory_update")
            update_kwargs["vector"] = precomputed
        acquired = rt._acquire_write_lock("memory_update")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_update",
            )
        try:
            result = rt.memory.update(**update_kwargs)
            if content and not pointer_missing:
                _clear_pointer_missing(memory_id)
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()
        if content:
            rt.HYBRID_CACHE.touch(memory_id, content)
            _redistill_updated(memory_id)
            if update_detection is not None:
                from app import injection_guard

                injection_guard.record(
                    rt.BACKUP_HISTORY_DB,
                    memory_id=memory_id,
                    stage="write",
                    detection=update_detection,
                )
        elif protected is True:
            pinned = rt._load_point(memory_id)
            pinned_payload = pinned.payload or {} if pinned is not None else {}
            pinned_text = rt._payload_text(pinned_payload)
            if pinned_text:
                rt.HYBRID_CACHE.upsert(
                    scope_field.payload_scope(pinned_payload),
                    memory_id,
                    pinned_text,
                )
        rt.GRAPH.touch(
            memory_id=memory_id,
            text=content or None,
            category=resolved_category,
        )
        payload: dict[str, Any] = {"ok": True, "id": memory_id, "result": result, **secret_fields}
        if resolved_category:
            payload["category"] = resolved_category
        if clear_expiration:
            payload["expiration_date"] = None
        elif expiration:
            payload["expiration_date"] = expiration
        if protected is not None:
            payload["protected"] = protected
        if update_detection is not None:
            payload["injection_risk"] = update_detection.risk
            payload["injection_score"] = round(update_detection.score, 6)
        from app import memory_audit

        memory_audit.remember("update", [memory_id], tool="memory_update")
        return rt._finish(payload, started, "memory_update")
    except Exception:
        return rt._internal_error(started, "memory_update")


def _clear_pointer_missing(memory_id: str) -> None:
    """Drop a stale pointer_missing flag. store.update skips None, so delete the key."""
    if rt.QDRANT_CLIENT is None:
        return
    try:
        rt.QDRANT_CLIENT.delete_payload(
            collection_name=rt.COLLECTION,
            keys=["pointer_missing"],
            points=[memory_id],
            wait=True,
        )
    except Exception:
        rt.logger.warning("clear pointer_missing failed for %s", memory_id, exc_info=True)


def _redistill_updated(memory_id: str) -> None:
    """A rewritten episode is new text. Clear the distill stamp and queue it again."""
    from app.ai_memory_background import _is_distill_episode

    point = rt._load_point(memory_id)
    if point is None:
        return
    payload = dict(point.payload or {})
    payload.pop("distilled_on", None)
    if not _is_distill_episode(payload):
        return
    if rt.QDRANT_CLIENT is not None:
        try:
            rt.QDRANT_CLIENT.delete_payload(
                collection_name=rt.COLLECTION,
                keys=["distilled_on"],
                points=[memory_id],
                wait=True,
            )
        except Exception:
            rt.logger.debug("clear distilled_on failed for %s", memory_id, exc_info=True)
    user_id = scope_field.payload_scope(point.payload or {})
    rt._enqueue_distill(user_id, memory_id)


def memory_delete(memory_id: str) -> dict[str, Any]:
    """Delete one memory by id."""
    started = time.perf_counter()
    try:
        if not memory_id:
            return rt._finish(
                {"ok": False, "error": "memory_id is required"}, started, "memory_delete"
            )
        acquired = rt._acquire_write_lock("memory_delete")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_delete",
            )
        try:
            result = rt.memory.delete(memory_id=memory_id)
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()
        rt.HYBRID_CACHE.remove(memory_id)
        rt.GRAPH.delete(memory_id)
        from app import memory_audit

        memory_audit.remember("delete", [memory_id], tool="memory_delete")
        return rt._finish({"ok": True, "result": result}, started, "memory_delete")
    except Exception:
        return rt._internal_error(started, "memory_delete")


def memory_delete_scope(project: str) -> dict[str, Any]:
    """Delete every memory in one project, including core slots.

    An empty project resolves to global and is refused. One Qdrant failure
    stops the loop. A graph failure is logged and does not undo the delete.
    The embed cache and backup archives are left untouched.
    """
    started = time.perf_counter()
    try:
        ref, error = policy.resolve_project(project)
        if error:
            return rt._finish(
                {"ok": False, "error": error, "count": 0},
                started,
                "memory_delete_scope",
            )
        if ref is None:
            return rt._finish(
                {"ok": False, "error": "cannot delete global", "count": 0},
                started,
                "memory_delete_scope",
            )
        if rt.QDRANT_CLIENT is None or rt.memory is None:
            return rt._finish(
                {"ok": False, "error": "delete requires Qdrant", "count": 0},
                started,
                "memory_delete_scope",
            )
        user_ids = rt._dedupe_user_ids(policy.project_user_id(ref.key), ref)
        acquired = rt._acquire_write_lock("memory_delete_scope")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly", "count": 0},
                started,
                "memory_delete_scope",
            )
        deleted = 0
        removed: list[str] = []
        failed = False
        try:
            seen: set[str] = set()
            point_ids: list[str] = []
            for user_id in user_ids:
                for point in rt._scroll_user(user_id):
                    point_id = str(point.id or "")
                    if not point_id or point_id in seen:
                        continue
                    seen.add(point_id)
                    point_ids.append(point_id)
            for point_id in point_ids:
                try:
                    rt.memory.delete(memory_id=point_id)
                except Exception:
                    rt.logger.exception("delete scope failed id=%s", point_id)
                    failed = True
                    break
                rt.HYBRID_CACHE.remove(point_id)
                removed.append(point_id)
                deleted += 1
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()
        for point_id in removed:
            try:
                rt.GRAPH.delete(point_id)
            except Exception:
                rt.logger.exception("delete scope graph failed id=%s", point_id)
        if rt._DISTILL_QUEUE.name == "memory":
            rt._DISTILL_QUEUE.discard(removed)
        body: dict[str, Any] = {
            "ok": not failed,
            "count": deleted,
            "project": ref.label,
        }
        if failed:
            body["error"] = "delete failed"
        from app import memory_audit

        memory_audit.remember(
            "delete",
            removed,
            tool="memory_delete_scope",
            scope="project",
            project=ref.label,
        )
        return rt._finish(body, started, "memory_delete_scope")
    except Exception:
        return rt._internal_error(started, "memory_delete_scope")


def memory_migrate_project(source: str, target: str) -> dict[str, Any]:
    """Move every memory in one project scope onto another project id.

    Use this once when rebinding a repository from its old absolute-path scope
    to a git remote, SVN URL, or a stable slug. source and target use the same project
    syntax as memory_add. Matching text already stored on the target is deleted
    from the source instead of copied. Vectors are not recomputed.

    Call this only when the user explicitly asks to rebind a repository.
    """
    started = time.perf_counter()
    try:
        source_ref, source_error = policy.resolve_project(source)
        target_ref, target_error = policy.resolve_project(target)
        if source_error or source_ref is None:
            return rt._finish(
                {"ok": False, "error": source_error or "source project is required"},
                started,
                "memory_migrate_project",
            )
        if target_error or target_ref is None:
            return rt._finish(
                {"ok": False, "error": target_error or "target project is required"},
                started,
                "memory_migrate_project",
            )
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "migration requires Qdrant"},
                started,
                "memory_migrate_project",
            )
        source_ids = rt._dedupe_user_ids(policy.project_user_id(source_ref.key), source_ref)
        target_id = policy.project_user_id(target_ref.key)
        if source_ids == [target_id]:
            return rt._finish(
                {
                    "ok": True,
                    "moved": 0,
                    "folded": 0,
                    "source": source_ref.label,
                    "target": target_ref.label,
                    "note": "source and target are the same scope",
                },
                started,
                "memory_migrate_project",
            )

        acquired = rt._acquire_write_lock("memory_migrate_project")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_migrate_project",
            )
        moved = 0
        folded = 0
        failed = 0
        graph_deletes: list[str] = []
        graph_moves: list[str] = []
        try:
            known: set[str] = set()
            for point in rt._scroll_user(target_id):
                payload = point.payload or {}
                # Hidden / superseded target copies must not fold away an active source.
                if rt._is_hidden(payload):
                    continue
                identity = rt._payload_identity(payload)
                if identity:
                    known.add(identity)
            seen_source: set[str] = set()
            for source_id in source_ids:
                if source_id == target_id:
                    continue
                for point in rt._scroll_user(source_id):
                    point_id = point.id
                    if str(point_id) in seen_source:
                        continue
                    seen_source.add(str(point_id))
                    payload = point.payload or {}
                    identity = rt._payload_identity(payload)
                    if identity and identity in known:
                        try:
                            rt.memory.delete(memory_id=str(point_id))
                            rt.HYBRID_CACHE.remove(str(point_id))
                            graph_deletes.append(str(point_id))
                            folded += 1
                        except Exception:
                            rt.logger.exception("migrate fold failed for %s", point_id)
                            failed += 1
                        continue
                    try:
                        rt.QDRANT_CLIENT.set_payload(
                            collection_name=rt.COLLECTION,
                            payload={
                                "scope_id": target_id,
                                "project": target_ref.label,
                                "scope": "project",
                                "migrated_from": source_id,
                            },
                            points=[point_id],
                            wait=True,
                        )
                        rt.QDRANT_CLIENT.delete_payload(
                            collection_name=rt.COLLECTION,
                            keys=["user_id"],
                            points=[point_id],
                            wait=True,
                        )
                    except Exception:
                        rt.logger.exception("migrate move failed for %s", point_id)
                        failed += 1
                        continue
                    moved += 1
                    if identity:
                        known.add(identity)
                    graph_moves.append(str(point_id))
            rt.HYBRID_CACHE.invalidate()
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()

        for memory_id in graph_deletes:
            rt.GRAPH.delete(memory_id)
        for memory_id in graph_moves:
            rt.GRAPH.retarget(memory_id=memory_id, user_id=target_id, project=target_ref.label)

        payload = {
            "ok": failed == 0,
            "moved": moved,
            "folded": folded,
            "failed": failed,
            "source": source_ref.label,
            "source_kind": source_ref.kind,
            "target": target_ref.label,
            "target_kind": target_ref.kind,
        }
        if failed:
            payload["error"] = f"{failed} point(s) could not be moved"
        return rt._finish(payload, started, "memory_migrate_project")
    except Exception:
        return rt._internal_error(started, "memory_migrate_project")


def _retire_core(memory_id: str, *, superseded_by: str | None) -> str:
    """Hide one core point and keep its text so it can be restored."""
    invalid_at = datetime.now(UTC).isoformat()
    payload: dict[str, Any] = {"invalid_at": invalid_at}
    if superseded_by:
        payload["superseded_by"] = superseded_by
    if rt.QDRANT_CLIENT is None:
        raise RuntimeError("core history requires qdrant")
    rt.QDRANT_CLIENT.set_payload(
        collection_name=rt.COLLECTION,
        payload=payload,
        points=[memory_id],
        wait=True,
    )
    rt.HYBRID_CACHE.remove(memory_id)
    return invalid_at


def _activate_core(memory_id: str, user_id: str, text: str) -> None:
    if rt.QDRANT_CLIENT is None:
        raise RuntimeError("core history requires qdrant")
    rt.QDRANT_CLIENT.delete_payload(
        collection_name=rt.COLLECTION,
        keys=["superseded_by", "invalid_at"],
        points=[memory_id],
        wait=True,
    )
    rt.QDRANT_CLIENT.set_payload(
        collection_name=rt.COLLECTION,
        payload={"updated_at": datetime.now(UTC).isoformat(), "core": True},
        points=[memory_id],
        wait=True,
    )
    rt.HYBRID_CACHE.upsert(user_id, memory_id, text)


def _replace_core(
    user_id: str,
    text: str,
    metadata: dict[str, Any],
    *,
    vector: list[float] | None = None,
) -> tuple[str, str, str | None, str | None]:
    """Write a new core version. Return action, id, retired id, invalid_at.

    The previous point stays in Qdrant with invalid_at set. An identical text
    is left in place. Pass a precomputed `vector` when the caller already
    embedded outside the write lock. Only the same slot is replaced.
    """
    existing = _find_core(user_id, policy.core_slot_of(metadata))
    if existing is not None and rt._text_digest(
        rt._payload_text(existing.payload or {})
    ) == rt._text_digest(text):
        return "same", str(existing.id), None, None
    if existing is not None and rt.QDRANT_CLIENT is None:
        memory_id = str(existing.id)
        rt.memory.update(memory_id=memory_id, text=text, metadata=metadata, vector=vector)
        rt.HYBRID_CACHE.touch(memory_id, text)
        return "inplace", memory_id, None, None
    write_meta = dict(metadata)
    write_meta.setdefault("storage_tier", policy.STORAGE_HOT)
    if existing is not None:
        write_meta["supersedes"] = str(existing.id)
    result = rt.memory.add(
        [{"role": "user", "content": text}],
        user_id=user_id,
        metadata=write_meta,
        vector=vector,
    )
    memory_id = next((str(row["id"]) for row in _add_results(result) if row.get("id")), "")
    if memory_id:
        rt.HYBRID_CACHE.upsert(user_id, memory_id, text)
    if not memory_id or existing is None or memory_id == str(existing.id):
        return "created", memory_id, None, None
    invalid_at = _retire_core(str(existing.id), superseded_by=memory_id)
    return "replaced", memory_id, str(existing.id), invalid_at


def _sync_core_graph(
    user_id: str,
    scope: str,
    project: str | None,
    text: str,
    action: str,
    memory_id: str,
    retired_id: str | None,
    invalid_at: str | None,
    category: str = "preference",
) -> None:
    if action in {"created", "replaced"} and memory_id:
        rt.GRAPH.upsert(
            memory_id=memory_id,
            user_id=user_id,
            scope=scope,
            text=text,
            category=category,
            project=project,
            core=True,
        )
    elif action == "inplace" and memory_id:
        rt.GRAPH.touch(memory_id=memory_id, text=text, category=category, core=True)
    if action == "replaced" and retired_id and invalid_at:
        rt.GRAPH.supersede(new_id=memory_id, old_id=retired_id, invalid_at=invalid_at)
    if action == "cleared" and retired_id:
        rt.GRAPH.upsert(
            memory_id=retired_id,
            user_id=user_id,
            scope=scope,
            text=text,
            category=category,
            project=project,
            core=True,
            invalid_at=invalid_at,
        )


def _apply_core(
    user_id: str,
    scope: str,
    project: str | None,
    text: str,
    *,
    vector: list[float] | None = None,
) -> tuple[str, str, str | None, str | None]:
    metadata = {
        "scope": scope,
        "project": project,
        "category": "preference",
        "source": "core",
        "core": True,
        "core_slot": "who",
        "kind": consolidate_lib.KIND_EPISODE,
        "norm_hash": rt._text_digest(text),
        "canonical_key": policy.canonical_key(user_id, text),
    }
    metadata = {key: value for key, value in metadata.items() if value is not None}
    result = _replace_core(user_id, text, metadata, vector=vector)
    rt._invalidate_brief_cache()
    return result


def _core_limits() -> dict[str, int]:
    return {name: policy.core_slot_limit(name, rt.CORE_MAX_CHARS) for name in policy.CORE_SLOTS}


def _core_slots(user_id: str, scope: str) -> dict[str, dict[str, Any] | None]:
    slots: dict[str, dict[str, Any] | None] = {}
    for name in policy.CORE_SLOTS:
        point = _find_core(user_id, name)
        if point is None:
            slots[name] = None
            continue
        slots[name] = rt._payload_item(str(point.id), None, point.payload or {}, scope)
    return slots


def memory_core_get(project: str | None = None) -> dict[str, Any]:
    """Read the pinned core slots for global or one project.

    `core` is the `who` slot, kept for older callers. `slots` also has `where`
    and `task`. Omit project for the global block.
    """
    started = time.perf_counter()
    try:
        user_id, label, scope, _ref, error = rt._write_scope(project)
        if error:
            return rt._finish({"ok": False, "error": error}, started, "memory_core_get")
        slots = _core_slots(user_id, scope)
        return rt._finish(
            {
                "ok": True,
                "scope": scope,
                "project": label,
                "core": slots["who"],
                "slots": slots,
                "limits": _core_limits(),
            },
            started,
            "memory_core_get",
        )
    except Exception:
        return rt._internal_error(started, "memory_core_get")


def memory_core_set(
    text: str,
    project: str | None = None,
    category: str = "preference",
    slot: str = "who",
    secret_ref: str | None = None,
) -> dict[str, Any]:
    """Replace one core slot for global or one project.

    Slots are `who` (identity, half the budget), `where` (environment), and
    `task` (current work). Each has its own cap, so writing `task` does not
    rewrite the others. Omit slot to keep the old single-block call, which
    writes `who`. Pass an empty string to clear that slot only. The previous
    text stays in the store with invalid_at set; memory_core_history lists it
    and memory_core_restore brings it back. memory_brief returns every active
    slot separately from the ranked list. A redacted slot leans on secret_ref
    the same way memory_add does, because core text is injected on every brief.
    """
    started = time.perf_counter()
    try:
        chosen = policy.parse_core_slot(slot)
        if chosen is None:
            return rt._finish(
                {"ok": False, "error": "slot must be who, where, or task"},
                started,
                "memory_core_set",
            )
        content = (text or "").strip()
        limit = policy.core_slot_limit(chosen, rt.CORE_MAX_CHARS)
        if len(content) > limit:
            return rt._finish(
                {
                    "ok": False,
                    "error": (
                        f"core slot {chosen} is too long (max {limit} characters); "
                        "shorten this slot only"
                    ),
                    "slot": chosen,
                    "limit": limit,
                },
                started,
                "memory_core_set",
            )
        secret_fields = {
            "secret_policy": rt.SECRET_POLICY,
            "redacted": False,
            "redactions": [],
        }
        pointer_missing = False
        if content:
            screened, secret_fields = _screen_stored(content, "memory_core_set")
            if screened.action == "reject":
                return rt._finish(
                    {
                        "ok": False,
                        "error": "refusing to store secret-like content",
                        **secret_fields,
                    },
                    started,
                    "memory_core_set",
                )
            content = screened.text
            suffix, pointer_error, pointer_missing = _pointer_suffix(
                secret_fields, content, secret_ref
            )
            if pointer_error:
                return rt._finish(
                    {"ok": False, "error": pointer_error, **secret_fields},
                    started,
                    "memory_core_set",
                )
            content = policy.with_pointer(content, suffix)
            if len(content) > limit:
                return rt._finish(
                    {
                        "ok": False,
                        "error": (
                            f"core slot {chosen} is too long after adding secret_ref "
                            f"(max {limit} characters)"
                        ),
                        "slot": chosen,
                        "limit": limit,
                        **secret_fields,
                    },
                    started,
                    "memory_core_set",
                )
        raw_category = (category or "preference").strip().lower()
        if raw_category not in policy.CATEGORIES or raw_category == "summary":
            return rt._finish(
                {"ok": False, "error": "category is not valid for core memory"},
                started,
                "memory_core_set",
            )
        user_id, label, scope, _ref, error = rt._write_scope(project)
        if error:
            return rt._finish({"ok": False, "error": error}, started, "memory_core_set")
        vector: list[float] | None = None
        if content:
            try:
                vector = rt.memory.embedding_model.embed(content, "add")
            except Exception:
                rt.logger.exception("embed failed before core_set lock")
                return rt._internal_error(started, "memory_core_set")
        acquired = rt._acquire_write_lock("memory_core_set")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_core_set",
            )
        action = "same"
        memory_id = ""
        retired_id: str | None = None
        invalid_at: str | None = None
        previous_text = ""
        try:
            existing = _find_core(user_id, chosen)
            if not content:
                if existing is None:
                    action = "cleared"
                elif rt.QDRANT_CLIENT is None:
                    retired_id = str(existing.id)
                    rt.memory.delete(memory_id=retired_id)
                    rt.HYBRID_CACHE.remove(retired_id)
                    action = "deleted"
                else:
                    retired_id = str(existing.id)
                    previous_text = rt._payload_text(existing.payload or {})
                    invalid_at = _retire_core(retired_id, superseded_by=None)
                    action = "cleared"
            else:
                metadata = {
                    "scope": scope,
                    "project": label,
                    "category": raw_category,
                    "source": "core",
                    "core": True,
                    "core_slot": chosen,
                    "norm_hash": rt._text_digest(content),
                    "canonical_key": policy.canonical_key(user_id, content),
                }
                if pointer_missing:
                    metadata["pointer_missing"] = True
                metadata = {key: value for key, value in metadata.items() if value is not None}
                action, memory_id, retired_id, invalid_at = _replace_core(
                    user_id, content, metadata, vector=vector
                )
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()
        if action == "deleted" and retired_id:
            rt.GRAPH.delete(retired_id)
        elif action == "cleared":
            _sync_core_graph(
                user_id,
                scope,
                label,
                previous_text,
                action,
                "",
                retired_id,
                invalid_at,
                raw_category,
            )
        elif action != "same":
            _sync_core_graph(
                user_id,
                scope,
                label,
                content,
                action,
                memory_id,
                retired_id,
                invalid_at,
                raw_category,
            )
        if not content:
            payload = {
                "ok": True,
                "scope": scope,
                "project": label,
                "cleared": True,
                "action": action,
                "slot": chosen,
                **secret_fields,
            }
            if retired_id:
                payload["id"] = retired_id
            return rt._finish(payload, started, "memory_core_set")
        payload = {
            "ok": True,
            "id": memory_id,
            "scope": scope,
            "project": label,
            "category": raw_category,
            "chars": len(content),
            "action": action,
            "slot": chosen,
            "limit": limit,
            **secret_fields,
        }
        if retired_id:
            payload["retired_id"] = retired_id
        return rt._finish(payload, started, "memory_core_set")
    except Exception:
        return rt._internal_error(started, "memory_core_set")


def _scroll_cores(user_id: str) -> list[Any]:
    if rt.QDRANT_CLIENT is None:
        return []
    scroll_filter = rt.models.Filter(
        must=[
            scope_field.condition(user_id),
            rt.models.FieldCondition(key="core", match=rt.models.MatchValue(value=True)),
        ]
    )
    rows: list[Any] = []
    offset = None
    while True:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=128,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        rows.extend(points)
        if offset is None:
            return rows


def _core_stamp(payload: Mapping[str, Any]) -> str:
    return str(payload.get("updated_at") or payload.get("created_at") or "")


def _find_core(user_id: str, slot: str = "who") -> Any | None:
    """Active core point for one slot. Points written before slots count as `who`."""
    wanted = policy.parse_core_slot(slot) or "who"
    if rt.QDRANT_CLIENT is None:
        return None
    try:
        points = _scroll_cores(user_id)
    except Exception:
        rt.logger.warning("core lookup failed", exc_info=True)
        return None
    chosen = None
    stamp = ""
    for point in points:
        payload = point.payload or {}
        if rt._is_hidden(payload) or not policy.is_core(payload):
            continue
        if policy.core_slot_of(payload) != wanted:
            continue
        current = _core_stamp(payload)
        if chosen is None or current >= stamp:
            chosen = point
            stamp = current
    return chosen


def memory_core_history(project: str | None = None, limit: int = 20) -> dict[str, Any]:
    """List core versions for one scope, including ones that were replaced or cleared."""
    started = time.perf_counter()
    try:
        count = rt._bounded_int(limit, default=20, minimum=1, maximum=50)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 50"},
                started,
                "memory_core_history",
            )
        user_id, label, scope, _ref, error = rt._write_scope(project)
        if error:
            return rt._finish({"ok": False, "error": error}, started, "memory_core_history")
        items: list[dict[str, Any]] = []
        for point in _scroll_cores(user_id):
            payload = point.payload or {}
            if not policy.is_core(payload):
                continue
            item = rt._payload_item(str(point.id), None, payload, scope)
            item["active"] = not rt._is_hidden(payload)
            items.append(item)
        items.sort(key=_core_stamp, reverse=True)
        results = items[:count]
        return rt._finish(
            {
                "ok": True,
                "scope": scope,
                "project": label,
                "count": len(results),
                "results": results,
            },
            started,
            "memory_core_history",
        )
    except Exception:
        return rt._internal_error(started, "memory_core_history")


def memory_core_restore(memory_id: str, project: str | None = None) -> dict[str, Any]:
    """Make a previous core version active again.

    The version that is active now is hidden with invalid_at, the same way
    memory_core_set hides the text it replaces. Search and brief then return
    the restored text.
    """
    started = time.perf_counter()
    try:
        wanted = (memory_id or "").strip()
        if not wanted:
            return rt._finish(
                {"ok": False, "error": "memory_id is required"},
                started,
                "memory_core_restore",
            )
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "core restore requires Qdrant"},
                started,
                "memory_core_restore",
            )
        user_id, label, scope, _ref, error = rt._write_scope(project)
        if error:
            return rt._finish({"ok": False, "error": error}, started, "memory_core_restore")
        point = rt._load_point(wanted)
        if point is None:
            return rt._finish(
                {"ok": False, "error": "memory not found"}, started, "memory_core_restore"
            )
        payload = point.payload or {}
        if not policy.is_core(payload):
            return rt._finish(
                {"ok": False, "error": "not a core memory"}, started, "memory_core_restore"
            )
        if scope_field.payload_scope(payload, default="") != user_id:
            return rt._finish(
                {"ok": False, "error": "core memory belongs to another scope"},
                started,
                "memory_core_restore",
            )
        text = rt._payload_text(payload)
        if not rt._is_hidden(payload):
            return rt._finish(
                {
                    "ok": True,
                    "id": wanted,
                    "scope": scope,
                    "project": label,
                    "action": "current",
                },
                started,
                "memory_core_restore",
            )
        acquired = rt._acquire_write_lock("memory_core_restore")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_core_restore",
            )
        retired_id: str | None = None
        invalid_at: str | None = None
        try:
            current = _find_core(user_id, policy.core_slot_of(payload))
            if current is not None and str(current.id) != wanted:
                retired_id = str(current.id)
                invalid_at = _retire_core(retired_id, superseded_by=wanted)
            _activate_core(wanted, user_id, text)
        finally:
            rt.WRITE_LOCK.release()
        rt._invalidate_brief_cache()
        category = str(payload.get("category") or "preference")
        _sync_core_graph(
            user_id,
            scope,
            label,
            text,
            "created",
            wanted,
            None,
            None,
            category,
        )
        if retired_id and invalid_at:
            rt.GRAPH.supersede(new_id=wanted, old_id=retired_id, invalid_at=invalid_at)
        return rt._finish(
            {
                "ok": True,
                "id": wanted,
                "retired_id": retired_id,
                "scope": scope,
                "project": label,
                "action": "restored",
            },
            started,
            "memory_core_restore",
        )
    except Exception:
        return rt._internal_error(started, "memory_core_restore")
