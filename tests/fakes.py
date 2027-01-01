"""Shared fakes and the `world` fixture for MCP tool tests (memory store + Qdrant)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client import models

from app import ai_memory_runtime, policy, scope_field


def _patch_hub(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Patch mutable runtime state on the runtime hub tests exercise directly."""
    monkeypatch.setattr(ai_memory_runtime, name, value)


# --- fakes -----------------------------------------------------------------


def _is_empty_payload(payload: dict[str, Any], key: str) -> bool:
    """Qdrant IsEmpty: missing field, null, or an empty array. Empty strings stay."""
    if key not in payload:
        return True
    value = payload.get(key)
    return value is None or value == [] or value == {}


def _order_stamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        return policy.parse_ts(value)
    return None


def _range_matches(condition: Any, payload: dict[str, Any]) -> bool:
    rng = condition.range
    left = _order_stamp(payload.get(getattr(condition, "key", None)))
    if left is None:
        return False
    checks = (
        (rng.gt, lambda item, bound: item > bound),
        (rng.gte, lambda item, bound: item >= bound),
        (rng.lt, lambda item, bound: item < bound),
        (rng.lte, lambda item, bound: item <= bound),
    )
    for bound, compare in checks:
        if bound is None:
            continue
        right = _order_stamp(bound)
        if right is None or not compare(left, right):
            return False
    return True


def _condition_matches(condition: Any, payload: dict[str, Any]) -> bool:
    if isinstance(condition, models.IsEmptyCondition):
        return _is_empty_payload(payload, condition.is_empty.key)
    if isinstance(condition, models.IsNullCondition):
        key = condition.is_null.key
        return key in payload and payload.get(key) is None
    if getattr(condition, "range", None) is not None and getattr(condition, "match", None) is None:
        return _range_matches(condition, payload)
    match = getattr(condition, "match", None)
    value = payload.get(getattr(condition, "key", None))
    if isinstance(match, models.MatchValue):
        return value == match.value
    if isinstance(match, models.MatchAny):
        return value in (match.any or [])
    return True


def _clause_matches(condition: Any, payload: dict[str, Any]) -> bool:
    if isinstance(condition, models.Filter):
        return _filter_matches(condition, payload)
    return _condition_matches(condition, payload)


def _filter_matches(flt: Any, payload: dict[str, Any]) -> bool:
    """Mirror the subset of Qdrant filter semantics these tools actually build.

    `must` is mandatory. A nested filter is required, which is how `_text_match_filter`
    keeps its hash OR from being treated as optional. A top-level `should` is only
    consulted when there is no `must`, matching the quirk the nested form avoids.
    """
    must = getattr(flt, "must", None) or []
    should = getattr(flt, "should", None) or []
    must_not = getattr(flt, "must_not", None) or []
    for condition in must:
        if not _clause_matches(condition, payload):
            return False
    for condition in must_not:
        if _clause_matches(condition, payload):
            return False
    if should and not must:
        return any(_clause_matches(item, payload) for item in should)
    return True


class Point:
    def __init__(
        self, point_id: str, payload: dict[str, Any], vector: list[float] | None = None
    ) -> None:
        self.id = point_id
        self.payload = payload
        self.vector = vector


class FakeQdrant:
    def __init__(self, world: World) -> None:
        self.world = world
        self.fail_scroll = False
        self.fail_collection = False
        self.collection_info: Any | None = None
        self.collection_reads: list[str] = []
        self.scrolls = 0
        self.created: list[str] = []
        self.upserts = 0
        self.payload_indexes: list[str] = []

    def get_collections(self) -> Any:
        return SimpleNamespace(
            collections=[SimpleNamespace(name=name) for name in sorted(self.world.collections)]
        )

    def get_collection(self, collection_name: str) -> Any:
        self.collection_reads.append(collection_name)
        if self.fail_collection:
            raise RuntimeError("qdrant is down")
        if self.collection_info is not None:
            return self.collection_info
        return SimpleNamespace(
            points_count=len(self.world.points),
            indexed_vectors_count=0,
            segments_count=1,
        )

    def create_collection(self, *, collection_name: str, vectors_config: Any) -> None:
        assert vectors_config.size == ai_memory_runtime.EMBED_DIMS
        self.world.collections.add(collection_name)
        self.created.append(collection_name)

    def create_payload_index(
        self,
        *,
        collection_name: str,
        field_name: str,
        field_schema: Any = None,
        wait: bool = True,
    ) -> None:
        del collection_name, field_schema, wait
        self.payload_indexes.append(field_name)

    def upsert(self, *, collection_name: str, points: list[Any], wait: bool = False) -> None:
        del collection_name
        self.world.waits.append(("upsert", wait))
        for point in points:
            self.world.points[str(point.id)] = dict(point.payload or {})
            self.world.vectors[str(point.id)] = list(point.vector)
            self.upserts += 1

    def scroll(
        self,
        *,
        collection_name: str,
        scroll_filter: Any = None,
        limit: int = 10,
        offset: Any = None,
        with_payload: bool = True,
        with_vectors: bool = False,
        order_by: Any = None,
    ) -> tuple[list[Point], Any]:
        self.scrolls += 1
        if self.fail_scroll:
            raise RuntimeError("qdrant is down")
        rows = [
            Point(point_id, dict(payload))
            for point_id, payload in self.world.points.items()
            if scroll_filter is None or _filter_matches(scroll_filter, payload)
        ]
        if order_by is not None:
            key = order_by if isinstance(order_by, str) else order_by.key
            rows.sort(key=lambda row: str(row.payload.get(key) or ""))
            direction = getattr(order_by, "direction", None)
            if getattr(direction, "value", direction) == "desc":
                rows.reverse()
            return rows[:limit], None
        start = int(offset or 0)
        page = rows[start : start + limit]
        following = start + limit if start + limit < len(rows) else None
        return page, following

    def retrieve(
        self,
        *,
        collection_name: str,
        ids: list[str],
        with_payload: bool = True,
        with_vectors: bool = False,
    ) -> list[Point]:
        return [
            Point(
                point_id,
                dict(self.world.points[point_id]),
                vector=list(self.world.vectors[point_id])
                if with_vectors and point_id in self.world.vectors
                else None,
            )
            for point_id in ids
            if point_id in self.world.points
        ]

    def set_payload(
        self,
        *,
        collection_name: str,
        payload: dict[str, Any],
        points: list[str],
        wait: bool = False,
    ) -> None:
        del collection_name
        self.world.waits.append(("set_payload", wait))
        for point_id in points:
            self.world.points[point_id].update(payload)

    def delete(
        self,
        *,
        collection_name: str,
        points_selector: Any = None,
        wait: bool = False,
    ) -> None:
        del collection_name
        self.world.waits.append(("delete", wait))
        points = getattr(points_selector, "points", None) or []
        for point_id in points:
            self.world.points.pop(str(point_id), None)

    def batch_update_points(
        self,
        *,
        collection_name: str,
        update_operations: list[Any],
        wait: bool = True,
        ordering: Any = None,
    ) -> None:
        """Mirror the real client so `_reinforce` / `store.update` exercise batch paths."""
        del collection_name, ordering
        self.world.waits.append(("batch_update_points", wait))
        for operation in update_operations:
            if getattr(operation, "set_payload", None) is not None:
                self.world.batch_update_operation_order.append("SetPayload")
            elif getattr(operation, "update_vectors", None) is not None:
                self.world.batch_update_operation_order.append("UpdateVectors")
            update_vectors = getattr(operation, "update_vectors", None)
            if update_vectors is not None:
                for point in getattr(update_vectors, "points", None) or []:
                    point_id = getattr(point, "id", None)
                    vector = getattr(point, "vector", None)
                    if point_id is None or vector is None:
                        continue
                    self.world.vectors[str(point_id)] = list(vector)
                continue
            set_payload = getattr(operation, "set_payload", None)
            if set_payload is None:
                raise AssertionError(f"unsupported update operation: {operation!r}")
            for point_id in set_payload.points:
                self.world.points[point_id].update(set_payload.payload)

    def delete_payload(
        self,
        *,
        collection_name: str,
        keys: list[str],
        points: list[str],
        wait: bool = False,
    ) -> None:
        del collection_name
        self.world.waits.append(("delete_payload", wait))
        for point_id in points:
            for key in keys:
                self.world.points[point_id].pop(key, None)

    def update_vectors(
        self, *, collection_name: str, points: list[Any], wait: bool = False
    ) -> None:
        del collection_name
        self.world.waits.append(("update_vectors", wait))
        for point in points:
            point_id = getattr(point, "id", None)
            vector = getattr(point, "vector", None)
            if point_id is None or vector is None:
                continue
            self.world.vectors[str(point_id)] = list(vector)


class FakeEmbedder:
    def embed(self, text: str, action: str) -> list[float]:
        return [0.01] * ai_memory_runtime.EMBED_DIMS


class FakeVectorStore:
    def __init__(self, world: World) -> None:
        self.world = world

    def search(
        self,
        query: str,
        vector: list[float],
        limit: int,
        filters: dict[str, Any],
        with_vectors: bool = False,
    ) -> list[dict[str, Any]]:
        del query, vector
        allowed = scope_field.filter_values(filters)
        if isinstance(allowed, dict):
            allowed = set(allowed.get("in") or [])
        elif allowed:
            allowed = {allowed}
        rows = []
        for point_id, payload in self.world.points.items():
            if allowed is not None and scope_field.payload_scope(payload) not in allowed:
                continue
            row: dict[str, Any] = {
                "id": point_id,
                "score": self.world.scores.get(point_id, 0.0),
                "payload": dict(payload),
            }
            if with_vectors and point_id in self.world.vectors:
                row["vector"] = list(self.world.vectors[point_id])
            rows.append(row)
        rows.sort(key=lambda row: row["score"], reverse=True)
        return rows[:limit]


class FakeMemory:
    def __init__(self, world: World) -> None:
        self.world = world
        self.add_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.delete_calls: list[str] = []
        self.embedding_model = FakeEmbedder()
        self.vector_store = FakeVectorStore(world)

    def add(
        self,
        messages: list[dict[str, str]],
        *,
        user_id: str,
        metadata: dict[str, Any] | None = None,
        expiration_date: str | None = None,
        vector: list[float] | None = None,
    ) -> dict[str, Any]:
        del vector
        text = messages[0]["content"]
        memory_id = f"srv{len(self.add_calls) + 1}"
        self.add_calls.append(
            {
                "id": memory_id,
                "text": text,
                "user_id": user_id,
                "metadata": dict(metadata or {}),
                "expiration_date": expiration_date,
            }
        )
        stored = {"scope_id": user_id, "data": text, **(metadata or {})}
        scope_field.normalize_payload(stored, default=user_id)
        self.world.points[memory_id] = stored
        return {"results": [{"id": memory_id, "memory": text, "event": "ADD"}]}

    def update(
        self,
        *,
        memory_id: str,
        text: str | None = None,
        metadata: dict[str, Any] | None = None,
        expiration_date: Any = "unset",
        vector: list[float] | None = None,
    ) -> dict[str, Any]:
        del vector
        call = {"memory_id": memory_id, "text": text, "metadata": metadata}
        if expiration_date != "unset":
            call["expiration_date"] = expiration_date
        self.update_calls.append(call)
        payload = self.world.points.setdefault(memory_id, {})
        if text is not None:
            payload["data"] = text
        payload.update(metadata or {})
        return {"message": "Memory updated successfully!"}

    def delete(self, *, memory_id: str) -> dict[str, Any]:
        self.delete_calls.append(memory_id)
        self.world.points.pop(memory_id, None)
        return {"message": "Memory deleted successfully!"}

    def search(
        self, query: str, filters: dict[str, Any] | None = None, top_k: int = 8
    ) -> dict[str, Any]:
        allowed = scope_field.filter_values(filters)
        rows = [
            {
                "id": point_id,
                "memory": payload.get("data", ""),
                "score": self.world.scores.get(point_id, 0.0),
                "metadata": dict(payload),
            }
            for point_id, payload in self.world.points.items()
            if allowed is None or scope_field.payload_scope(payload) == allowed
        ]
        rows.sort(key=lambda row: row["score"], reverse=True)
        return {"results": rows[:top_k]}

    def get_all(self, filters: dict[str, Any] | None = None, top_k: int = 100) -> dict[str, Any]:
        return self.search("", filters, top_k)


class FakeGraph:
    enabled = True

    def connected(self) -> bool:
        return self.enabled

    def __init__(self) -> None:
        self.related: list[str] = []
        self.upserts: list[dict[str, Any]] = []
        self.superseded: list[dict[str, Any]] = []
        self.touched: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.restored: list[dict[str, Any]] = []
        self.overview_calls: list[dict[str, Any]] = []
        self.overview_result: dict[str, Any] = {"status": "ok", "total": 0, "entities": []}

    def related_ids(
        self,
        user_ids: list[str],
        tokens: list[str],
        seed_ids: list[str],
        *,
        limit: int = 8,
    ) -> list[str]:
        return list(self.related)

    def overview(
        self,
        user_ids: list[str],
        *,
        limit: int = 8,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.overview_calls.append({"user_ids": list(user_ids), "limit": limit, "offset": offset})
        if not self.enabled:
            return {"status": "disabled"}
        return self.overview_result

    def upsert(self, **kwargs: Any) -> None:
        self.upserts.append(kwargs)

    def supersede(self, **kwargs: Any) -> None:
        self.superseded.append(kwargs)

    def cite(self, **kwargs: Any) -> None:
        self.touched.append({"cite": kwargs})

    def touch(self, **kwargs: Any) -> None:
        self.touched.append(kwargs)

    def delete(self, memory_id: str) -> None:
        self.deleted.append(memory_id)

    def retarget(self, **kwargs: Any) -> None:
        self.touched.append({"retarget": kwargs})

    def export(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "nodes": [], "relationships": []}

    def restore(self, document: dict[str, Any]) -> tuple[int, int]:
        self.restored.append(document)
        return len(document.get("nodes") or []), len(document.get("relationships") or [])


class World:
    def __init__(self) -> None:
        self.points: dict[str, dict[str, Any]] = {}
        self.scores: dict[str, float] = {}
        self.vectors: dict[str, list[float]] = {}
        self.collections: set[str] = set()
        self.waits: list[tuple[str, bool]] = []
        self.batch_update_operation_order: list[str] = []
        self.qdrant = FakeQdrant(self)
        self.graph = FakeGraph()
        self.memory = FakeMemory(self)
        self.distilled: list[tuple[str, str]] = []

    def add(
        self,
        point_id: str,
        text: str,
        *,
        user_id: str = "global",
        score: float = 0.0,
        **extra: Any,
    ) -> str:
        payload: dict[str, Any] = {
            "scope_id": user_id,
            "data": text,
            "hash": hashlib.md5(text.encode("utf-8")).hexdigest(),
            "norm_hash": policy.text_digest(text),
        }
        payload.update(extra)
        scope_field.normalize_payload(payload, default=user_id)
        self.points[point_id] = payload
        self.scores[point_id] = score
        return point_id

    def record_distill(self, user_id: str, memory_id: str) -> None:
        self.distilled.append((user_id, memory_id))


class FakeLLM:
    def __init__(self) -> None:
        self.responses: list[str] = []
        self.calls: list[list[dict[str, str]]] = []

    def generate_response(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        if self.responses:
            return self.responses.pop(0)
        return "NONE"


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, tmp_path) -> World:
    ai_memory_runtime.EMBED_CACHE.clear()
    built = World()
    _patch_hub(monkeypatch, "QDRANT_CLIENT", built.qdrant)
    _patch_hub(monkeypatch, "memory", built.memory)
    _patch_hub(monkeypatch, "GRAPH", built.graph)
    _patch_hub(monkeypatch, "HYBRID_CACHE", ai_memory_runtime._HybridIndexCache())
    _patch_hub(monkeypatch, "VECTOR_STORE", "qdrant")
    _patch_hub(monkeypatch, "DEDUPE_ENABLED", True)
    _patch_hub(monkeypatch, "WRITE_LOCK_TIMEOUT", 5.0)
    _patch_hub(monkeypatch, "_COLD_SCROLL_OFFSET", None)
    _patch_hub(monkeypatch, "_BACKFILL_SCROLL_OFFSET", None)
    _patch_hub(monkeypatch, "_EVOLVE_UNSTAMPED_OFFSET", None)
    _patch_hub(monkeypatch, "_EVOLVE_STAMPED_AFTER", None)
    _patch_hub(monkeypatch, "TALLY", False)
    monkeypatch.setattr("app.ai_memory_background._evolve_order_broken", False)
    monkeypatch.setattr("app.ai_memory_background._tally_next", 0.0)
    monkeypatch.setattr("app.ai_memory_background._summary_walk_day", None)
    monkeypatch.setattr("app.ai_memory_background._summary_walk_buckets", None)
    from app import collection_scan

    collection_scan.reset()
    _patch_hub(monkeypatch, "_enqueue_distill", built.record_distill)
    _patch_hub(
        monkeypatch,
        "RERANK",
        __import__("app.rerank", fromlist=["RerankStore"]).RerankStore(tmp_path / "rerank.json"),
    )
    built.memory.llm = FakeLLM()
    return built
