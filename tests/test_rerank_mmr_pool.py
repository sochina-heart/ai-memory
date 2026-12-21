"""重排只改前 N 条并给 MMR 保留完整候选池。"""

from __future__ import annotations

import time
from typing import Any

import pytest

from app import ai_memory_mcp, local_rerank
from app import ai_memory_runtime as rt
from app import ai_memory_search as search_mod
from tests.fakes import World


def _fill(world: World, count: int = 16) -> list[str]:
    ids: list[str] = []
    for index in range(count):
        point_id = f"p{index:02d}"
        text = f"qdrant node{index:02d} listens on port {6100 + index} in datacenter{index:02d}"
        world.add(point_id, text, score=0.99 - index * 0.01, category="fact", kind="fact")
        ids.append(point_id)
    return ids


def test_rerank_top_n_smaller_than_limit_still_returns_full_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill(world, 16)
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "ONNX_RERANK_TOP_N", 2)
    monkeypatch.setattr(rt, "MMR_LAMBDA", 1.0)
    seen: list[tuple[list[str], int | None]] = []

    def fake_rerank(
        query: str, items: list[dict[str, Any]], *, top_n: int | None = None
    ) -> list[dict[str, Any]]:
        assert query == "qdrant"
        seen.append(([str(item["id"]) for item in items], top_n))
        ranked = []
        for index, item in enumerate(reversed(items)):
            entry = dict(item)
            entry["_rerank_score"] = 0.99 - index * 0.1
            ranked.append(entry)
        return ranked

    monkeypatch.setattr(local_rerank, "rerank_items", fake_rerank)
    result = ai_memory_mcp.memory_search("qdrant", mode="hybrid", limit=8)
    assert result["ok"] is True
    assert len(result["results"]) == 8
    assert seen and len(seen[0][0]) == 2 and seen[0][1] == 2
    ids = [str(item["id"]) for item in result["results"]]
    assert ids[:2] == list(reversed(seen[0][0]))
    assert len(set(ids)) == 8


def test_rerank_orders_first_n_outside_stays_rrf_and_mmr_pool_uses_tail(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = [
        {"id": f"p{index}", "memory": f"distinct fact number {index} with token{index}"}
        for index in range(10)
    ]
    monkeypatch.setattr(rt, "MMR_LAMBDA", 1.0)
    monkeypatch.setattr(rt, "ONNX_RERANK", False)
    baseline = search_mod._rrf_fuse(dense, {}, 10, query="q")
    baseline_ids = [str(item["id"]) for item in baseline]
    assert baseline_ids == [f"p{index}" for index in range(10)]

    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "ONNX_RERANK_TOP_N", 3)
    seen_inputs: list[list[str]] = []

    def fake_rerank(
        query: str, items: list[dict[str, Any]], *, top_n: int | None = None
    ) -> list[dict[str, Any]]:
        assert query == "q"
        seen_inputs.append([str(item["id"]) for item in items])
        order = list(reversed(items[: int(top_n or len(items))]))
        return [
            {**item, "_rerank_score": round(0.9 - index * 0.1, 3)}
            for index, item in enumerate(order)
        ]

    monkeypatch.setattr(local_rerank, "rerank_items", fake_rerank)
    reranked = search_mod._rrf_fuse(dense, {}, 10, query="q")
    ids = [str(item["id"]) for item in reranked]
    assert seen_inputs == [["p0", "p1", "p2"]]
    assert ids[:3] == ["p2", "p1", "p0"]
    assert ids[3:] == ["p3", "p4", "p5", "p6", "p7", "p8", "p9"]
    scores = [float(item["_rerank_score"]) for item in reranked[:3]]
    assert scores == sorted(scores, reverse=True)

    # MMR pool reaches past N: a near-copy at rank 2 is replaced by a tail fact.
    world2 = World()
    monkeypatch.setattr(rt, "QDRANT_CLIENT", world2.qdrant)
    monkeypatch.setattr(rt, "memory", world2.memory)
    monkeypatch.setattr(rt, "GRAPH", world2.graph)
    monkeypatch.setattr(rt, "HYBRID_CACHE", rt._HybridIndexCache())
    world2.add(
        "dup-a",
        "Qdrant listens on port 6333 on the server",
        score=0.99,
        category="fact",
        kind="fact",
    )
    world2.add(
        "dup-b",
        "Qdrant listens on port 6333 on the server box",
        score=0.98,
        category="fact",
        kind="fact",
    )
    world2.add(
        "other",
        "Nightly backup target is WebDAV under data backups",
        score=0.9,
        category="fact",
        kind="fact",
    )
    for index in range(4):
        world2.add(
            f"noise{index}",
            f"unrelated qdrant archive note number {index} with distinct record {700 + index}",
            score=0.8 - index * 0.01,
            category="fact",
            kind="fact",
        )
    monkeypatch.setattr(rt, "ONNX_RERANK_TOP_N", 2)
    monkeypatch.setattr(rt, "MMR_LAMBDA", 0.7)

    def fake_rerank_small(
        query: str, items: list[dict[str, Any]], *, top_n: int | None = None
    ) -> list[dict[str, Any]]:
        del query, top_n
        by_id = {str(item["id"]): item for item in items}
        ranked = []
        if "dup-a" in by_id:
            ranked.append({**by_id["dup-a"], "_rerank_score": 0.99})
        if "dup-b" in by_id:
            ranked.append({**by_id["dup-b"], "_rerank_score": 0.05})
        return ranked

    monkeypatch.setattr(local_rerank, "rerank_items", fake_rerank_small)
    picked = ai_memory_mcp.memory_search("qdrant", mode="hybrid", limit=2)
    ids2 = [str(item["id"]) for item in picked["results"]]
    assert len(ids2) == 2, ids2
    assert "other" in ids2, ids2


def test_rerank_failure_timeout_disable_and_non_hybrid_modes_keep_behavior(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = [
        {"id": f"p{index}", "memory": f"distinct fact number {index} with token{index}"}
        for index in range(8)
    ]
    monkeypatch.setattr(rt, "MMR_LAMBDA", 0.7)
    monkeypatch.setattr(rt, "ONNX_RERANK", False)
    baseline = search_mod._rrf_fuse(dense, {}, 4, query="q")
    baseline_ids = [str(item["id"]) for item in baseline]

    calls: list[float] = []

    def none_rerank(*args: Any, **kwargs: Any) -> None:
        calls.append(time.perf_counter())
        return None

    def boom_rerank(*args: Any, **kwargs: Any) -> None:
        calls.append(time.perf_counter())
        raise TimeoutError("rerank timeout")

    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    for fake in (none_rerank, boom_rerank):
        calls.clear()
        monkeypatch.setattr(local_rerank, "rerank_items", fake)
        result = search_mod._rrf_fuse(dense, {}, 4, query="q")
        assert [str(item["id"]) for item in result] == baseline_ids
        assert calls

    called: list[str] = []
    monkeypatch.setattr(
        local_rerank, "rerank_items", lambda *args, **kwargs: called.append("x") or None
    )
    _fill(world, 8)
    semantic = ai_memory_mcp.memory_search("qdrant", mode="semantic", limit=4)
    keyword = ai_memory_mcp.memory_search("qdrant", mode="keyword", limit=4)
    assert semantic["ok"] is True and keyword["ok"] is True
    assert called == []
