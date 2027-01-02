"""Local ONNX rerank: fallback behaviour, ordering and search integration."""

from __future__ import annotations

import logging
import time
from typing import Any

import pytest

from app import ai_memory_mcp, local_rerank
from app import ai_memory_runtime as rt
from tests.fakes import World

_SEARCH_LOG = "ai-memory-mcp"


def test_model_ready_requires_model_and_tokenizer(tmp_path) -> None:
    assert local_rerank.model_ready("") is False
    assert local_rerank.model_ready(tmp_path) is False
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    assert local_rerank.model_ready(tmp_path) is False
    (tmp_path / "model_int8.onnx").write_text("x", encoding="utf-8")
    assert local_rerank.model_ready(tmp_path) is True


def test_rerank_service_orders_candidates_and_records_scores() -> None:
    class FakeModel:
        name = "fake.onnx"

        def score_pairs(self, query: str, docs: list[str]) -> list[float]:
            assert query == "q"
            return [0.1, 0.9, 0.5][: len(docs)]

    service = local_rerank.RerankService(FakeModel())
    items = [
        {"id": "a", "memory": "one"},
        {"id": "b", "memory": "two"},
        {"id": "c", "memory": "three"},
    ]
    ranked = service.rerank("q", items, top_n=3, timeout_ms=1000)
    assert ranked is not None
    assert [item["id"] for item in ranked] == ["b", "c", "a"]
    assert ranked[0]["_rerank_score"] == 0.9
    assert "_rerank_score" not in items[0]


def test_rerank_service_timeout_and_failure_return_none() -> None:
    class SlowModel:
        name = "slow.onnx"

        def score_pairs(self, query: str, docs: list[str]) -> list[float]:
            del query, docs
            time.sleep(0.2)
            return [1.0]

    service = local_rerank.RerankService(SlowModel())
    assert service.rerank("q", [{"id": "a", "memory": "one"}], top_n=1, timeout_ms=20) is None

    class BrokenModel:
        name = "broken.onnx"

        def score_pairs(self, query: str, docs: list[str]) -> list[float]:
            del query, docs
            raise RuntimeError("boom")

    broken = local_rerank.RerankService(BrokenModel())
    assert broken.rerank("q", [{"id": "a", "memory": "one"}], top_n=1, timeout_ms=1000) is None


def test_search_reranks_pool_and_keeps_rrf_when_disabled(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.7)
    world.add("p3", "unrelated noise", score=0.6)
    monkeypatch.setattr(rt, "ONNX_RERANK", False)
    baseline = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert [item["id"] for item in baseline["results"]] == ["p1", "p2"]

    calls: list[list[str]] = []

    def fake_rerank(
        query: str, items: list[dict[str, Any]], *, top_n: int | None = None
    ) -> list[dict[str, Any]]:
        del query, top_n
        calls.append([str(item["id"]) for item in items])
        time.sleep(0.005)
        ranked = []
        for position, item in enumerate(reversed(items)):
            entry = dict(item)
            entry["_rerank_score"] = float(len(items) - position)
            ranked.append(entry)
        return ranked

    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(local_rerank, "rerank_items", fake_rerank)
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        reranked = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert calls and len(calls[0]) >= 2
    assert [item["id"] for item in reranked["results"]] == ["p3", "p2"]
    lines = [
        record.getMessage()
        for record in caplog.records
        if "memory_search hybrid timing" in record.getMessage()
    ]
    assert lines and "rerank_ms=" in lines[-1]
    assert float(lines[-1].split("rerank_ms=")[1].split()[0]) > 0


def test_search_falls_back_to_rrf_order_when_rerank_returns_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.4)
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(local_rerank, "rerank_items", lambda *args, **kwargs: None)
    result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert [item["id"] for item in result["results"]] == ["p1", "p2"]


def test_rerank_does_not_apply_to_keyword_or_semantic(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    called = {"count": 0}

    def fake_rerank(*args: Any, **kwargs: Any) -> None:
        called["count"] += 1
        return None

    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(local_rerank, "rerank_items", fake_rerank)
    ai_memory_mcp.memory_search("qdrant", mode="semantic", limit=2)
    ai_memory_mcp.memory_search("6333", mode="keyword", limit=2)
    assert called["count"] == 0


class _CountingModel:
    name = "counting.onnx"

    def __init__(self, scores: list[float] | None = None) -> None:
        self.calls = 0
        self.scores = scores or [0.1, 0.9, 0.5]

    def score_pairs(self, query: str, docs: list[str]) -> list[float]:
        del query
        self.calls += 1
        return self.scores[: len(docs)]


def _cache_items() -> list[dict[str, Any]]:
    return [
        {"id": "a", "memory": "one", "score": 0.1},
        {"id": "b", "memory": "two", "score": 0.2},
        {"id": "c", "memory": "three", "score": 0.3},
    ]


def test_rerank_cache_off_by_default_runs_model_every_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_CACHE", False)
    model = _CountingModel()
    service = local_rerank.RerankService(model)
    first = service.rerank("q", _cache_items(), top_n=3, timeout_ms=1000)
    second = service.rerank("q", _cache_items(), top_n=3, timeout_ms=1000)
    assert model.calls == 2
    assert first == second
    stats = service.cache_stats()
    assert stats["hits"] == 0 and stats["skipped"] == 2


def test_rerank_cache_hit_skips_model_and_rebuilds_current_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_CACHE", True)
    monkeypatch.setattr(rt, "RERANK_CACHE_TTL", 60)
    monkeypatch.setattr(rt, "RERANK_CACHE_MAX", 8)
    model = _CountingModel()
    service = local_rerank.RerankService(model)
    first = service.rerank("q", _cache_items(), top_n=3, timeout_ms=1000)
    second = service.rerank("q", _cache_items(), top_n=3, timeout_ms=1000)
    assert model.calls == 1
    assert first == second
    assert [item["id"] for item in second] == ["b", "c", "a"]
    changed = [{**item, "score": 9.0} for item in _cache_items()]
    third = service.rerank("q", changed, top_n=3, timeout_ms=1000)
    assert model.calls == 1
    assert third[0]["id"] == "b" and third[0]["score"] == 9.0
    stats = service.cache_stats()
    assert stats["hits"] == 2 and stats["misses"] == 1 and stats["size"] == 1


def test_rerank_cache_key_tracks_query_candidates_and_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_CACHE", True)
    monkeypatch.setattr(rt, "RERANK_CACHE_TTL", 60)
    monkeypatch.setattr(rt, "RERANK_CACHE_MAX", 8)
    model = _CountingModel()
    service = local_rerank.RerankService(model)
    items = _cache_items()
    service.rerank("q", items, top_n=3, timeout_ms=1000)
    service.rerank("q2", items, top_n=3, timeout_ms=1000)
    service.rerank("q", items[:2], top_n=2, timeout_ms=1000)
    changed_text = [{**item, "memory": item["memory"] + "!"} for item in items]
    service.rerank("q", changed_text, top_n=3, timeout_ms=1000)
    reordered = [items[1], items[0], items[2]]
    service.rerank("q", reordered, top_n=3, timeout_ms=1000)
    assert model.calls == 5
    assert service.cache_stats()["hits"] == 0


def test_rerank_cache_expires_and_evicts_lru(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(local_rerank, "_clock", lambda: now[0])
    monkeypatch.setattr(rt, "RERANK_CACHE", True)
    monkeypatch.setattr(rt, "RERANK_CACHE_TTL", 10)
    monkeypatch.setattr(rt, "RERANK_CACHE_MAX", 2)
    model = _CountingModel()
    service = local_rerank.RerankService(model)
    items = _cache_items()
    service.rerank("q1", items, top_n=3, timeout_ms=1000)
    service.rerank("q1", items, top_n=3, timeout_ms=1000)
    now[0] += 11
    service.rerank("q1", items, top_n=3, timeout_ms=1000)
    stats = service.cache_stats()
    assert model.calls == 2
    assert stats["hits"] == 1 and stats["expired"] == 1
    service.rerank("q2", items, top_n=3, timeout_ms=1000)
    service.rerank("q3", items, top_n=3, timeout_ms=1000)
    assert service.cache_stats()["evictions"] >= 1
    assert service.cache_stats()["size"] <= 2
    service.rerank("q2", items, top_n=3, timeout_ms=1000)
    assert model.calls == 4


def test_rerank_cache_does_not_store_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "RERANK_CACHE", True)
    monkeypatch.setattr(rt, "RERANK_CACHE_TTL", 60)
    monkeypatch.setattr(rt, "RERANK_CACHE_MAX", 8)
    items = _cache_items()
    broken = _CountingModel()

    def fail(query: str, docs: list[str]) -> list[float]:
        del query, docs
        broken.calls += 1
        raise RuntimeError("boom")

    monkeypatch.setattr(broken, "score_pairs", fail)
    service = local_rerank.RerankService(broken)
    assert service.rerank("q", items, top_n=3, timeout_ms=1000) is None
    assert service.rerank("q", items, top_n=3, timeout_ms=1000) is None
    assert broken.calls == 2
    assert service.cache_stats()["fallbacks"] == 2
    assert service.cache_stats()["size"] == 0

    healthy = _CountingModel()
    service = local_rerank.RerankService(healthy)
    assert service.rerank("q", items, top_n=3, timeout_ms=1000) is not None
    assert service.rerank("q", items, top_n=3, timeout_ms=1000) is not None
    assert healthy.calls == 1
    assert service.cache_stats()["hits"] == 1


def test_search_repeated_query_hits_rerank_cache(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    model = _CountingModel(scores=[0.2, 0.8])
    service = local_rerank.RerankService(model)
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_CACHE", True)
    monkeypatch.setattr(rt, "RERANK_CACHE_TTL", 60)
    monkeypatch.setattr(rt, "RERANK_CACHE_MAX", 8)
    monkeypatch.setattr(local_rerank, "get_service", lambda: service)
    first = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    second = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert model.calls == 1
    assert [item["id"] for item in first["results"]] == ["p2", "p1"]
    assert [item["id"] for item in second["results"]] == ["p2", "p1"]
    assert service.cache_stats()["hits"] >= 1


def test_rerank_cache_status_and_runtime_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import secret_store

    fields = {
        f["name"]: f
        for f in secret_store.field_views(
            "runtime", ["rerank_cache", "rerank_cache_ttl", "rerank_cache_max"]
        )
    }
    assert fields["rerank_cache"]["input"] == "bool"
    assert fields["rerank_cache_ttl"]["low"] == 1 and fields["rerank_cache_ttl"]["high"] == 3600
    assert fields["rerank_cache_max"]["low"] == 1 and fields["rerank_cache_max"]["high"] == 4096

    saved = {name: value for name, value in vars(rt).items() if name.isupper()}
    try:
        monkeypatch.delenv("AI_MEMORY_RERANK_CACHE", raising=False)
        monkeypatch.delenv("AI_MEMORY_RERANK_CACHE_TTL", raising=False)
        monkeypatch.delenv("AI_MEMORY_RERANK_CACHE_MAX", raising=False)
        rt.reload_operator_switches()
        assert rt.RERANK_CACHE is False
        assert rt.RERANK_CACHE_TTL == 60 and rt.RERANK_CACHE_MAX == 128
        monkeypatch.setenv("AI_MEMORY_RERANK_CACHE", "1")
        monkeypatch.setenv("AI_MEMORY_RERANK_CACHE_TTL", "15")
        monkeypatch.setenv("AI_MEMORY_RERANK_CACHE_MAX", "32")
        rt.reload_operator_switches()
        assert rt.RERANK_CACHE is True
        assert rt.RERANK_CACHE_TTL == 15 and rt.RERANK_CACHE_MAX == 32
    finally:
        for name, value in saved.items():
            setattr(rt, name, value)

    status = local_rerank.status()
    assert status["cache"]["enabled"] is bool(rt.RERANK_CACHE)
    assert status["cache"]["ttl_s"] == rt.RERANK_CACHE_TTL
    assert "hits" in status["cache"] and "expired" in status["cache"]
