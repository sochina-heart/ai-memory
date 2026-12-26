from __future__ import annotations

import contextvars
import json
import math
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import consolidate as consolidate_lib
from app import gap_log, policy
from app.ai_memory_write import _as_vector
from app.retrieval import cosine_similarity, mmr_select

_MISSING_UPDATED = datetime.min.replace(tzinfo=UTC)
_ENTITY_MEMORY_CAP = 5
_TIMELINE_SCAN = 2000
_TIMELINE_EXCERPT = 160
_GRAPH_SEED_CAP = 12
_ENTITY_RRF_CAP = 8
_ENTITY_HOPS = 2
_SEARCH_TIMING: contextvars.ContextVar[_SearchTiming | None] = contextvars.ContextVar(
    "ai_memory_search_timing", default=None
)
_DEFER_FINISH: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ai_memory_search_defer_finish", default=False
)


@dataclass
class _SearchTiming:
    """Wall time of the vector hops inside one memory_search. Log only."""

    embed_ms: float = 0.0
    query_ms: float = 0.0
    payload_ms: float = 0.0
    stamp_ms: float = 0.0
    rerank_ms: float = 0.0
    inject_ms: float = 0.0
    rewrite_ms: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, name: str, started: float) -> None:
        delta = (time.perf_counter() - started) * 1000.0
        with self.lock:
            setattr(self, name, getattr(self, name) + delta)

    def line(self) -> str:
        with self.lock:
            return (
                f"embed_ms={self.embed_ms:.1f} query_ms={self.query_ms:.1f} "
                f"payload_ms={self.payload_ms:.1f} stamp_ms={self.stamp_ms:.1f} "
                f"rerank_ms={self.rerank_ms:.1f} inject_ms={self.inject_ms:.1f} "
                f"rewrite_ms={self.rewrite_ms:.1f}"
            )


def _timing_add(name: str, started: float) -> None:
    bucket = _SEARCH_TIMING.get()
    if bucket is not None:
        bucket.add(name, started)


def _screen_gap_query(text: str) -> tuple[str, bool]:
    """Store a searched query only after the write-path secret screen."""
    result = rt.screen_secret(text, "memory_search")
    if result.action == "reject":
        return "", True
    return result.text, result.action == "redact"


def _finish_search(
    payload: dict[str, Any],
    started: float,
    label: str,
    scopes: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Log an empty or weak search, then the activity row. The log cannot fail the call."""
    if _DEFER_FINISH.get():
        payload["_finish_meta"] = {
            "started": started,
            "label": label,
            "scopes": tuple(scopes),
            "timing": _SEARCH_TIMING.get(),
        }
        return payload
    project = payload.get("project")
    if rt.QUIET_READ.get():
        return _measured_search(payload, started, label)
    try:
        gap_log.observe(
            rt.BACKUP_HISTORY_DB,
            payload,
            tool="memory_search",
            scopes=scopes,
            project=project if isinstance(project, str) else None,
            rules=gap_log.Rules(rt.GAP_COSINE_MIN, rt.GAP_RRF_MIN),
            keep_days=rt.GAP_KEEP_DAYS,
            screen=_screen_gap_query,
        )
    except Exception:
        rt.logger.debug("search gap log failed", exc_info=True)
    return _measured_search(payload, started, label)


def _measured_search(payload: dict[str, Any], started: float, label: str) -> dict[str, Any]:
    finished = rt._finish(payload, started, label)
    bucket = _SEARCH_TIMING.get()
    if bucket is not None:
        rt.logger.info("%s timing %s", label, bucket.line())
    try:
        from app import metrics

        elapsed = finished.get("elapsed_ms")
        metrics.record_search(
            float(elapsed) if isinstance(elapsed, (int, float)) else 0.0,
            note=str(finished.get("note") or ""),
            ok=bool(finished.get("ok")),
        )
    except Exception:
        rt.logger.debug("search metrics failed", exc_info=True)
    return finished


def _memory_text(item: Mapping[str, Any]) -> str:
    text = item.get("memory")
    return text if isinstance(text, str) else ""


def _fit_text_budget(
    items: Sequence[dict[str, Any]], max_tokens: int
) -> tuple[list[dict[str, Any]], bool, int]:
    """Keep hits in order until the next body would exceed the token budget.

    The first hit is kept even when it alone exceeds the budget. Tokens are the
    running character count of memory text, floor-divided by 4. Empty text is 0.
    """
    kept: list[dict[str, Any]] = []
    chars = 0
    exceeded = False
    for item in items:
        nxt = chars + len(_memory_text(item))
        if kept and rt._text_tokens(nxt) > max_tokens:
            exceeded = True
            break
        kept.append(item)
        chars = nxt
        if rt._text_tokens(chars) > max_tokens:
            exceeded = True
            break
    omitted = len(items) - len(kept)
    return kept, exceeded or omitted > 0, omitted


def _retrieval_reason(item: Mapping[str, Any], *, query: str, mode: str) -> str:
    """Enum only. Exact normalized text wins over the channel that found the hit."""
    needle = policy.norm_text(query)
    if needle and needle == policy.norm_text(_memory_text(item)):
        return "keyword_exact"
    sources = {str(part) for part in item.get("sources") or () if str(part)}
    if "dense" in sources and "bm25" in sources:
        return "hybrid_rrf"
    if "bm25" in sources:
        return "keyword"
    if "dense" in sources or mode == "semantic":
        return "dense"
    if mode == "keyword":
        return "keyword"
    return "dense"


@dataclass(frozen=True)
class SearchTrial:
    """Request-local retrieval knobs. Nothing here is written back to the process."""

    explain: bool
    overrides: bool
    rrf_k: int | None = None
    w_dense: float | None = None
    w_bm25: float | None = None
    w_entity: float | None = None
    mmr_lambda: float | None = None
    abstain: float | None = None

    def k(self) -> int:
        return rt.HYBRID_RRF_K if self.rrf_k is None else self.rrf_k

    def dense(self) -> float:
        return rt.HYBRID_W_DENSE if self.w_dense is None else self.w_dense

    def bm25(self) -> float:
        return rt.HYBRID_W_BM25 if self.w_bm25 is None else self.w_bm25

    def entity(self) -> float:
        return rt.HYBRID_W_ENTITY if self.w_entity is None else self.w_entity

    def mmr(self) -> float:
        return rt.MMR_LAMBDA if self.mmr_lambda is None else self.mmr_lambda

    def floor(self) -> float:
        return rt.ABSTAIN_COSINE_MIN if self.abstain is None else self.abstain


def _bounded_number(
    value: Any, name: str, low: float, high: float
) -> tuple[float | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{name} must be a number between {low:g} and {high:g}"
    number = float(value)
    if number < low or number > high:
        return None, f"{name} must be a number between {low:g} and {high:g}"
    return number, None


def _search_trial(
    explain: bool,
    rrf_k: int | None,
    rrf_w_dense: float | None,
    rrf_w_bm25: float | None,
    rrf_w_entity: float | None,
    mmr_lambda: float | None,
    abstain_cosine_min: float | None,
) -> tuple[SearchTrial | None, str | None]:
    """None when this call uses the live knobs and does not explain."""
    if not isinstance(explain, bool):
        return None, "explain must be true or false"
    if rrf_k is not None and (isinstance(rrf_k, bool) or not isinstance(rrf_k, int)):
        return None, "rrf_k must be an integer between 1 and 1000"
    if isinstance(rrf_k, int) and (rrf_k < 1 or rrf_k > 1000):
        return None, "rrf_k must be an integer between 1 and 1000"
    dense, error = _bounded_number(rrf_w_dense, "rrf_w_dense", 0, 10)
    if error:
        return None, error
    bm25, error = _bounded_number(rrf_w_bm25, "rrf_w_bm25", 0, 10)
    if error:
        return None, error
    entity, error = _bounded_number(rrf_w_entity, "rrf_w_entity", 0, 10)
    if error:
        return None, error
    mmr, error = _bounded_number(mmr_lambda, "mmr_lambda", 0, 1)
    if error:
        return None, error
    abstain, error = _bounded_number(abstain_cosine_min, "abstain_cosine_min", 0, 1)
    if error:
        return None, error
    overrides = any(value is not None for value in (rrf_k, dense, bm25, entity, mmr, abstain))
    if not explain and not overrides:
        return None, None
    return (
        SearchTrial(
            explain=True,
            overrides=overrides,
            rrf_k=rrf_k,
            w_dense=dense,
            w_bm25=bm25,
            w_entity=entity,
            mmr_lambda=mmr,
            abstain=abstain,
        ),
        None,
    )


def _remember_channels(
    item: dict[str, Any],
    *,
    dense: float = 0.0,
    bm25: float = 0.0,
    graph: float = 0.0,
    rrf: float | None = None,
) -> None:
    item["_channels"] = {
        "dense": round(float(dense), 6),
        "bm25": round(float(bm25), 6),
        "graph": round(float(graph), 6),
    }
    item["_rrf_raw"] = None if rrf is None else round(float(rrf), 6)


def _add_channel(item: dict[str, Any], name: str, gain: float) -> None:
    channels = item.get("_channels")
    if not isinstance(channels, dict):
        channels = {"dense": 0.0, "bm25": 0.0, "graph": 0.0}
        item["_channels"] = channels
    channels[name] = round(float(channels.get(name) or 0.0) + gain, 6)


def _hit_explain(item: Mapping[str, Any]) -> dict[str, Any]:
    channels = item.get("_channels") if isinstance(item.get("_channels"), dict) else {}
    score_key = "rrf_score" if item.get("rrf_score") is not None else "score"
    raw_score = item.get(score_key)
    raw_rrf = item.get("_rrf_raw")
    return {
        "dense": round(float(channels.get("dense") or 0.0), 6),
        "bm25": round(float(channels.get("bm25") or 0.0), 6),
        "graph": round(float(channels.get("graph") or 0.0), 6),
        "rrf": None if raw_rrf is None else round(float(raw_rrf), 6),
        "access_factor": item.get("access_factor"),
        "quality_factor": item.get("quality_factor"),
        "cite_factor": item.get("cite_factor"),
        "layer": round(float(item.get("_layer") or 1.0), 3),
        "score": None if raw_score is None else round(float(raw_score), 6),
    }


def _attach_explain(
    payload: dict[str, Any],
    trial: SearchTrial | None,
    *,
    page_best: float | None,
    mmr_out: Mapping[str, Any] | None,
) -> None:
    if trial is None or not trial.explain:
        return
    note = payload.get("note")
    box = mmr_out or {}
    payload["explain"] = {
        "trial": trial.overrides,
        "weights": {
            "rrf_k": trial.k(),
            "dense": trial.dense(),
            "bm25": trial.bm25(),
            "graph": trial.entity(),
            "mmr_lambda": box.get("lambda", trial.mmr()),
            "abstain_cosine_min": trial.floor(),
        },
        "abstain": {
            "floor": trial.floor(),
            "page_best": None if page_best is None else round(float(page_best), 6),
            "reason": "no_relevant_match" if note == "no_relevant_match" else None,
        },
        "mmr_dropped": list(box.get("dropped") or []),
    }


def _present_search(
    payload: dict[str, Any], *, budget: int, query: str, mode: str
) -> dict[str, Any]:
    results = [item for item in (payload.get("results") or []) if isinstance(item, dict)]
    kept, truncated, omitted = _fit_text_budget(results, budget)
    showing = isinstance(payload.get("explain"), dict)
    for item in kept:
        item["reason"] = _retrieval_reason(item, query=query, mode=mode)
        if showing:
            item["explain"] = _hit_explain(item)
    if bool(getattr(rt, "INJECTION_SEARCH", False)) and kept:
        from app import injection_guard

        inject_started = time.perf_counter()
        try:
            injection_guard.mark_search_results(kept)
        except Exception:
            rt.logger.debug("injection marking failed", exc_info=True)
        _timing_add("inject_ms", inject_started)
    payload["results"] = kept
    payload["total"] = len(results)
    payload["count"] = len(kept)
    payload["truncated"] = truncated
    payload["omitted"] = omitted
    return payload


def _present_brief(body: Mapping[str, Any], budget: int) -> dict[str, Any]:
    """Budget brief memories. Core slots stay whole and do not spend the budget.

    Ordinary memories are ranked, not retrieved, so they do not get a reason.
    The enum has no value for that path. Core slots are core_pinned.
    """
    presented = dict(body)
    cores = [dict(item) for item in body.get("core") or [] if isinstance(item, dict)]
    for item in cores:
        item["reason"] = "core_pinned"
    memories = [dict(item) for item in body.get("memories") or [] if isinstance(item, dict)]
    kept, truncated, omitted = _fit_text_budget(memories, budget)
    presented["core"] = cores
    presented["memories"] = kept
    presented["count"] = len(kept)
    presented["truncated"] = truncated
    presented["omitted"] = omitted
    return presented


def _iter_hits(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        rows = raw.get("results")
        if rows is None:
            return []
        return list(rows)
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return []


def _parse_hits(
    raw: Any,
    scope_by_user: Mapping[str, str],
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for row in _iter_hits(raw):
        if isinstance(row, dict):
            point_id = row.get("id")
            score = row.get("score")
            payload = row.get("payload") or {}
        else:
            point_id = getattr(row, "id", None)
            score = getattr(row, "score", None)
            payload = getattr(row, "payload", None) or {}
        if point_id is None:
            continue
        if rt._skip_for_retrieval(
            payload,
            as_of=as_of,
            include_cold=include_cold,
            include_private=include_private,
            memory_id=str(point_id),
        ):
            continue
        user_id = str(payload.get("user_id") or "global")
        scope = scope_by_user.get(user_id) or ("global" if user_id == "global" else "project")
        items.append(rt._payload_item(str(point_id), score, payload, scope))
    return items


def _raw_cosines(items: Sequence[dict[str, Any]]) -> dict[str, float]:
    """Map id to raw dense cosine, captured before `rt._rescore` overwrites `score`.

    The floor must judge the page it returns, and by the time a page exists its
    `score` may already be the access/quality/cite blend. Snapshot first, look up later.
    """
    out: dict[str, float] = {}
    for item in items:
        point_id = str(item.get("id") or "")
        if not point_id or point_id == "None":
            continue
        if item.get("score") is None:
            continue
        if "dense" in (item.get("sources") or ("dense",)):
            out[point_id] = float(item["score"])
    return out


def _page_best_cosine(results: Sequence[dict[str, Any]], cosines: dict[str, float]) -> float | None:
    """Highest raw cosine among the rows actually being returned.

    Judging the pool instead let a query pass because some candidate scored
    decently and then never appeared in the page.
    """
    scores = [cosines[key] for item in results if (key := str(item.get("id") or "")) in cosines]
    return max(scores) if scores else None


def _cut_weak_page(
    results: list[dict[str, Any]],
    page_best: float | None,
    *,
    dense_failed: bool,
    query: str,
    floor: float | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Return an empty page when nothing on the page clears the relevance floor.

    Approximate nearest neighbours always exist, so a question about something the
    store never recorded still comes back with `limit` plausible-looking rows. An
    empty page plus `no_relevant_match` is the honest answer; the caller can then
    say it does not know instead of quoting a stranger's memory.

    `page_best` is the highest raw cosine among the rows being returned, not the
    best in the candidate pool: a strong candidate that never made the page is no
    evidence for the page.

    Two escape hatches. A dense failure is not a relevance signal. An exact
    keyword match survives the cut: identifiers such as error codes can sit at low
    cosine while the normalized query equals the normalized text, which is proof
    enough on its own.
    """
    used = rt.ABSTAIN_COSINE_MIN if floor is None else floor
    if used <= 0 or dense_failed or not results:
        return results, None
    if page_best is not None and page_best >= used:
        return results, None
    needle = policy.norm_text(query)
    if needle and any(needle == policy.norm_text(_memory_text(item)) for item in results):
        return results, None
    return [], "no_relevant_match"


def _dense_search(
    query_text: str,
    scopes: Sequence[tuple[str, str]],
    limit: int,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """One embedding call + one filtered Qdrant vector query covering every scope.

    Returns (hits, failed). failed=True when the embedding or vector path is unavailable.
    """
    if rt.VECTOR_STORE != "qdrant" or rt.QDRANT_CLIENT is None:
        return [], True
    if not hasattr(rt.memory, "vector_store"):
        return [], True
    embed_started = time.perf_counter()
    vector = rt._embed_query(query_text)
    _timing_add("embed_ms", embed_started)
    if vector is None:
        return [], True
    user_ids = [user_id for user_id, _ in scopes]
    filters: dict[str, Any] = (
        {"user_id": user_ids[0]} if len(user_ids) == 1 else {"user_id": {"in": user_ids}}
    )
    query_started = time.perf_counter()
    try:
        raw = rt.memory.vector_store.search(query_text, vector, limit, filters)
    except Exception:
        _timing_add("query_ms", query_started)
        rt.logger.warning("direct vector search failed", exc_info=True)
        return [], True
    _timing_add("query_ms", query_started)
    scope_by_user = {user_id: scope for user_id, scope in scopes}
    hits = _parse_hits(
        raw,
        scope_by_user,
        as_of,
        include_cold=include_cold,
        include_private=include_private,
    )
    return [item for item in hits if float(item.get("score") or 0) >= rt.DENSE_MIN_SCORE], False


def _points_items(
    point_ids: Sequence[str],
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch many payloads in one round trip instead of one retrieve per hit."""
    if rt.QDRANT_CLIENT is None or not point_ids:
        return {}
    found: dict[str, dict[str, Any]] = {}
    ids = [str(point_id) for point_id in point_ids]
    payload_started = time.perf_counter()
    for start in range(0, len(ids), 128):
        batch = ids[start : start + 128]
        try:
            points = rt.QDRANT_CLIENT.retrieve(
                collection_name=rt.COLLECTION,
                ids=batch,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            rt.logger.exception("batch payload retrieve failed for %d ids", len(batch))
            continue
        for point in points:
            payload = point.payload or {}
            if rt._skip_for_retrieval(
                payload,
                as_of=as_of,
                include_cold=include_cold,
                include_private=include_private,
                memory_id=str(point.id),
            ):
                continue
            found[str(point.id)] = rt._payload_item(
                str(point.id), None, payload, rt._scope_of(payload)
            )
    _timing_add("payload_ms", payload_started)
    return found


def _bm25_scores(
    scopes: Sequence[tuple[str, str]],
    query_tokens: Sequence[str],
    count: int,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
    indexes: Mapping[str, rt._BM25Index | None] | None = None,
) -> dict[str, float]:
    """Merge per-scope BM25 scores after max-normalization (raw BM25 is not comparable
    across corpora of different size/length).

    `indexes` is a build started while the query embedding was in flight. Missing
    scopes fall back to building here.
    """
    if not query_tokens or not rt.HYBRID_ENABLED:
        return {}
    depth = max(count * 3, 30)
    merged: dict[str, float] = {}
    for user_id, scope_name in scopes:
        if indexes is not None and user_id in indexes:
            index = indexes[user_id]
        else:
            index = _bm25_index(
                user_id,
                scope_name,
                as_of,
                include_cold=include_cold,
                include_private=include_private,
            )
        if index is None or not index.n:
            continue
        raw = index.scores(query_tokens)
        if not raw:
            continue
        ordered = sorted(raw.items(), key=lambda kv: kv[1], reverse=True)[:depth]
        top = ordered[0][1] or 1.0
        for point_id, score in ordered:
            normalized = score / top
            if normalized > merged.get(point_id, 0.0):
                merged[point_id] = normalized
    return merged


def _bm25_index(
    user_id: str,
    scope: str,
    as_of: datetime | None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> rt._BM25Index | None:
    if as_of is None and not include_cold and not include_private:
        return rt.HYBRID_CACHE.index_for(user_id)
    docs: dict[str, list[str]] = {}
    for item in _scope_items(
        user_id,
        scope,
        as_of=as_of,
        include_cold=include_cold,
        include_private=include_private,
    ):
        point_id = str(item.get("id") or "")
        text = str(item.get("memory") or "")
        if point_id and text:
            docs[point_id] = rt._tokenize(text)
    if not docs:
        return None
    return rt._BM25Index(docs)


def _without_ranked_layers(
    items: Sequence[dict[str, Any]], category: str | None
) -> list[dict[str, Any]]:
    """Drop core slots and daily summaries after recall, before the page is cut.

    Filtering earlier would also hide them from brief and list. A summary stays
    when the caller asked for category=summary.
    """
    return [
        item for item in items if not policy.excluded_from_ranked_search(item, category=category)
    ]


def _rrf_gain(rank: int, weight: float, *, k: int | None = None) -> float:
    """One channel's RRF contribution at `rank`, scaled by that channel's weight.

    Every channel goes through here so the formula lives in one place. A weight
    of 1.0 is the dense reference; lower weights are how a noisier channel stops
    tying a first-place dense hit. `k` overrides the live RRF constant for one call.
    """
    used = rt.HYBRID_RRF_K if k is None else k
    return max(0.0, float(weight)) / (used + rank + 1)


def _has_all_tags(item: Mapping[str, Any], tags: Sequence[str] | None) -> bool:
    """AND semantics: every requested tag must be present on the item."""
    if not tags:
        return True
    present = set(rt._item_tags(item))
    return all(tag in present for tag in tags)


def _filter_tags(
    items: Sequence[dict[str, Any]], tags: Sequence[str] | None
) -> list[dict[str, Any]]:
    if not tags:
        return list(items)
    return [item for item in items if _has_all_tags(item, tags)]


def _rrf_fuse(
    dense_items: Sequence[dict[str, Any]],
    bm25_scores: dict[str, float],
    count: int,
    as_of: datetime | None = None,
    query: str = "",
    *,
    include_cold: bool = False,
    include_private: bool = False,
    entity_hits: Sequence[Any] | None = None,
    category: str | None = None,
    trial: SearchTrial | None = None,
    mmr_out: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    explain = trial is not None and trial.explain
    k = None if trial is None else trial.rrf_k
    w_dense = rt.HYBRID_W_DENSE if trial is None else trial.dense()
    w_bm25 = rt.HYBRID_W_BM25 if trial is None else trial.bm25()
    w_entity = rt.HYBRID_W_ENTITY if trial is None else trial.entity()
    fused: dict[str, dict[str, Any]] = {}
    for rank, item in enumerate(dense_items):
        point_id = str(item.get("id") or "")
        if not point_id or point_id == "None":
            continue
        entry = dict(item)
        gain = _rrf_gain(rank, w_dense, k=k)
        entry["rrf_score"] = gain
        entry["sources"] = ["dense"]
        if explain:
            _add_channel(entry, "dense", gain)
        fused[point_id] = entry

    ranked = sorted(bm25_scores.items(), key=lambda kv: kv[1], reverse=True)
    # BM25-only hits are resolved in a single batch, not one retrieve per hit.
    missing = [point_id for point_id, _ in ranked if point_id not in fused]
    fetched = (
        _points_items(missing, as_of, include_cold=include_cold, include_private=include_private)
        if missing
        else {}
    )

    for rank, (point_id, _score) in enumerate(ranked):
        contribution = _rrf_gain(rank, w_bm25, k=k)
        existing = fused.get(point_id)
        if existing is None:
            item = fetched.get(point_id)
            if item is None:
                continue
            item["rrf_score"] = 0.0
            item["sources"] = ["bm25"]
            fused[point_id] = item
            existing = item
        existing["rrf_score"] = float(existing.get("rrf_score") or 0.0) + contribution
        existing["sources"] = sorted(set(existing.get("sources", [])) | {"bm25"})
        if explain:
            _add_channel(existing, "bm25", contribution)

    for entry in entity_hits or ():
        rank, item, weight = entry if len(entry) == 3 else (*entry, 1.0)
        point_id = str(item.get("id") or "")
        if not point_id:
            continue
        contribution = _rrf_gain(rank, _safe_weight(weight) * w_entity, k=k)
        existing = fused.get(point_id)
        if existing is None:
            fresh = dict(item)
            fresh["rrf_score"] = 0.0
            fresh["sources"] = ["entity"]
            fused[point_id] = fresh
            existing = fresh
        existing["rrf_score"] = float(existing.get("rrf_score") or 0.0) + contribution
        existing["sources"] = sorted(set(existing.get("sources") or []) | {"entity"})
        if explain:
            _add_channel(existing, "graph", contribution)

    if tags:
        fused = {point_id: item for point_id, item in fused.items() if _has_all_tags(item, tags)}
    for item in fused.values():
        item["rrf_score"] = round(float(item.get("rrf_score") or 0.0), 6)
        if explain:
            item["_rrf_raw"] = item["rrf_score"]
        rt._rescore(item, "rrf_score")
    ordered = sorted(
        fused.values(), key=lambda entry: float(entry.get("rrf_score") or 0), reverse=True
    )
    _layer_bias(ordered, query)
    ordered = _without_ranked_layers(ordered, category)
    deduped = rt._dedupe_by_text(ordered)
    if bool(getattr(rt, "ONNX_RERANK", False)) and len(deduped) >= 2:
        from app import local_rerank

        rerank_started = time.perf_counter()
        try:
            top_n = max(2, int(getattr(rt, "ONNX_RERANK_TOP_N", 20)))
            ranked = local_rerank.rerank_items(query, deduped[:top_n], top_n=top_n)
        except Exception:
            rt.logger.debug("local rerank stage failed", exc_info=True)
            ranked = None
        _timing_add("rerank_ms", rerank_started)
        if ranked is not None:
            ordered = list(ranked)
            seen_ids = {str(item.get("id") or "") for item in ordered}
            ordered.extend(
                item for item in deduped[top_n:] if str(item.get("id") or "") not in seen_ids
            )
            return _take_diverse(
                ordered,
                count,
                lam=None if trial is None else trial.mmr(),
                mmr_out=mmr_out,
            )
    return _take_diverse(
        deduped,
        count,
        lam=None if trial is None else trial.mmr(),
        mmr_out=mmr_out,
    )


def _keyword_search(
    scopes: Sequence[tuple[str, str]],
    content: str,
    count: int,
    category: str | None = None,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
    trial: SearchTrial | None = None,
    mmr_out: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    query_tokens = rt._tokenize(content)
    if not query_tokens:
        return [], "empty_query_tokens"
    scores = _category_scoped_scores(
        _bm25_scores(
            scopes,
            query_tokens,
            count,
            as_of,
            include_cold=include_cold,
            include_private=include_private,
        ),
        category,
        as_of,
        include_cold=include_cold,
        include_private=include_private,
    )
    if not scores:
        return [], "category_no_match" if category else "bm25_no_match"
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[: max(count * 3, count)]
    fetched = _points_items(
        [point_id for point_id, _ in ranked],
        as_of,
        include_cold=include_cold,
        include_private=include_private,
    )
    results: list[dict[str, Any]] = []
    for point_id, score in ranked:
        item = fetched.get(point_id)
        if item is None:
            continue
        if trial is not None and trial.explain:
            _remember_channels(item, bm25=float(score))
        item["rrf_score"] = round(score, 6)
        item["sources"] = ["bm25"]
        rt._rescore(item, "rrf_score")
        results.append(item)
    results.sort(key=lambda item: float(item.get("rrf_score") or 0), reverse=True)
    _layer_bias(results, content)
    results = _without_ranked_layers(results, category)
    return (
        _take_diverse(
            rt._dedupe_by_text(results),
            count,
            lam=None if trial is None else trial.mmr(),
            mmr_out=mmr_out,
        ),
        None,
    )


def _category_scoped_scores(
    scores: dict[str, float],
    category: str | None,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> dict[str, float]:
    """Drop keyword hits whose payload is another category before they take a rank.

    Pass the same as_of / include_cold used for BM25 so a historical or cold hit
    is not dropped by a present-time hidden check.
    """
    if not category or not scores:
        return scores
    fetched = _points_items(
        list(scores), as_of, include_cold=include_cold, include_private=include_private
    )
    return {
        point_id: score
        for point_id, score in scores.items()
        if fetched.get(point_id, {}).get("category") == category
    }


def _take_diverse(
    items: Sequence[dict[str, Any]],
    count: int,
    *,
    lam: float | None = None,
    mmr_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Keep the first hit, then prefer a different fact over a near copy.

    `AI_MEMORY_MMR_LAMBDA` 1 returns the relevance order unchanged. The pool is four
    pages so a copy sitting at rank 2 can lose its seat to something lower.
    """
    ranked = [item for item in items if item.get("id")]
    if count <= 0 or not ranked:
        return []
    weight = float(rt.MMR_LAMBDA if lam is None else lam)
    pool = ranked[: max(count * 4, count)]
    if weight >= 1.0 or len(ranked) == 1:
        if mmr_out is not None:
            mmr_out["lambda"] = weight
            mmr_out["dropped"] = [str(item.get("id")) for item in pool[count:] if item.get("id")][
                :20
            ]
        return pool[:count]
    ids: list[str] = []
    scores: dict[str, float] = {}
    tokens: dict[str, tuple[str, ...]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for item in pool:
        point_id = str(item.get("id") or "")
        if not point_id or point_id in by_id:
            continue
        key = (
            "_rerank_score"
            if item.get("_rerank_score") is not None
            else "rrf_score"
            if item.get("rrf_score") is not None
            else "score"
        )
        ids.append(point_id)
        scores[point_id] = float(item.get(key) or 0)
        tokens[point_id] = tuple(rt._tokenize(str(item.get("memory") or "")))
        by_id[point_id] = item
    chosen = mmr_select(ids, scores, tokens, count, lam=weight)
    if mmr_out is not None:
        kept = set(chosen)
        mmr_out["lambda"] = weight
        mmr_out["dropped"] = [point_id for point_id in ids if point_id not in kept][:20]
    return [by_id[point_id] for point_id in chosen]


def _layer_bias(items: list[dict[str, Any]], query: str) -> None:
    """Prefer facts for prose and original text for paths or commands."""
    if not items:
        return
    commandish = policy.looks_like_command(query)
    key = "rrf_score" if any(item.get("rrf_score") is not None for item in items) else "score"
    for item in items:
        kind = item.get("kind") or consolidate_lib.KIND_EPISODE
        if commandish and kind != consolidate_lib.KIND_FACT:
            factor = 1.12
        elif not commandish and kind == consolidate_lib.KIND_FACT:
            factor = 1.12
        else:
            factor = 1.0
        if item.get("_channels") is not None:
            item["_layer"] = factor
        if item.get(key) is not None:
            item[key] = round(float(item[key]) * factor, 6)
    items.sort(key=lambda item: float(item.get(key) or 0), reverse=True)


def _brief_rank(item: dict[str, Any]) -> float:
    weight = rt.CATEGORY_WEIGHT.get(str(item.get("category") or "fact"), 1.0)
    stamp = rt._parse_ts(item.get("updated_at") or item.get("created_at"))
    if stamp is None:
        score = weight * 0.5
    else:
        age_days = max(0.0, (datetime.now(UTC) - stamp).total_seconds() / 86400.0)
        score = weight * (0.5 ** (age_days / rt.BRIEF_HALF_LIFE_DAYS))
    if item.get("kind") == consolidate_lib.KIND_FACT:
        score *= 1.12
    quality = policy.quality_factor(item)
    item["quality_factor"] = round(quality, 3)
    return score * quality


def _all_scope_items(
    category: str | None = None,
    as_of: datetime | None = None,
    *,
    include_global: bool = True,
    include_cold: bool = False,
    include_private: bool = False,
    include_staged: bool = False,
) -> list[dict[str, Any]]:
    """Read every visible payload in the collection once, across all scopes."""
    if rt.QDRANT_CLIENT is None or rt.VECTOR_STORE != "qdrant":
        return []
    scroll_filter = None
    if category:
        scroll_filter = rt.models.Filter(
            must=[
                rt.models.FieldCondition(key="category", match=rt.models.MatchValue(value=category))
            ]
        )
    items: list[dict[str, Any]] = []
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
        for point in points:
            payload = point.payload or {}
            user_id = str(payload.get("user_id") or "global")
            if user_id == "global" and not include_global:
                continue
            if rt._skip_for_retrieval(
                payload,
                as_of=as_of,
                include_cold=include_cold,
                include_private=include_private,
                include_staged=include_staged,
                memory_id=str(point.id),
            ):
                continue
            items.append(rt._payload_item(str(point.id), None, payload, rt._scope_of(payload)))
        if offset is None:
            return items


def _scope_items(
    user_id: str,
    scope: str,
    category: str | None = None,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
    include_staged: bool = False,
) -> list[dict[str, Any]]:
    """Read every payload in a scope via Qdrant pagination. Empty without Qdrant."""
    if rt.QDRANT_CLIENT is None or rt.VECTOR_STORE != "qdrant":
        return []
    must = [rt.models.FieldCondition(key="user_id", match=rt.models.MatchValue(value=user_id))]
    if category:
        must.append(
            rt.models.FieldCondition(key="category", match=rt.models.MatchValue(value=category))
        )
    scroll_filter = rt.models.Filter(must=must)
    items: list[dict[str, Any]] = []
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
        for point in points:
            payload = point.payload or {}
            if rt._skip_for_retrieval(
                payload,
                as_of=as_of,
                include_cold=include_cold,
                include_private=include_private,
                include_staged=include_staged,
                memory_id=str(point.id),
            ):
                continue
            items.append(rt._payload_item(str(point.id), None, payload, scope))
        if offset is None:
            return items


def _load_graph_memories(
    fact_ids: Sequence[str],
    scopes: Sequence[tuple[str, str]],
    moment: datetime | None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
    category: str | None = None,
    skip_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Public memories for graph fact ids, in the order those ids were given."""
    skipped = skip_ids or set()
    wanted: list[str] = []
    seen: set[str] = set()
    for fact_id in fact_ids:
        text = str(fact_id or "").strip()
        if not text or text in skipped or text in seen:
            continue
        seen.add(text)
        wanted.append(text)
    if not wanted:
        return []
    allowed_users = {user_id for user_id, _scope in scopes}
    points = rt._load_points(wanted)
    found: list[dict[str, Any]] = []
    for fact_id in wanted:
        point = points.get(fact_id)
        if point is None:
            continue
        payload = point.payload or {}
        if str(payload.get("user_id") or "global") not in allowed_users:
            continue
        if rt._skip_for_retrieval(
            payload,
            as_of=moment,
            include_cold=include_cold,
            include_private=include_private,
            memory_id=str(point.id),
        ):
            continue
        item = rt._payload_item(str(point.id), None, payload, rt._scope_of(payload))
        if category and item.get("category") != category:
            continue
        item["sources"] = ["graph"]
        found.append(item)
    return found


def _graph_seeds(known_ids: set[str], seed_ids: Sequence[str] | None) -> list[str]:
    if seed_ids is None:
        return [seed for seed in known_ids if seed][:_GRAPH_SEED_CAP]
    seeds: list[str] = []
    seen: set[str] = set()
    for seed in seed_ids:
        text = str(seed or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        seeds.append(text)
        if len(seeds) >= _GRAPH_SEED_CAP:
            break
    return seeds


def _entity_seed_ids(
    dense_items: Sequence[Mapping[str, Any]],
    bm25_scores: Mapping[str, float],
) -> list[str]:
    """First dense ids, then BM25 ids, capped for the graph lookup."""
    seeds: list[str] = []
    seen: set[str] = set()
    for item in dense_items:
        point_id = str(item.get("id") or "")
        if not point_id or point_id in seen:
            continue
        seen.add(point_id)
        seeds.append(point_id)
        if len(seeds) >= _GRAPH_SEED_CAP:
            return seeds
    ranked = sorted(bm25_scores.items(), key=lambda kv: kv[1], reverse=True)
    for point_id, _score in ranked:
        if not point_id or point_id in seen:
            continue
        seen.add(point_id)
        seeds.append(point_id)
        if len(seeds) >= _GRAPH_SEED_CAP:
            break
    return seeds


def _entity_rrf_ids(
    scopes: Sequence[tuple[str, str]],
    query: str,
    dense_items: Sequence[Mapping[str, Any]],
    bm25_scores: Mapping[str, float],
) -> tuple[list[str], bool, list[float]]:
    """At most 8 entity-channel ids, graph status, and per-id RRF weights.

    The second value is false only when this search needed the graph and Neo4j
    was disabled or the read failed. Weights discount two-hop and CITES hits;
    a graph without `related_scored` falls back to neutral 1.0 weights.
    """
    from app import graph_store

    # Graphiti edge search stays on memory_graph. Hybrid ranking does not wait for it.
    if graph_store.current_name() == "graphiti":
        return [], True, []
    tokens = [token.lower() for token in rt._tokenize(query)[:_GRAPH_SEED_CAP]]
    seeds = _entity_seed_ids(dense_items, bm25_scores)
    if not tokens and not seeds:
        return [], True, []
    user_ids = [user_id for user_id, _scope in scopes]
    if not rt.GRAPH.enabled:
        return [], False, []
    try:
        found, ok = _related_ids_for_search(user_ids, tokens, seeds)
    except Exception:
        rt.logger.warning("graph entity lookup failed", exc_info=True)
        return [], False, []
    if not ok:
        return [], False, []
    cleaned: list[str] = []
    weights: list[float] = []
    seen: set[str] = set()
    for fact_id, weight in found:
        text = str(fact_id or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        weights.append(_safe_weight(weight))
        if len(cleaned) >= _ENTITY_RRF_CAP:
            break
    return cleaned, True, weights


def _safe_weight(value: Any) -> float:
    """Clamp a graph distance weight into [0.1, 1.0], defaulting to neutral."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(parsed):
        return 1.0
    return max(0.1, min(1.0, parsed))


def _related_ids_for_search(
    user_ids: Sequence[str],
    tokens: Sequence[str],
    seeds: Sequence[str],
) -> tuple[list[tuple[str, float]], bool]:
    """Two-hop related ids with weights; older graphs fall back to neutral weights."""
    scored = getattr(rt.GRAPH, "related_scored", None)
    if callable(scored):
        found, ok = scored(user_ids, tokens, seeds, limit=_ENTITY_RRF_CAP, hops=_ENTITY_HOPS)
        return [(str(point_id), _safe_weight(weight)) for point_id, weight in found], bool(ok)
    channel = getattr(rt.GRAPH, "related_channel", None)
    if callable(channel):
        found, ok = channel(user_ids, tokens, seeds, limit=_ENTITY_RRF_CAP, hops=_ENTITY_HOPS)
        return [(str(point_id), 1.0) for point_id in found], bool(ok)
    try:
        found = rt.GRAPH.related_ids(
            user_ids, tokens, seeds, limit=_ENTITY_RRF_CAP, hops=_ENTITY_HOPS
        )
    except TypeError:
        found = rt.GRAPH.related_ids(user_ids, tokens, seeds, limit=_ENTITY_RRF_CAP)
    return [(str(point_id), 1.0) for point_id in found], True


def _entity_hits(
    entity_ids: Sequence[str],
    entity_weights: Sequence[float] | None,
    scopes: Sequence[tuple[str, str]],
    moment: datetime | None,
    category: str | None,
    *,
    include_cold: bool,
    include_private: bool,
) -> list[tuple[int, dict[str, Any]]]:
    """Graph order, original ranks. Expired, staged, cold, and private ids drop out."""
    if not entity_ids:
        return []
    fetched = _points_items(
        entity_ids,
        moment,
        include_cold=include_cold,
        include_private=include_private,
    )
    allowed = {user_id for user_id, _scope in scopes}
    hits: list[tuple[int, dict[str, Any], float]] = []
    for rank, point_id in enumerate(entity_ids):
        item = fetched.get(point_id)
        if item is None:
            continue
        if category and item.get("category") != category:
            continue
        if str(item.get("_user_id") or "global") not in allowed:
            continue
        weight = _safe_weight(entity_weights[rank]) if entity_weights else 1.0
        hits.append((rank, item, weight))
    return hits


def _note_graph_unavailable(payload: dict[str, Any], available: bool) -> None:
    """Record a dead graph without replacing a note the search already set."""
    if available or payload.get("note"):
        return
    payload["note"] = "graph_unavailable"


def _graph_related(
    scopes: Sequence[tuple[str, str]],
    query: str,
    moment: datetime | None,
    category: str | None,
    known_ids: set[str],
    *,
    seed_ids: Sequence[str] | None = None,
    include_cold: bool = False,
    include_private: bool = False,
) -> list[dict[str, Any]]:
    """Load memories linked in Neo4j to the query or to the current hits.

    `seed_ids` keeps caller order and is capped at 12. Without it, seeds are the
    hit ids. Either way, ids in `known_ids` are left out of `related`.
    """
    user_ids = [user_id for user_id, _scope in scopes]
    tokens = [token.lower() for token in rt._tokenize(query)[:_GRAPH_SEED_CAP]]
    seeds = _graph_seeds(known_ids, seed_ids)
    from app import graph_store, graphiti_memory

    if graph_store.current_name() == "graphiti":
        found, ok = graphiti_memory.related(user_ids, query, list(seeds), 8)
        if not ok:
            return []
        fact_ids = [point_id for point_id, _weight in found]
        return _load_graph_memories(
            fact_ids,
            scopes,
            moment,
            include_cold=include_cold,
            include_private=include_private,
            category=category,
            skip_ids=known_ids,
        )
    if not rt.GRAPH.enabled:
        return []
    try:
        fact_ids = rt.GRAPH.related_ids(user_ids, tokens, seeds, limit=8)
    except Exception:
        rt.logger.warning("graph related lookup failed", exc_info=True)
        return []
    return _load_graph_memories(
        fact_ids,
        scopes,
        moment,
        include_cold=include_cold,
        include_private=include_private,
        category=category,
        skip_ids=known_ids,
    )


def _attach_related(
    payload: dict[str, Any],
    results: Sequence[Mapping[str, Any]],
    scopes: Sequence[tuple[str, str]],
    query: str,
    moment: datetime | None,
    category: str | None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
    known_ids: set[str] | None = None,
) -> dict[str, Any]:
    if not results:
        # An empty page already means "nothing here matches". Graph links without seed
        # hits come from fuzzy entity matching on the query tokens alone, so attaching
        # them would hand the caller the very rows the relevance floor just cut.
        return payload
    from app import graph_store

    if graph_store.current_name() == "graphiti":
        return payload
    known = known_ids if known_ids is not None else {str(item.get("id") or "") for item in results}
    related = _graph_related(
        scopes,
        query,
        moment,
        category,
        known,
        include_cold=include_cold,
        include_private=include_private,
    )
    if related:
        payload["related"] = related
    return payload


class _Bm25Warm:
    """Build per-scope BM25 indexes on another thread while the embedding is in flight."""

    def __init__(
        self,
        scopes: Sequence[tuple[str, str]],
        as_of: datetime | None,
        *,
        include_cold: bool,
        include_private: bool,
    ) -> None:
        self._indexes: dict[str, rt._BM25Index | None] | None = None
        self._error: Exception | None = None

        def run() -> None:
            try:
                built: dict[str, rt._BM25Index | None] = {}
                for user_id, scope_name in scopes:
                    built[user_id] = _bm25_index(
                        user_id,
                        scope_name,
                        as_of,
                        include_cold=include_cold,
                        include_private=include_private,
                    )
                self._indexes = built
            except Exception as exc:
                self._error = exc

        self._thread = threading.Thread(target=run, name="ai-memory-bm25-warm", daemon=True)
        self._thread.start()

    def join(self) -> dict[str, rt._BM25Index | None] | None:
        self._thread.join()
        if self._error is not None:
            raise self._error
        return self._indexes


def _bm25_overlaps_embed(
    scopes: Sequence[tuple[str, str]],
    as_of: datetime | None,
    *,
    include_cold: bool,
    include_private: bool,
) -> bool:
    """One-off indexes always scroll. A fresh cached index does not."""
    if as_of is not None or include_cold or include_private:
        return True
    return any(not rt.HYBRID_CACHE.is_fresh(user_id) for user_id, _scope in scopes)


def _publish_hits(
    payload: dict[str, Any],
    results: Sequence[dict[str, Any]],
    scopes: Sequence[tuple[str, str]],
    query: str,
    moment: datetime | None,
    category: str | None,
    *,
    include_cold: bool,
    include_private: bool,
) -> None:
    """Stamp access and load graph links before the response is returned.

    The two writes do not read each other. With Neo4j off, keep the original
    single-thread order. Hit ids are copied first so the graph thread does not
    read dicts the stamp thread is updating.
    """
    known = {str(item.get("id") or "") for item in results}
    if not rt.GRAPH.enabled:
        stamp_started = time.perf_counter()
        rt._reinforce(results)
        _timing_add("stamp_ms", stamp_started)
        _attach_related(
            payload,
            results,
            scopes,
            query,
            moment,
            category,
            include_cold=include_cold,
            include_private=include_private,
            known_ids=known,
        )
        return

    failed: list[Exception | None] = [None, None]

    def stamp() -> None:
        stamp_started = time.perf_counter()
        try:
            rt._reinforce(results)
        except Exception as exc:
            failed[0] = exc
        finally:
            _timing_add("stamp_ms", stamp_started)

    link_ctx = contextvars.copy_context()

    def link() -> None:
        link_ctx.run(_link)

    def _link() -> None:
        try:
            _attach_related(
                payload,
                results,
                scopes,
                query,
                moment,
                category,
                include_cold=include_cold,
                include_private=include_private,
                known_ids=known,
            )
        except Exception as exc:
            failed[1] = exc

    stamp_ctx = contextvars.copy_context()
    stamp_thread = threading.Thread(target=stamp_ctx.run, args=(stamp,), name="ai-memory-reinforce")
    link_thread = threading.Thread(target=link, name="ai-memory-related")
    stamp_thread.start()
    link_thread.start()
    stamp_thread.join()
    link_thread.join()
    if failed[0] is not None:
        raise failed[0]
    if failed[1] is not None:
        raise failed[1]


def _memory_search_core(
    query: str,
    project: str | None = None,
    limit: int = 8,
    include_global: bool = True,
    mode: str = "hybrid",
    category: str | None = None,
    as_of: str | None = None,
    include_cold: bool = False,
    include_private: bool = False,
    max_tokens: int = rt.MAX_TOKENS_DEFAULT,
    explain: bool = False,
    rrf_k: int | None = None,
    rrf_w_dense: float | None = None,
    rrf_w_bm25: float | None = None,
    rrf_w_entity: float | None = None,
    mmr_lambda: float | None = None,
    abstain_cosine_min: float | None = None,
    group: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Search durable memories.

    Searches global memory and, when project is provided, the matching project memory.
    A group slug, or a group bound to the project, is read after the project and
    before global. Omit project and pass group to read that group.
    project accepts a git remote, an SVN URL, a stable slug, or a repository path (path also reads
    the old case-folded scope). Set include_global=false to skip global memories;
    project is required in that case.
    category limits results to one of preference, decision, gotcha, command, fact, workflow.
    tags limits results to memories carrying every listed label (AND); omit or pass an
    empty list for no filter.

    mode: "hybrid" (dense vector + BM25 keyword fused via RRF, default), "semantic"
    (vector only), or "keyword" (BM25 only). Hybrid improves exact identifier, port,
    filename and abbreviation recall; falls back to semantic when the index is empty.
    as_of: YYYY-MM-DD or ISO timestamp. Returns memories that were still valid then,
    including ones superseded later. Access recency and quality rescale scores and
    never drop a hit on their own. Cold-tier memories are skipped unless
    include_cold=true; a hit promotes them back to hot.
    Private memories are omitted unless include_private=true. memory_brief never
    returns them. Expired and superseded memories are omitted when as_of is omitted.
    Staged facts stay out of every mode. AI_MEMORY_REVIEW_GATE defaults off. When it is
    on, a memory with a pending or rejected review row stays out of every mode;
    memory_get still returns it. A workflow with workflow_review stays in
    the results, including recheck. Each result includes confidence (null when
    the memory has no provenance_confidence) and grounded_in when it has an episode_id.
    Each hit also includes reason: keyword_exact when the normalized query equals the
    normalized text, otherwise hybrid_rrf, dense, or keyword from the channels that
    hit. When the best raw cosine in the page is below AI_MEMORY_ABSTAIN_COSINE_MIN
    (default 0.55) the page comes back empty with note=no_relevant_match instead of
    `limit` neighbours that only look relevant; an exact keyword match is exempt.
    Set AI_MEMORY_ABSTAIN_COSINE_MIN=0 to always return the ranked page.
    explain: when true, or when any of the knobs below is passed, each hit gains
    an explain object and the response gains explain.weights, explain.abstain,
    and explain.mmr_dropped. dense / bm25 / graph are that channel's RRF contribution
    before rescoring on the hybrid path. Semantic puts the raw cosine in dense.
    Keyword puts the raw BM25 score in bm25. rrf is the fused value before
    access, quality, and cite rescoring, and is null when the call did not fuse.
    access_factor is the time-decay multiplier. rrf_k, rrf_w_dense, rrf_w_bm25,
    rrf_w_entity, mmr_lambda, and abstain_cosine_min override the live knobs for
    this call only. They are not stored.
    max_tokens (default 1000, hard cap 1200) stops the result list once the next
    memory text would exceed the budget. The first hit is kept even if it is longer.
    total is the hit count before that cut; count is what was returned. truncated and
    omitted report the cut. Core text is not part of this tool. The caller's context
    window is not limited here.
    Core slots and daily summaries are left out of the ranked results. A caller
    who passes category=summary still receives daily summaries. memory_list
    continues to show both layers.
    When Neo4j is configured, memories that share an entity with the query or
    with a hit are returned in `related` (one hop). Hybrid also feeds at most
    eight two-hop entity ids into RRF before that, with `entity` in `sources`.
    On Graphiti those two reads share one edge search per request
    (`num_results=8`). Seeds are applied after that search, so the entity
    channel and `related` still drop different ids. An empty page still omits
    `related`.
    A disabled graph or a failed read leaves dense and BM25 unchanged and sets
    `note` to `graph_unavailable` when no other note is already set. An empty
    entity list does not replace another note. `memory_graph` is unchanged.
    """
    started = time.perf_counter()
    from app import graphiti_memory

    search_pass = graphiti_memory.open_search_pass()
    timing_token = _SEARCH_TIMING.set(_SearchTiming())
    try:
        budget, budget_error = rt._parse_max_tokens(max_tokens)
        if budget_error or budget is None:
            return rt._finish(
                {
                    "ok": False,
                    "error": budget_error or "max_tokens must be an integer between 1 and 1200",
                },
                started,
                "memory_search",
            )
        trial, trial_error = _search_trial(
            explain,
            rrf_k,
            rrf_w_dense,
            rrf_w_bm25,
            rrf_w_entity,
            mmr_lambda,
            abstain_cosine_min,
        )
        if trial_error:
            return rt._finish({"ok": False, "error": trial_error}, started, "memory_search")
        showing = trial is not None and trial.explain
        mmr_out: dict[str, Any] | None = {} if showing else None
        trial_floor = None if trial is None else trial.floor()
        content = (query or "").strip()
        if not content:
            return rt._finish({"ok": False, "error": "query is empty"}, started, "memory_search")
        if len(content) > rt.MAX_QUERY_CHARS:
            return rt._finish(
                {"ok": False, "error": f"query is too long (max {rt.MAX_QUERY_CHARS} characters)"},
                started,
                "memory_search",
            )
        count = rt._bounded_int(limit, default=8, minimum=1, maximum=20)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 20"},
                started,
                "memory_search",
            )
        wanted, category_error = rt._optional_category(category)
        if category_error:
            return rt._finish({"ok": False, "error": category_error}, started, "memory_search")
        wanted_tags, tags_error = rt._optional_tags(tags)
        if tags_error:
            return rt._finish({"ok": False, "error": tags_error}, started, "memory_search")
        wanted_mode = (mode or "hybrid").strip().lower()
        if wanted_mode not in {"hybrid", "semantic", "keyword"}:
            wanted_mode = "hybrid"
        if not rt.HYBRID_ENABLED and wanted_mode in {"hybrid", "keyword"}:
            wanted_mode = "semantic"

        moment, as_of_error = policy.parse_as_of(as_of)
        if as_of_error:
            return rt._finish({"ok": False, "error": as_of_error}, started, "memory_search")
        scopes, ref, scope_error = rt._read_scopes(
            project, include_global=include_global, group=group
        )
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_search")
        project_label = None if ref is None else ref.label
        cold = bool(include_cold)
        private = bool(include_private)

        if wanted_mode == "keyword":
            results, note = _keyword_search(
                scopes,
                content,
                count,
                wanted,
                moment,
                include_cold=cold,
                include_private=private,
                trial=trial,
                mmr_out=mmr_out,
            )
            if wanted_tags:
                results = _filter_tags(results, wanted_tags)
                if not results and not note:
                    note = "tag_no_match"
            payload = {
                "ok": True,
                "query": content,
                "mode": "keyword",
                "project": project_label,
                "count": len(results),
                "results": results,
            }
            if wanted:
                payload["category"] = wanted
            if note:
                payload["note"] = note
            _attach_explain(payload, trial, page_best=None, mmr_out=mmr_out)
            _publish_hits(
                payload,
                results,
                scopes,
                content,
                moment,
                wanted,
                include_cold=cold,
                include_private=private,
            )
            _present_search(payload, budget=budget, query=content, mode="keyword")
            return _finish_search(payload, started, "memory_search keyword", scopes)

        # A cold BM25 index scrolls the scope. Start that while the embedding is in flight.
        # A fresh index is a cache hit, so it stays on this thread.
        query_tokens: Sequence[str] = ()
        warm: _Bm25Warm | None = None
        if wanted_mode == "hybrid":
            query_tokens = rt._tokenize(content)
            if query_tokens and _bm25_overlaps_embed(
                scopes, moment, include_cold=cold, include_private=private
            ):
                warm = _Bm25Warm(scopes, moment, include_cold=cold, include_private=private)

        # Semantic used to take only count*4 candidates, then drop cold/hidden —
        # a cold-heavy neighborhood returned an empty success. Use a wide pool.
        pool = min(rt.HYBRID_MAX_POOL, max(rt.HYBRID_POOL, count * 8))
        dense_items, dense_failed = _dense_search(
            content, scopes, pool, moment, include_cold=cold, include_private=private
        )
        dense_ranked = sorted(
            _filter_tags(
                rt._filter_category(rt._dedupe_by_text(rt._dedupe(dense_items)), wanted),
                wanted_tags,
            ),
            key=lambda item: float(item.get("score") or 0),
            reverse=True,
        )
        postfilter_note = None
        # Only pay for a second dense round when category post-filter emptied the pool.
        if (
            wanted_mode == "semantic"
            and wanted
            and not dense_failed
            and not dense_ranked
            and pool < rt.HYBRID_MAX_POOL
        ):
            more_items, more_failed = _dense_search(
                content,
                scopes,
                rt.HYBRID_MAX_POOL,
                moment,
                include_cold=cold,
                include_private=private,
            )
            if not more_failed:
                dense_ranked = sorted(
                    _filter_tags(
                        rt._filter_category(rt._dedupe_by_text(rt._dedupe(more_items)), wanted),
                        wanted_tags,
                    ),
                    key=lambda item: float(item.get("score") or 0),
                    reverse=True,
                )
                if dense_ranked:
                    postfilter_note = "dense_postfilter_expanded"

        cosines = _raw_cosines(dense_ranked)
        if wanted_mode == "semantic":
            for item in dense_ranked:
                if showing:
                    _remember_channels(item, dense=float(item.get("score") or 0.0))
                rt._rescore(item, "score")
            dense_ranked.sort(key=lambda item: float(item.get("score") or 0), reverse=True)
            _layer_bias(dense_ranked, content)
            dense_ranked = _without_ranked_layers(dense_ranked, wanted)
            results = _take_diverse(
                dense_ranked,
                count,
                lam=None if trial is None else trial.mmr(),
                mmr_out=mmr_out,
            )
            page_best = _page_best_cosine(results, cosines)
            results, abstain_note = _cut_weak_page(
                results,
                page_best,
                dense_failed=dense_failed,
                query=content,
                floor=trial_floor,
            )
            payload = {
                "ok": True,
                "query": content,
                "mode": "semantic",
                "project": project_label,
                "count": len(results),
                "results": results,
            }
            if wanted:
                payload["category"] = wanted
                if not results and not dense_failed:
                    payload["note"] = "category_no_match"
            if dense_failed:
                payload["note"] = "dense_unavailable"
            elif postfilter_note and results:
                payload["note"] = postfilter_note
            elif abstain_note:
                payload["note"] = abstain_note
            _attach_explain(payload, trial, page_best=page_best, mmr_out=mmr_out)
            _publish_hits(
                payload,
                results,
                scopes,
                content,
                moment,
                wanted,
                include_cold=cold,
                include_private=private,
            )
            _present_search(payload, budget=budget, query=content, mode="semantic")
            return _finish_search(payload, started, "memory_search semantic", scopes)

        prepared = warm.join() if warm is not None else None
        bm25_scores = _category_scoped_scores(
            _bm25_scores(
                scopes,
                query_tokens,
                count,
                moment,
                include_cold=cold,
                include_private=private,
                indexes=prepared,
            ),
            wanted,
            moment,
            include_cold=cold,
            include_private=private,
        )
        entity_ids, graph_ok, entity_weights = _entity_rrf_ids(
            scopes, content, dense_ranked, bm25_scores
        )
        entity_hits = _entity_hits(
            entity_ids,
            entity_weights,
            scopes,
            moment,
            wanted,
            include_cold=cold,
            include_private=private,
        )
        if not bm25_scores and not entity_hits:
            for item in dense_ranked:
                if showing:
                    _remember_channels(item, dense=float(item.get("score") or 0.0))
                item["rrf_score"] = item.get("score")
                item["sources"] = ["dense"]
                rt._rescore(item, "rrf_score")
            dense_ranked.sort(key=lambda item: float(item.get("rrf_score") or 0), reverse=True)
            _layer_bias(dense_ranked, content)
            dense_ranked = _without_ranked_layers(dense_ranked, wanted)
            results = _take_diverse(
                dense_ranked,
                count,
                lam=None if trial is None else trial.mmr(),
                mmr_out=mmr_out,
            )
            page_best = _page_best_cosine(results, cosines)
            results, abstain_note = _cut_weak_page(
                results,
                page_best,
                dense_failed=dense_failed,
                query=content,
                floor=trial_floor,
            )
            payload = {
                "ok": True,
                "query": content,
                "mode": "hybrid",
                "project": project_label,
                "count": len(results),
                "results": results,
            }
            if wanted:
                payload["category"] = wanted
            if dense_failed:
                payload["note"] = "dense_unavailable"
            elif abstain_note:
                payload["note"] = abstain_note
            elif not wanted:
                payload["note"] = "bm25_no_match"
            elif not results:
                payload["note"] = "category_no_match"
            _note_graph_unavailable(payload, graph_ok)
            _attach_explain(payload, trial, page_best=page_best, mmr_out=mmr_out)
            _publish_hits(
                payload,
                results,
                scopes,
                content,
                moment,
                wanted,
                include_cold=cold,
                include_private=private,
            )
            _present_search(payload, budget=budget, query=content, mode="hybrid")
            return _finish_search(payload, started, "memory_search hybrid", scopes)

        results = _rrf_fuse(
            dense_ranked,
            bm25_scores,
            count,
            moment,
            content,
            include_cold=cold,
            include_private=private,
            entity_hits=entity_hits,
            category=wanted,
            trial=trial,
            mmr_out=mmr_out,
            tags=wanted_tags,
        )
        page_best = _page_best_cosine(results, cosines)
        results, abstain_note = _cut_weak_page(
            results,
            page_best,
            dense_failed=dense_failed,
            query=content,
            floor=trial_floor,
        )
        payload = {
            "ok": True,
            "query": content,
            "mode": "hybrid",
            "project": project_label,
            "count": len(results),
            "results": results,
        }
        if wanted:
            payload["category"] = wanted
            if not results:
                payload["note"] = "category_no_match"
        if dense_failed:
            payload["note"] = "dense_unavailable"
        elif abstain_note:
            payload["note"] = abstain_note
        _note_graph_unavailable(payload, graph_ok)
        _attach_explain(payload, trial, page_best=page_best, mmr_out=mmr_out)
        _publish_hits(
            payload,
            results,
            scopes,
            content,
            moment,
            wanted,
            include_cold=cold,
            include_private=private,
        )
        _present_search(payload, budget=budget, query=content, mode="hybrid")
        return _finish_search(payload, started, "memory_search hybrid", scopes)
    except Exception:
        return rt._internal_error(started, "memory_search")
    finally:
        _SEARCH_TIMING.reset(timing_token)
        graphiti_memory.close_search_pass(search_pass)


def _rewrite_triggered(payload: Mapping[str, Any]) -> bool:
    if payload.get("ok") is not True:
        return False
    if payload.get("note") == "no_relevant_match":
        return True
    gap = gap_log.classify(payload, rules=gap_log.Rules(rt.GAP_COSINE_MIN, rt.GAP_RRF_MIN))
    return gap is not None


def _deferred_search(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    token = _DEFER_FINISH.set(True)
    try:
        raw = _memory_search_core(**kwargs)
    finally:
        _DEFER_FINISH.reset(token)
    meta = raw.pop("_finish_meta", None)
    return raw, meta if isinstance(meta, dict) else None


def _finish_with_meta(
    payload: dict[str, Any],
    meta: Mapping[str, Any],
    started: float,
    rewrite_ms: float,
) -> dict[str, Any]:
    timing = meta.get("timing")
    label = str(meta.get("label") or "memory_search")
    scopes = meta.get("scopes") or ()
    if isinstance(timing, _SearchTiming):
        timing.rewrite_ms += rewrite_ms
        token = _SEARCH_TIMING.set(timing)
        try:
            return _finish_search(payload, started, label, scopes)
        finally:
            _SEARCH_TIMING.reset(token)
    return _finish_search(payload, started, label, scopes)


def _merge_multi_children(
    children: Sequence[Mapping[str, Any]], count: int
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    scores: dict[str, float] = {}
    for child in children:
        for rank, raw_item in enumerate(child.get("results") or []):
            item = dict(raw_item)
            point_id = str(item.get("id") or "")
            if not point_id:
                continue
            existing = merged.get(point_id)
            if existing is None:
                merged[point_id] = item
            else:
                sources = sorted(
                    set(existing.get("sources") or []) | set(item.get("sources") or [])
                )
                existing["sources"] = sources
            scores[point_id] = scores.get(point_id, 0.0) + 1.0 / (rt.HYBRID_RRF_K + rank + 1)
    ordered = sorted(
        merged.values(),
        key=lambda item: scores.get(str(item.get("id")), 0.0),
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    for item in ordered[:count]:
        entry = dict(item)
        entry["_rewrite_score"] = round(scores.get(str(entry.get("id")), 0.0), 6)
        results.append(entry)
    return results


def memory_search(
    query: str,
    project: str | None = None,
    limit: int = 8,
    include_global: bool = True,
    mode: str = "hybrid",
    category: str | None = None,
    as_of: str | None = None,
    include_cold: bool = False,
    include_private: bool = False,
    max_tokens: int = rt.MAX_TOKENS_DEFAULT,
    explain: bool = False,
    rrf_k: int | None = None,
    rrf_w_dense: float | None = None,
    rrf_w_bm25: float | None = None,
    rrf_w_entity: float | None = None,
    mmr_lambda: float | None = None,
    abstain_cosine_min: float | None = None,
    group: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    if not bool(getattr(rt, "QUERY_REWRITE", False)):
        return _memory_search_core(
            query,
            project=project,
            limit=limit,
            include_global=include_global,
            mode=mode,
            category=category,
            as_of=as_of,
            include_cold=include_cold,
            include_private=include_private,
            max_tokens=max_tokens,
            explain=explain,
            rrf_k=rrf_k,
            rrf_w_dense=rrf_w_dense,
            rrf_w_bm25=rrf_w_bm25,
            rrf_w_entity=rrf_w_entity,
            mmr_lambda=mmr_lambda,
            abstain_cosine_min=abstain_cosine_min,
            group=group,
            tags=tags,
        )
    started = time.perf_counter()
    kwargs: dict[str, Any] = {
        "project": project,
        "limit": limit,
        "include_global": include_global,
        "mode": mode,
        "category": category,
        "as_of": as_of,
        "include_cold": include_cold,
        "include_private": include_private,
        "max_tokens": max_tokens,
        "explain": explain,
        "rrf_k": rrf_k,
        "rrf_w_dense": rrf_w_dense,
        "rrf_w_bm25": rrf_w_bm25,
        "rrf_w_entity": rrf_w_entity,
        "mmr_lambda": mmr_lambda,
        "abstain_cosine_min": abstain_cosine_min,
        "group": group,
        "tags": tags,
    }
    raw, meta = _deferred_search(query=query, **kwargs)
    if meta is None:
        return raw
    if not _rewrite_triggered(raw):
        return _finish_with_meta(raw, meta, started, 0.0)
    content = (query or "").strip()
    if not content or len(content) > rt.MAX_QUERY_CHARS:
        return _finish_with_meta(raw, meta, started, 0.0)
    from app import query_rewrite

    rewrite_started = time.perf_counter()
    result = query_rewrite.rewrite_queries(content)
    rewrite_ms = (time.perf_counter() - rewrite_started) * 1000.0
    if result is None:
        raw["rewrite"] = {
            "applied": False,
            "elapsed_ms": round(rewrite_ms, 1),
            "reason": "unavailable",
        }
        return _finish_with_meta(raw, meta, started, rewrite_ms)
    base_info = {
        "mode": result.mode,
        "elapsed_ms": round(rewrite_ms, 1),
        "queries": list(result.queries),
    }
    if result.mode == "multi":
        candidates = [content, *[item for item in result.queries if item != content]]
        children: list[dict[str, Any]] = []
        child_meta: dict[str, Any] | None = None
        for candidate in candidates:
            child, found_meta = _deferred_search(**{**kwargs, "query": candidate})
            if found_meta is None or child.get("ok") is not True or not child.get("results"):
                continue
            children.append(child)
            if child_meta is None:
                child_meta = found_meta
        count = rt._bounded_int(limit, default=8, minimum=1, maximum=20) or 8
        merged = _merge_multi_children(children, count) if children else []
        if not merged:
            raw["rewrite"] = {**base_info, "applied": False}
            return _finish_with_meta(raw, meta, started, rewrite_ms)
        payload = dict(children[0])
        payload["results"] = merged
        payload["query"] = content
        payload["count"] = len(merged)
        payload["total"] = len(merged)
        payload.pop("related", None)
        payload["rewrite"] = {**base_info, "applied": True}
        budget, budget_error = rt._parse_max_tokens(max_tokens)
        if budget_error is None and budget is not None:
            _present_search(
                payload,
                budget=budget,
                query=content,
                mode=str(payload.get("mode") or mode),
            )
        return _finish_with_meta(payload, child_meta or meta, started, rewrite_ms)
    transformed = result.queries[0]
    child, child_meta = _deferred_search(**{**kwargs, "query": transformed})
    if child_meta is None or child.get("ok") is not True or not child.get("results"):
        raw["rewrite"] = {**base_info, "applied": False}
        return _finish_with_meta(raw, meta, started, rewrite_ms)
    child["query"] = content
    child["rewrite"] = {**base_info, "applied": True}
    return _finish_with_meta(child, child_meta, started, rewrite_ms)


memory_search.__doc__ = _memory_search_core.__doc__


def memory_brief(
    project: str | None = None,
    limit: int = 12,
    include_global: bool = True,
    as_of: str | None = None,
    include_cold: bool = True,
    offset: int = 0,
    max_tokens: int = rt.MAX_TOKENS_DEFAULT,
    group: str | None = None,
) -> dict[str, Any]:
    """Return recent high-value memories for the start of a task.

    Pass a git remote, SVN URL, or stable slug in project to include that repository.
    group reads that shared scope as well, after the project and before global.
    An absolute path still reads the old path scope. include_global=false returns
    only the project scope and then project is required.
    Ranking blends category weight with a recency half-life and a quality factor,
    so a two-week-old decision still outranks yesterday's trivia. A memory that was
    retrieved recently is boosted, down to 0.3x when it has gone unused. Core
    memories are returned separately and always included. Cold-tier memories stay
    visible here (unlike memory_search); include_cold is accepted for compatibility
    and ignored. as_of rewinds to memories that were still valid at that time.
    Keep this call cheap and do not repeat it on every turn.
    offset skips that many ranked memories and total reports the size of the whole
    ranked pool; both exist for the management UI paging through the list, not for
    normal agent calls. Staged facts are omitted. AI_MEMORY_REVIEW_GATE defaults off;
    when it is on, pending and rejected review rows are omitted too. Each memory
    includes confidence
    (null when unset) and grounded_in when it has an episode_id.
    max_tokens (default 1000, hard cap 1200) applies only to memories, in rank order.
    A workflow with two failures and no successes is left out of memories. Core
    slots are not counted against the budget; they stay within AI_MEMORY_CORE_MAX_CHARS.
    Core entries use reason core_pinned. total stays the ranked pool size after
    folding; count is the number of memories actually returned. truncated and
    omitted report the cut.
    Daily summaries are omitted from memories. A memory that shares a core slot's
    canonical key is omitted too, and its id is appended to that slot's folded_ids.
    Within one category, two memories both carrying stored vectors fold when their
    cosine is at least 0.94: the higher rank_score stays, and the other id is
    appended to its folded_ids. Folding only changes this response. It does not
    write Qdrant and does not embed. A topic card stays in memories and is not
    cosine-folded into a same-category fact.
    """
    started = time.perf_counter()
    try:
        budget, budget_error = rt._parse_max_tokens(max_tokens)
        if budget_error or budget is None:
            return rt._finish(
                {
                    "ok": False,
                    "error": budget_error or "max_tokens must be an integer between 1 and 1200",
                },
                started,
                "memory_brief",
            )
        body, label = _memory_brief_body(
            project=project,
            limit=limit,
            include_global=include_global,
            as_of=as_of,
            include_cold=include_cold,
            offset=offset,
            group=group,
        )
        if body.get("ok") is True:
            if bool(getattr(rt, "BRIEF_COMPRESS", False)):
                from app import brief_compress

                body = brief_compress.apply(body, budget)
            body = _present_brief(body, budget)
        return rt._finish(body, started, label)
    except Exception:
        return rt._internal_error(started, "memory_brief")


def _item_canonical_key(item: Mapping[str, Any]) -> str:
    """Stored key when the point has one; otherwise the key of the text shown."""
    stored = item.get("canonical_key")
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    user_id = item.get("_user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        user_id = None
    return policy.canonical_key(user_id, str(item.get("memory") or ""))


def _append_folded(item: dict[str, Any], point_id: str) -> None:
    if not point_id or point_id == str(item.get("id") or ""):
        return
    folded = item.get("folded_ids")
    if not isinstance(folded, list):
        folded = []
        item["folded_ids"] = folded
    if point_id not in folded:
        folded.append(point_id)


def _brief_fold_vectors(items: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    """Stored vectors for categories that can actually pair. No embed call.

    No client, or any retrieve error, yields an empty map so cosine folding is
    skipped. Same-key folding does not use this map.
    """
    counts: dict[str, int] = {}
    for item in items:
        category = str(item.get("category") or "")
        counts[category] = counts.get(category, 0) + 1
    ids = [
        str(item.get("id") or "")
        for item in items
        if counts.get(str(item.get("category") or ""), 0) > 1 and str(item.get("id") or "")
    ]
    if not ids or rt.QDRANT_CLIENT is None:
        return {}
    found: dict[str, list[float]] = {}
    for start in range(0, len(ids), 128):
        batch = ids[start : start + 128]
        try:
            points = rt.QDRANT_CLIENT.retrieve(
                collection_name=rt.COLLECTION,
                ids=batch,
                with_payload=True,
                with_vectors=True,
            )
        except Exception:
            rt.logger.warning("brief fold retrieve failed; skipping cosine fold", exc_info=True)
            return {}
        for point in points or []:
            vector = _as_vector(getattr(point, "vector", None))
            if vector is not None:
                found[str(point.id)] = vector
    return found


def _fold_same_category(
    items: Sequence[dict[str, Any]], vectors: Mapping[str, Sequence[float]]
) -> list[dict[str, Any]]:
    """Fold a later memory into the higher-ranked same-category neighbor.

    A missing vector never folds. Similarity is not transitive: a memory folds
    only into a neighbor that is still in the page, so a near miss stays.
    A topic card stays on the page and is not a fold host or a fold guest.
    """
    if not vectors:
        return list(items)
    kept: list[dict[str, Any]] = []
    by_category: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if policy.is_topic_card(item):
            kept.append(item)
            continue
        category = str(item.get("category") or "")
        point_id = str(item.get("id") or "")
        vector = vectors.get(point_id)
        host: dict[str, Any] | None = None
        best_rank: float | None = None
        if vector is not None:
            for earlier in by_category.get(category, ()):
                earlier_vector = vectors.get(str(earlier.get("id") or ""))
                if earlier_vector is None:
                    continue
                cosine = cosine_similarity(vector, earlier_vector)
                if cosine is None or cosine < policy.BRIEF_FOLD_COSINE:
                    continue
                rank = float(earlier.get("rank_score") or 0)
                if best_rank is None or rank > best_rank:
                    best_rank = rank
                    host = earlier
        if host is not None and point_id:
            _append_folded(host, point_id)
            continue
        kept.append(item)
        by_category.setdefault(category, []).append(item)
    return kept


def _fold_brief_memories(
    cores: Sequence[dict[str, Any]], ordered: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop summaries, attach same-key facts to a core, then cosine-fold the rest."""
    core_by_key: dict[str, dict[str, Any]] = {}
    for core in cores:
        core_by_key.setdefault(_item_canonical_key(core), core)
    kept: list[dict[str, Any]] = []
    for item in ordered:
        if policy.is_summary_layer(item):
            continue
        point_id = str(item.get("id") or "")
        owner = core_by_key.get(_item_canonical_key(item))
        if owner is not None and point_id:
            _append_folded(owner, point_id)
            continue
        kept.append(item)
    return _fold_same_category(kept, _brief_fold_vectors(kept))


def _memory_brief_body(
    project: str | None = None,
    limit: int = 12,
    include_global: bool = True,
    as_of: str | None = None,
    include_cold: bool = True,
    offset: int = 0,
    group: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Rank a brief page without the text budget. Graph seeds use this path."""
    del include_cold  # brief is the always-visible surface; cold does not apply
    count = rt._bounded_int(limit, default=12, minimum=1, maximum=30)
    if count is None:
        return {"ok": False, "error": "limit must be an integer between 1 and 30"}, "memory_brief"
    start = rt._bounded_int(offset, default=0, minimum=0, maximum=100_000)
    if start is None:
        return {
            "ok": False,
            "error": "offset must be an integer between 0 and 100000",
        }, "memory_brief"
    users, ref, scope_error = rt._read_scopes(project, include_global=include_global, group=group)
    if scope_error:
        return {"ok": False, "error": scope_error}, "memory_brief"
    moment, as_of_error = policy.parse_as_of(as_of)
    if as_of_error:
        return {"ok": False, "error": as_of_error}, "memory_brief"

    cache_key = json.dumps(
        {
            "users": [(user_id, scope) for user_id, scope in users],
            "limit": count,
            "offset": start,
            "as_of": None if moment is None else moment.isoformat(),
        },
        sort_keys=True,
    )
    # Historical reads are rare and their key space is unbounded; do not cache them.
    cache_enabled = rt.BRIEF_CACHE_TTL > 0 and moment is None
    if cache_enabled:
        now = time.monotonic()
        with rt._BRIEF_CACHE_LOCK:
            cached = rt._BRIEF_CACHE.get(cache_key)
            if cached and now - cached[0] <= rt.BRIEF_CACHE_TTL:
                return dict(cached[1]), "memory_brief cached"

    collected: list[dict[str, Any]] = []
    for user_id, scope in users:
        collected.extend(_scope_items(user_id, scope, as_of=moment, include_cold=True))

    # Keep a core even when a fact uses the same sentence. Text dedupe used to
    # drop whichever copy scrolled second, so the slot could vanish.
    identified = [item for item in rt._dedupe(collected) if item.get("memory")]
    cores = [item for item in identified if item.get("core")]
    slot_order = {name: index for index, name in enumerate(policy.CORE_SLOTS)}
    cores.sort(key=lambda item: slot_order.get(str(item.get("slot") or "who"), len(slot_order)))
    ranked = rt._dedupe_by_text(
        [
            item
            for item in identified
            if not item.get("core")
            and not policy.is_summary_layer(item)
            and not policy.workflow_recheck(item)
        ]
    )
    for item in ranked:
        item["rank_score"] = round(_brief_rank(item), 4)
        if item.get("last_accessed_at"):
            factor = policy.access_factor(
                rt._parse_ts(item.get("last_accessed_at")), half_life_days=rt.ACCESS_HALF_LIFE
            )
            item["access_factor"] = round(factor, 3)
            item["rank_score"] = round(item["rank_score"] * factor, 4)
    ordered = sorted(ranked, key=lambda item: item["rank_score"], reverse=True)
    ordered = _fold_brief_memories(cores, ordered)
    results = ordered[start : start + count]
    body = {
        "ok": True,
        "project": None if ref is None else ref.label,
        "count": len(results),
        "total": len(ordered),
        "offset": start,
        "core": cores,
        "memories": results,
    }
    if cache_enabled:
        with rt._BRIEF_CACHE_LOCK:
            rt._BRIEF_CACHE[cache_key] = (time.monotonic(), dict(body))
            while len(rt._BRIEF_CACHE) > rt.BRIEF_CACHE_MAX:
                oldest = min(rt._BRIEF_CACHE.items(), key=lambda entry: entry[1][0])[0]
                rt._BRIEF_CACHE.pop(oldest, None)
    return body, "memory_brief"


def memory_graph(
    project: str | None = None,
    limit: int = 8,
    include_global: bool = True,
    as_of: str | None = None,
    group: str | None = None,
) -> dict[str, Any]:
    """Brief memories plus the graph neighborhood of those seeds.

    Seeds are the brief page and its core slots, at most 12 ids, with no query
    tokens. Cold memories stay visible, matching brief. Private memories stay
    out of both lists. An empty neighborhood omits `related`. Ids listed only in
    folded_ids are not added back into memories.
    """
    started = time.perf_counter()
    try:
        count = rt._bounded_int(limit, default=8, minimum=1, maximum=20)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 20"},
                started,
                "memory_graph",
            )
        brief, _label = _memory_brief_body(
            project=project,
            limit=count,
            include_global=include_global,
            as_of=as_of,
            group=group,
        )
        if brief.get("ok") is not True:
            return rt._finish(
                {"ok": False, "error": brief.get("error") or "internal error; see service logs"},
                started,
                "memory_graph",
            )
        memories = [item for item in (brief.get("memories") or []) if isinstance(item, dict)]
        cores = [item for item in (brief.get("core") or []) if isinstance(item, dict)]
        ordered_ids = [
            str(item.get("id") or "") for item in (*memories, *cores) if str(item.get("id") or "")
        ]
        payload: dict[str, Any] = {
            "ok": True,
            "project": brief.get("project"),
            "count": len(memories),
            "memories": memories,
        }
        if ordered_ids:
            users, _ref, scope_error = rt._read_scopes(
                project, include_global=include_global, group=group
            )
            moment, as_of_error = policy.parse_as_of(as_of)
            if users and not scope_error and not as_of_error:
                related = _graph_related(
                    users,
                    "",
                    moment,
                    None,
                    set(ordered_ids),
                    seed_ids=ordered_ids,
                    include_cold=True,
                    include_private=False,
                )
                if related:
                    payload["related"] = related
        return rt._finish(payload, started, "memory_graph")
    except Exception:
        return rt._internal_error(started, "memory_graph")


def _newest_graph_memories(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        items,
        key=lambda item: rt._parse_ts(item.get("updated_at")) or _MISSING_UPDATED,
        reverse=True,
    )
    return list(rt._dedupe_by_text(rt._dedupe(ordered)))[:_ENTITY_MEMORY_CAP]


def memory_graph_overview(
    project: str | None = None,
    limit: int = 8,
    offset: int = 0,
    include_global: bool = True,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Entity degree page. Each entity includes at most five newest memories.

    `enabled` is false when Neo4j is not configured. A configured graph that
    cannot be read returns `enabled` false and `note` `graph_unavailable`.
    Memories follow the search related rules: private and cold stay out.
    """
    started = time.perf_counter()
    try:
        count = rt._bounded_int(limit, default=8, minimum=1, maximum=50)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 50"},
                started,
                "memory_graph_overview",
            )
        start = rt._bounded_int(offset, default=0, minimum=0, maximum=100_000)
        if start is None:
            return rt._finish(
                {"ok": False, "error": "offset must be an integer between 0 and 100000"},
                started,
                "memory_graph_overview",
            )
        users, ref, scope_error = rt._read_scopes(project, include_global=include_global)
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_graph_overview")
        moment, as_of_error = policy.parse_as_of(as_of)
        if as_of_error:
            return rt._finish({"ok": False, "error": as_of_error}, started, "memory_graph_overview")
        payload: dict[str, Any] = {
            "ok": True,
            "project": None if ref is None else ref.label,
            "limit": count,
            "offset": start,
            "total": 0,
            "count": 0,
            "entities": [],
            "links": [],
        }
        if not rt.GRAPH.enabled:
            payload["enabled"] = False
            return rt._finish(payload, started, "memory_graph_overview")
        page = rt.GRAPH.overview(
            [user_id for user_id, _scope in users],
            limit=count,
            offset=start,
        )
        status = page.get("status") if isinstance(page, dict) else None
        if status == "disabled":
            payload["enabled"] = False
            return rt._finish(payload, started, "memory_graph_overview")
        if status != "ok":
            payload["enabled"] = False
            payload["note"] = "graph_unavailable"
            return rt._finish(payload, started, "memory_graph_overview")
        rows = [row for row in (page.get("entities") or []) if isinstance(row, dict)]
        fact_ids: list[str] = []
        for row in rows:
            fact_ids.extend(str(fact_id) for fact_id in (row.get("fact_ids") or []) if fact_id)
        loaded = {
            str(item.get("id") or ""): item
            for item in _load_graph_memories(
                fact_ids,
                users,
                moment,
                include_cold=False,
                include_private=False,
            )
            if item.get("id")
        }
        entities: list[dict[str, Any]] = []
        for row in rows:
            user_id = str(row.get("user_id") or "")
            memories = _newest_graph_memories(
                [
                    loaded[str(fact_id)]
                    for fact_id in (row.get("fact_ids") or [])
                    if str(fact_id) in loaded
                ]
            )
            try:
                degree = int(row.get("degree") or 0)
            except (TypeError, ValueError):
                degree = 0
            try:
                score = float(row.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            entities.append(
                {
                    "name": str(row.get("name") or ""),
                    "key": str(row.get("key") or ""),
                    "user_id": user_id,
                    "scope": rt._scope_of({"user_id": user_id}),
                    "degree": degree,
                    "score": score,
                    "memories": memories,
                }
            )
        links: list[dict[str, Any]] = []
        for row in (page.get("links") or []) if isinstance(page, dict) else []:
            if not isinstance(row, dict):
                continue
            link: dict[str, Any] = {}
            for key in ("user_id", "source", "target", "source_name", "target_name", "relation"):
                value = row.get(key)
                if isinstance(value, str):
                    link[key] = value
            if not link.get("source") or not link.get("target"):
                continue
            labels = [str(value) for value in (row.get("labels") or []) if isinstance(value, str)]
            fact_ids = [
                str(value)
                for value in (row.get("fact_ids") or [])
                if isinstance(value, str) and value
            ]
            try:
                strength = max(0, int(row.get("strength") or 0))
            except (TypeError, ValueError):
                strength = len(fact_ids)
            link["labels"] = labels[:8]
            link["fact_ids"] = fact_ids[:64]
            link["strength"] = strength
            links.append(link)
        payload["enabled"] = True
        try:
            payload["total"] = max(0, int(page.get("total") or 0))
        except (TypeError, ValueError):
            payload["total"] = 0
        payload["count"] = len(entities)
        payload["entities"] = entities
        payload["links"] = links[:200]
        return rt._finish(payload, started, "memory_graph_overview")
    except Exception:
        return rt._internal_error(started, "memory_graph_overview")


def memory_list(
    project: str | None = None,
    limit: int = 20,
    offset: int = 0,
    category: str | None = None,
    include_global: bool = True,
    as_of: str | None = None,
    include_cold: bool = False,
    include_private: bool = False,
    include_staged: bool = False,
    group: str | None = None,
    all_projects: bool = False,
    tags: list[str] | None = None,
    keyword: str | None = None,
) -> dict[str, Any]:
    """List stored memories, optionally filtered by project, category, tags, and text.

    category, tags, and keyword are applied before paging; every listed tag must be
    present, and keyword matches a case-insensitive substring of memory text.

    include_global=false lists only the project scope. all_projects=true lists
    every project and group scope in one result set (and global unless
    include_global=false), ignoring project and group. Superseded, expired, and
    cold-tier memories are omitted unless include_cold=true. Private memories
    are omitted unless include_private=true. Staged facts are omitted unless
    include_staged=true. Use offset with
    limit to page through scopes larger than 100.
    """
    started = time.perf_counter()
    try:
        count = rt._bounded_int(limit, default=20, minimum=1, maximum=100)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 100"},
                started,
                "memory_list",
            )
        skip = rt._bounded_int(offset, default=0, minimum=0, maximum=100_000)
        if skip is None:
            return rt._finish(
                {"ok": False, "error": "offset must be an integer between 0 and 100000"},
                started,
                "memory_list",
            )
        if all_projects:
            users: list[tuple[str, str]] = []
            ref = None
            scope_error = None
        else:
            users, ref, scope_error = rt._read_scopes(
                project, include_global=include_global, group=group
            )
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_list")
        moment, as_of_error = policy.parse_as_of(as_of)
        if as_of_error:
            return rt._finish({"ok": False, "error": as_of_error}, started, "memory_list")
        project_label = None if ref is None else ref.label

        wanted, category_error = rt._optional_category(category)
        if category_error:
            return rt._finish({"ok": False, "error": category_error}, started, "memory_list")
        wanted_tags, tags_error = rt._optional_tags(tags)
        if tags_error:
            return rt._finish({"ok": False, "error": tags_error}, started, "memory_list")
        cold = bool(include_cold)
        private = bool(include_private)
        staged = bool(include_staged)
        collected: list[dict[str, Any]] = []
        if all_projects:
            collected.extend(
                _all_scope_items(
                    wanted,
                    moment,
                    include_global=include_global,
                    include_cold=cold,
                    include_private=private,
                    include_staged=staged,
                )
            )
        else:
            for user_id, scope in users:
                collected.extend(
                    _scope_items(
                        user_id,
                        scope,
                        wanted,
                        moment,
                        include_cold=cold,
                        include_private=private,
                        include_staged=staged,
                    )
                )

        if wanted:
            collected = [item for item in collected if item.get("category") == wanted]
        if wanted_tags:
            collected = _filter_tags(collected, wanted_tags)
        keyword_text = (keyword or "").strip()
        if keyword_text:
            needle = keyword_text.casefold()
            collected = [
                item
                for item in collected
                if needle in str(item.get("memory") or "").casefold()
            ]
        ordered = sorted(
            rt._dedupe(collected),
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )
        total = len(ordered)
        results = ordered[skip : skip + count]
        payload: dict[str, Any] = {
            "ok": True,
            "project": project_label,
            "count": len(results),
            "total": total,
            "offset": skip,
            "results": results,
        }
        if wanted:
            payload["category"] = wanted
        if wanted_tags:
            payload["tags"] = wanted_tags
        if keyword_text:
            payload["keyword"] = keyword_text
        return rt._finish(payload, started, "memory_list")
    except Exception:
        return rt._internal_error(started, "memory_list")


def _timeline_excerpt(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= _TIMELINE_EXCERPT:
        return flat
    return flat[: _TIMELINE_EXCERPT - 1] + "…"


def _timeline_scroll(user_id: str, room: int) -> tuple[dict[str, dict[str, Any]], int, bool]:
    """Payloads in one scope, including superseded and expired rows. Skips private."""
    found: dict[str, dict[str, Any]] = {}
    if room <= 0 or rt.QDRANT_CLIENT is None or rt.VECTOR_STORE != "qdrant":
        return found, 0, False
    must = [rt.models.FieldCondition(key="user_id", match=rt.models.MatchValue(value=user_id))]
    scroll_filter = rt.models.Filter(must=must)
    offset = None
    examined = 0
    while examined < room:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=min(256, room - examined),
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            examined += 1
            payload = dict(point.payload or {})
            if not policy.is_private(payload):
                found[str(point.id)] = payload
            if examined >= room:
                break
        if offset is None or examined >= room:
            return found, examined, offset is not None and examined >= room
    return found, examined, True


def _timeline_chains(nodes: Mapping[str, Mapping[str, Any]]) -> list[list[str]]:
    seen: set[str] = set()
    chains: list[list[str]] = []
    for point_id in nodes:
        if point_id in seen:
            continue
        ordered = policy.walk_version_chain(point_id, nodes, max_depth=32)
        if not ordered:
            ordered = [point_id]
        seen.update(ordered)
        chains.append(ordered)
    return chains


def memory_timeline(
    project: str | None = None,
    limit: int = 40,
    include_global: bool = True,
    as_of: str | None = None,
    entity: str | None = None,
    group: str | None = None,
) -> dict[str, Any]:
    """Version chains in a scope, marked active at `as_of`.

    Superseded and expired rows stay in the chain. Private rows stay out.
    `entity` keeps a chain when any version's text contains that string.
    The scan stops at 2000 points and sets `truncated`. Nothing is written.
    """
    started = time.perf_counter()
    try:
        count = rt._bounded_int(limit, default=40, minimum=1, maximum=80)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 80"},
                started,
                "memory_timeline",
            )
        needle = " ".join((entity or "").casefold().split())
        if len(needle) > 80:
            return rt._finish(
                {"ok": False, "error": "entity must be at most 80 characters"},
                started,
                "memory_timeline",
            )
        users, ref, scope_error = rt._read_scopes(
            project, include_global=include_global, group=group
        )
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_timeline")
        moment, as_of_error = policy.parse_as_of(as_of)
        if as_of_error:
            return rt._finish({"ok": False, "error": as_of_error}, started, "memory_timeline")
        nodes: dict[str, dict[str, Any]] = {}
        scopes: dict[str, str] = {}
        scanned = 0
        truncated = False
        room = _TIMELINE_SCAN
        for user_id, scope in users:
            found, examined, more = _timeline_scroll(user_id, room)
            scanned += examined
            room -= examined
            for point_id, payload in found.items():
                nodes[point_id] = payload
                scopes[point_id] = scope
            if more:
                truncated = True
                break
            if room <= 0:
                break
        chains = [
            ordered
            for ordered in _timeline_chains(nodes)
            if _timeline_matches(ordered, nodes, needle)
        ]

        def _stamp(point_id: str) -> datetime:
            payload = nodes[point_id]
            return (
                policy.parse_ts(payload.get("created_at"))
                or policy.parse_ts(payload.get("valid_from"))
                or _MISSING_UPDATED
            )

        chains.sort(key=lambda ordered: _stamp(ordered[-1]), reverse=True)
        total = len(chains)
        page = chains[:count]
        earliest: datetime | None = None
        latest: datetime | None = None
        rendered: list[dict[str, Any]] = []
        for ordered in page:
            versions: list[dict[str, Any]] = []
            active_id = None
            for point_id in reversed(ordered):
                if not policy.is_hidden(nodes[point_id], as_of=moment):
                    active_id = point_id
                    break
            for point_id in ordered:
                payload = nodes[point_id]
                created = policy.parse_ts(payload.get("created_at"))
                if created is not None:
                    earliest = created if earliest is None else min(earliest, created)
                    latest = created if latest is None else max(latest, created)
                versions.append(
                    _timeline_version(point_id, payload, scopes.get(point_id, ""), moment)
                )
            rendered.append(
                {
                    "id": ordered[0],
                    "active_id": active_id,
                    "versions": versions,
                }
            )
        payload_out: dict[str, Any] = {
            "ok": True,
            "project": None if ref is None else ref.label,
            "entity": needle,
            "as_of": as_of,
            "scanned": scanned,
            "truncated": truncated,
            "total": total,
            "count": len(rendered),
            "earliest": None if earliest is None else earliest.isoformat(),
            "latest": None if latest is None else latest.isoformat(),
            "chains": rendered,
        }
        if rt.QDRANT_CLIENT is None or rt.VECTOR_STORE != "qdrant":
            payload_out["note"] = "qdrant_unavailable"
        return rt._finish(payload_out, started, "memory_timeline")
    except Exception:
        return rt._internal_error(started, "memory_timeline")


def _timeline_matches(
    ordered: Sequence[str], nodes: Mapping[str, Mapping[str, Any]], needle: str
) -> bool:
    if not needle:
        return True
    for point_id in ordered:
        text = " ".join(rt._payload_text(nodes[point_id]).casefold().split())
        if needle in text:
            return True
    return False


def _timeline_version(
    point_id: str, payload: Mapping[str, Any], scope: str, moment: datetime | None
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": point_id,
        "excerpt": _timeline_excerpt(rt._payload_text(payload)),
        "created_at": payload.get("created_at"),
        "category": payload.get("category"),
        "scope": scope,
        "active": not policy.is_hidden(payload, as_of=moment),
    }
    for key in ("valid_from", "valid_to", "invalid_at", "supersedes", "superseded_by"):
        if payload.get(key):
            item[key] = payload.get(key)
    return item


def memory_get(memory_id: str) -> dict[str, Any]:
    """Fetch one memory by id, including expired, superseded, or cold records."""
    started = time.perf_counter()
    try:
        if not (memory_id or "").strip():
            return rt._finish(
                {"ok": False, "error": "memory_id is required"}, started, "memory_get"
            )
        wanted = memory_id.strip()
        if rt.usable_point_id(wanted):
            point = rt._load_point(wanted)
        elif rt.is_uuid_prefix(wanted):
            # Accept a short UUID prefix used as an in-text cross-reference and
            # resolve it to the unique full id; ambiguous / unknown prefixes get
            # a clear error instead of a Qdrant 400 traceback.
            resolved, candidates = rt.resolve_id_prefix(wanted)
            if resolved is None:
                if candidates:
                    return rt._finish(
                        {
                            "ok": False,
                            "error": (
                                "memory_id prefix is ambiguous; use a longer prefix or the full id"
                            ),
                            "candidates": candidates,
                        },
                        started,
                        "memory_get",
                    )
                return rt._finish({"ok": False, "error": "memory not found"}, started, "memory_get")
            point = rt._load_point(resolved)
        else:
            point = rt._load_point(wanted)
        if point is None:
            return rt._finish({"ok": False, "error": "memory not found"}, started, "memory_get")
        payload = point.payload or {}
        item = rt._payload_item(str(point.id), None, payload, rt._scope_of(payload))
        result: dict[str, Any] = {
            "ok": True,
            "found": True,
            "active": not rt._is_hidden(payload),
            "memory": item,
        }
        prev = policy.link_id(payload.get("supersedes"))
        nxt = policy.link_id(payload.get("superseded_by"))
        if prev:
            result["version_prev"] = prev
        if nxt:
            result["version_next"] = nxt
        return rt._finish(result, started, "memory_get")
    except Exception:
        return rt._internal_error(started, "memory_get")


def _load_version_nodes(start_id: str) -> dict[str, Mapping[str, Any]]:
    """Follow supersedes / superseded_by links and load payloads for the chain."""
    nodes: dict[str, Mapping[str, Any]] = {}
    frontier = [start_id]
    while frontier and len(nodes) < rt.VERSION_CHAIN_MAX:
        current = frontier.pop(0)
        if current in nodes:
            continue
        point = rt._load_point(current)
        if point is None:
            continue
        payload = point.payload or {}
        nodes[current] = payload
        for key in ("supersedes", "superseded_by"):
            linked = policy.link_id(payload.get(key))
            if linked and linked not in nodes:
                frontier.append(linked)
    return nodes


def memory_history(memory_id: str, limit: int = 32) -> dict[str, Any]:
    """Walk the supersedes / superseded_by chain for one memory.

    Returns versions oldest→newest. Cold and superseded points are included so
    the full history stays readable. Does not change storage_tier.
    """
    started = time.perf_counter()
    try:
        wanted = (memory_id or "").strip()
        if not wanted:
            return rt._finish(
                {"ok": False, "error": "memory_id is required"}, started, "memory_history"
            )
        count = rt._bounded_int(limit, default=rt.VERSION_CHAIN_MAX, minimum=1, maximum=64)
        if count is None:
            return rt._finish(
                {"ok": False, "error": "limit must be an integer between 1 and 64"},
                started,
                "memory_history",
            )
        nodes = _load_version_nodes(wanted)
        if wanted not in nodes:
            return rt._finish({"ok": False, "error": "memory not found"}, started, "memory_history")
        ordered = policy.walk_version_chain(wanted, nodes, max_depth=count)
        versions: list[dict[str, Any]] = []
        for point_id in ordered:
            payload = nodes[point_id]
            item = rt._payload_item(point_id, None, payload, rt._scope_of(payload))
            item["active"] = not rt._is_hidden(payload)
            versions.append(item)
        active_id = next(
            (item["id"] for item in versions if item.get("active")),
            versions[-1]["id"] if versions else wanted,
        )
        return rt._finish(
            {
                "ok": True,
                "memory_id": wanted,
                "active_id": active_id,
                "count": len(versions),
                "versions": versions,
            },
            started,
            "memory_history",
        )
    except Exception:
        return rt._internal_error(started, "memory_history")
