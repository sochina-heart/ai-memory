"""Unit tests for the self-hosted memory store helpers."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from qdrant_client import models

from app import store
from tests.fakes import FakeEmbedder, FakeQdrant, World


def test_user_ids_filter_none() -> None:
    assert store._user_ids_filter(None) is None


def test_user_ids_filter_single_string() -> None:
    flt = store._user_ids_filter("global")
    assert isinstance(flt, models.Filter)
    assert len(flt.must) == 1
    condition = flt.must[0]
    assert isinstance(condition, models.Filter)
    keys = {item.key for item in condition.should or []}
    assert keys == {"scope_id", "user_id"}
    assert all(
        isinstance(item.match, models.MatchValue) and item.match.value == "global"
        for item in condition.should or []
    )


def test_user_ids_filter_in_list() -> None:
    flt = store._user_ids_filter({"in": ["a", "b"]})
    assert isinstance(flt, models.Filter)
    condition = flt.must[0]
    assert isinstance(condition, models.Filter)
    matches = [item.match for item in condition.should or []]
    assert all(isinstance(match, models.MatchAny) and match.any == ["a", "b"] for match in matches)


def test_user_ids_filter_in_single_collapses_to_value() -> None:
    flt = store._user_ids_filter({"in": ["only"]})
    condition = flt.must[0]
    assert isinstance(condition, models.Filter)
    assert all(
        isinstance(item.match, models.MatchValue) and item.match.value == "only"
        for item in condition.should or []
    )


def test_user_ids_filter_empty_in_is_none() -> None:
    assert store._user_ids_filter({"in": []}) is None


def test_post_json_retries_retryable_status(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self._payload = payload or {}
            self.content = b"{}" if payload is not None else b""
            self.text = "{}" if payload is not None else ""
            self.request = httpx.Request("POST", "http://example.test/embeddings")

        def json(self) -> dict[str, Any]:
            return self._payload

    class FakeClient:
        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            del url, kwargs
            attempts.append(1)
            if len(attempts) < 3:
                return FakeResponse(429)
            return FakeResponse(200, {"ok": True})

    monkeypatch.setattr(store, "_http_client", lambda: FakeClient())
    monkeypatch.setattr(store.time, "sleep", lambda _delay: None)

    payload = store._post_json(
        "http://example.test/embeddings", "key", {"input": "hi"}, timeout=1.0
    )

    assert payload == {"ok": True}
    assert len(attempts) == 3


def test_update_only_sets_changed_payload_keys() -> None:
    world = World()
    world.points["m1"] = {
        "user_id": "global",
        "data": "old",
        "hash": "abc",
        "distilled_on": "keep-me",
        "last_accessed_at": "keep-me-too",
    }
    world.vectors["m1"] = [0.1, 0.2]
    memory = store.MemoryStore(
        client=world.qdrant,
        collection="ai-memory",
        embedder=FakeEmbedder(),  # type: ignore[arg-type]
        llm=object(),  # type: ignore[arg-type]
    )

    memory.update(memory_id="m1", text="new text")

    assert world.points["m1"]["data"] == "new text"
    assert world.points["m1"]["distilled_on"] == "keep-me"
    assert world.points["m1"]["last_accessed_at"] == "keep-me-too"
    assert ("batch_update_points", True) in world.waits
    assert world.batch_update_operation_order == ["SetPayload", "UpdateVectors"]


def test_update_clear_expiration_delete_payload_waits(world: World) -> None:
    world.points["m1"] = {
        "user_id": "global",
        "data": "keep text",
        "expiration_date": "2026-12-01",
    }
    world.vectors["m1"] = [0.1, 0.2]
    memory = store.MemoryStore(
        client=world.qdrant,
        collection="ai-memory",
        embedder=FakeEmbedder(),  # type: ignore[arg-type]
        llm=object(),  # type: ignore[arg-type]
    )

    memory.update(memory_id="m1", expiration_date=None)

    assert "expiration_date" not in world.points["m1"]
    assert ("delete_payload", True) in world.waits


class _UpsertOnlyQdrant:
    def __init__(self, inner: FakeQdrant) -> None:
        self._inner = inner

    def retrieve(self, **kwargs: Any) -> Any:
        return self._inner.retrieve(**kwargs)

    def set_payload(self, **kwargs: Any) -> None:
        self._inner.set_payload(**kwargs)

    def upsert(self, **kwargs: Any) -> None:
        self._inner.upsert(**kwargs)


def test_update_fallback_preserves_distilled_on() -> None:
    world = World()
    world.points["m1"] = {
        "user_id": "global",
        "data": "old",
        "distilled_on": "keep-me",
    }
    world.vectors["m1"] = [0.1, 0.2]
    client = _UpsertOnlyQdrant(world.qdrant)
    memory = store.MemoryStore(
        client=client,
        collection="ai-memory",
        embedder=FakeEmbedder(),  # type: ignore[arg-type]
        llm=object(),  # type: ignore[arg-type]
    )

    memory.update(memory_id="m1", text="new text")

    assert world.points["m1"]["data"] == "new text"
    assert world.points["m1"]["distilled_on"] == "keep-me"
    assert ("upsert", True) in world.waits


def test_retry_after_is_capped() -> None:
    assert store._bounded_retry_delay(0.5, "86400") == store._MAX_RETRY_AFTER
    assert store._bounded_retry_delay(0.5, "1") == 1.0
    assert store._bounded_retry_delay(0.5, "nope") == 0.5
