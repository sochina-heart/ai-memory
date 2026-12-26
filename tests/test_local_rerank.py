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
