"""O6 实体召回进 RRF：第三路融合、跳数、图不可用与过滤。"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search
from app import graph as graph_mod
from app import graphiti_memory as gm
from tests.fakes import World


class _EntityGraph:
    """记录 related_channel 调用的假图，不连 Neo4j，也不读正式环境库。"""

    enabled = True

    def __init__(self, ids: Any = (), *, ok: bool = True, raises: bool = False) -> None:
        self.ids = list(ids)
        self.ok = ok
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def connected(self) -> bool:
        return self.enabled

    def related_channel(
        self,
        user_ids: list[str],
        tokens: list[str],
        seed_ids: list[str],
        *,
        limit: int = 8,
        hops: int = 1,
    ) -> tuple[list[str], bool]:
        self.calls.append(
            {
                "user_ids": list(user_ids),
                "tokens": list(tokens),
                "seed_ids": list(seed_ids),
                "limit": limit,
                "hops": hops,
            }
        )
        if self.raises:
            raise RuntimeError("graph read failed")
        # 故意忽略 limit：让调用方自己截断，才能测到 _ENTITY_RRF_CAP。
        return list(self.ids), self.ok

    def related_ids(
        self,
        user_ids: list[str],
        tokens: list[str],
        seed_ids: list[str],
        *,
        limit: int = 8,
    ) -> list[str]:
        # 真实 MemoryGraph.related_ids 的默认跳数就是 1。
        found, _ok = self.related_channel(user_ids, tokens, seed_ids, limit=limit, hops=1)
        return found


@pytest.fixture()
def pure_rrf(monkeypatch: pytest.MonkeyPatch) -> None:
    """公式测试关掉重排、重打分和 MMR，只留下 RRF 算术。"""
    monkeypatch.setattr(rt, "MMR_LAMBDA", 1.0)
    monkeypatch.setattr(rt, "_rescore", lambda item, key: None)
    monkeypatch.setattr(ai_memory_search, "_layer_bias", lambda items, query: None)


def _point(point_id: str) -> dict[str, Any]:
    return {"id": point_id, "memory": f"distinct text for {point_id}"}


# --- 融合公式 --------------------------------------------------------------


def test_entity_only_hit_fills_after_every_dense_hit(pure_rrf: None) -> None:
    dense = [_point(f"d{i}") for i in range(5)]

    out = ai_memory_search._rrf_fuse(dense, {}, 10, entity_hits=[(0, _point("entity-only"))])

    score = {item["id"]: item["rrf_score"] for item in out}
    k = rt.HYBRID_RRF_K
    assert score["entity-only"] == pytest.approx(rt.HYBRID_W_ENTITY / (k + 1), abs=1e-6)
    assert score["d4"] == pytest.approx(rt.HYBRID_W_DENSE / (k + 5), abs=1e-6)
    # A fuzzy entity hit must not tie a dense hit: it only fills after them.
    assert score["entity-only"] < score["d4"]
    ids = [item["id"] for item in out]
    assert ids.index("entity-only") > ids.index("d4")


def test_three_way_hit_sums_scores_and_sources(pure_rrf: None) -> None:
    shared = _point("shared")

    out = ai_memory_search._rrf_fuse([shared], {"shared": 1.0}, 10, entity_hits=[(0, dict(shared))])

    item = next(row for row in out if row["id"] == "shared")
    k = rt.HYBRID_RRF_K
    weight = rt.HYBRID_W_DENSE + rt.HYBRID_W_BM25 + rt.HYBRID_W_ENTITY
    assert item["sources"] == ["bm25", "dense", "entity"]
    assert item["rrf_score"] == pytest.approx(weight / (k + 1), abs=1e-6)


def test_only_first_eight_entity_ids_enter_rrf(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _EntityGraph([f"e{i}" for i in range(10)])
    monkeypatch.setattr(rt, "GRAPH", graph)

    ids, ok, weights = ai_memory_search._entity_rrf_ids([("global", "global")], "qdrant", [], {})

    assert ids == [f"e{i}" for i in range(8)]
    assert ok is True
    assert weights == [1.0] * 8
    assert graph.calls[0]["limit"] == 8


# --- 跳数 ------------------------------------------------------------------


def test_search_passes_two_hops_but_related_stays_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _EntityGraph()
    monkeypatch.setattr(rt, "GRAPH", graph)
    world.add("p1", "qdrant is a vector database", score=1.0)

    result = ai_memory_search.memory_search("qdrant")

    assert result["ok"] is True
    # 第一次是实体路进 RRF（2 跳），发布命中时的 related 仍是 1 跳。
    assert [call["hops"] for call in graph.calls] == [2, 1]


@pytest.mark.parametrize(("hops", "span"), [(None, "*1..1"), (2, "*1..2")])
def test_related_channel_cypher_uses_the_requested_span(
    monkeypatch: pytest.MonkeyPatch, hops: int | None, span: str
) -> None:
    monkeypatch.setattr(graph_mod, "GraphDatabase", object(), raising=False)
    graph = graph_mod.MemoryGraph("bolt://db", "neo4j", "secret")
    seen: list[str] = []

    def fake_read(cypher: str, **params: Any) -> list[dict[str, Any]]:
        seen.append(cypher)
        return [{"fact_id": "e1"}]

    monkeypatch.setattr(graph, "_read", fake_read)
    monkeypatch.setattr(graph, "_cites_ready", lambda: False)

    if hops is None:
        assert graph.related_ids(["global"], ["qdrant"], ["seed"]) == ["e1"]
    else:
        assert graph.related_channel(["global"], ["qdrant"], ["seed"], hops=hops) == (
            ["e1"],
            True,
        )
    assert f"[:RELATES{span}]" in seen[0]
    assert "[:CITES" not in seen[0]


# --- 关系距离与来源权重 ----------------------------------------------------


class _ScoredGraph:
    """提供 related_scored 的假图，验证权重一路传到 RRF。"""

    enabled = True

    def __init__(self, rows: list[tuple[str, float]], *, ok: bool = True) -> None:
        self.rows = rows
        self.ok = ok
        self.calls: list[dict[str, Any]] = []

    def connected(self) -> bool:
        return True

    def related_scored(
        self, user_ids: list[str], tokens: list[str], seed_ids: list[str], **kwargs: Any
    ) -> tuple[list[tuple[str, float]], bool]:
        self.calls.append(dict(kwargs))
        return self.rows, self.ok

    def related_channel(
        self, user_ids: list[str], tokens: list[str], seed_ids: list[str], **kwargs: Any
    ) -> tuple[list[str], bool]:
        return [fact_id for fact_id, _weight in self.rows], self.ok

    def related_ids(
        self, user_ids: list[str], tokens: list[str], seed_ids: list[str], **kwargs: Any
    ) -> list[str]:
        return [fact_id for fact_id, _weight in self.rows]


def test_scored_graph_weights_reach_rrf(
    pure_rrf: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("dense-hit", "qdrant is a vector database", score=1.0)
    graph = _ScoredGraph([("one-hop", 1.0), ("two-hop", 0.7), ("cites", 0.56)])
    monkeypatch.setattr(rt, "GRAPH", graph)

    ids, ok, weights = ai_memory_search._entity_rrf_ids(
        [("global", "global")], "qdrant", [_point("dense-hit")], {}
    )

    assert ok is True
    assert graph.calls[0]["hops"] == 2
    assert ids == ["one-hop", "two-hop", "cites"]
    assert weights == [1.0, 0.7, 0.56]

    # The weights multiply the RRF contribution of each entity-only hit.
    out = ai_memory_search._rrf_fuse(
        [],
        {},
        10,
        entity_hits=[
            (0, _point("one-hop"), 1.0),
            (1, _point("two-hop"), 0.7),
            (2, _point("cites"), 0.56),
        ],
    )
    scores = {item["id"]: item["rrf_score"] for item in out}
    k = rt.HYBRID_RRF_K
    assert scores["one-hop"] == pytest.approx(rt.HYBRID_W_ENTITY * 1.0 / (k + 1), abs=1e-6)
    assert scores["two-hop"] == pytest.approx(rt.HYBRID_W_ENTITY * 0.7 / (k + 2), abs=1e-6)
    assert scores["cites"] == pytest.approx(rt.HYBRID_W_ENTITY * 0.56 / (k + 3), abs=1e-6)


def test_graphiti_off_keeps_the_existing_related_scored_path(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    graph = _ScoredGraph([("one-hop", 1.0)])
    monkeypatch.setattr(rt, "GRAPH", graph)

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 关闭时不应走它的检索通道")

    monkeypatch.setattr(gm, "related", fail)

    ids, ok, weights = ai_memory_search._entity_rrf_ids(
        [("global", "global")], "qdrant", [_point("dense-hit")], {}
    )

    assert (ids, ok, weights) == (["one-hop"], True, [1.0])
    assert graph.calls[0]["hops"] == 2


def test_entity_weight_discount_changes_order(pure_rrf: None) -> None:
    # Same graph rank, different weights: the nearer entity must outrank the far one.
    out = ai_memory_search._rrf_fuse(
        [],
        {},
        10,
        entity_hits=[
            (0, _point("far"), 0.7),
            (1, _point("near"), 1.0),
        ],
    )
    ids = [item["id"] for item in out]
    assert ids.index("near") < ids.index("far")


def test_related_scored_prefers_best_path_and_discounts_cites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(graph_mod, "GraphDatabase", object(), raising=False)
    graph = graph_mod.MemoryGraph("bolt://db", "neo4j", "secret")
    rows = {
        "relates": [
            {"fact_id": "both-hops", "distance": 1},
            {"fact_id": "two-hop", "distance": 2},
        ],
        "cites": [
            {"fact_id": "two-hop", "distance": 1},
            {"fact_id": "cite-only", "distance": 2},
        ],
    }

    def fake_read(cypher: str, **params: Any) -> list[dict[str, Any]]:
        return rows["cites"] if "CITES" in cypher else rows["relates"]

    monkeypatch.setattr(graph, "_read", fake_read)
    monkeypatch.setattr(graph, "_cites_ready", lambda: True)

    found, ok = graph.related_scored(["global"], ["qdrant"], ["seed"], limit=8, hops=2)

    assert ok is True
    weights = dict(found)
    # A fact reachable by both a 1-hop RELATES and a CITES keeps the stronger path.
    assert weights["both-hops"] == 1.0
    # CITES at one hop (0.8) beats RELATES at two hops (0.7).
    assert weights["two-hop"] == pytest.approx(0.8)
    assert weights["cite-only"] == pytest.approx(0.56)


def test_related_scored_cypher_returns_distance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_mod, "GraphDatabase", object(), raising=False)
    graph = graph_mod.MemoryGraph("bolt://db", "neo4j", "secret")
    seen: list[str] = []

    def fake_read(cypher: str, **params: Any) -> list[dict[str, Any]]:
        seen.append(cypher)
        return []

    monkeypatch.setattr(graph, "_read", fake_read)
    monkeypatch.setattr(graph, "_cites_ready", lambda: False)

    graph.related_scored(["global"], ["qdrant"], [], limit=8, hops=2)

    assert "length(p) AS distance" in seen[0]
    assert "[:RELATES*1..2]" in seen[0]


def test_graph_without_scored_api_uses_neutral_weights(
    pure_rrf: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _EntityGraph(["old-graph"])
    monkeypatch.setattr(rt, "GRAPH", graph)

    ids, ok, weights = ai_memory_search._entity_rrf_ids([("global", "global")], "qdrant", [], {})

    assert (ids, ok, weights) == (["old-graph"], True, [1.0])


# --- 图不可用 --------------------------------------------------------------


def test_graph_unavailable_note_when_graph_is_disabled(world: World) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.graph.enabled = False

    result = ai_memory_search.memory_search("qdrant", mode="hybrid")

    assert [item["id"] for item in result["results"]] == ["p1"]
    assert result["note"] == "graph_unavailable"


def test_graph_error_keeps_dense_and_bm25_hits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    monkeypatch.setattr(rt, "GRAPH", _EntityGraph(raises=True))

    result = ai_memory_search.memory_search("qdrant", mode="hybrid")

    assert [item["id"] for item in result["results"]] == ["p1"]
    assert result["note"] == "graph_unavailable"


def test_healthy_graph_with_no_links_adds_no_note(world: World) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)

    result = ai_memory_search.memory_search("qdrant", mode="hybrid")

    assert result["ok"] is True
    assert "note" not in result


@pytest.mark.parametrize("note", ["dense_unavailable", "bm25_no_match", "category_no_match"])
def test_graph_unavailable_does_not_replace_an_existing_note(note: str) -> None:
    payload: dict[str, Any] = {"note": note}

    ai_memory_search._note_graph_unavailable(payload, available=False)

    assert payload["note"] == note


def test_note_graph_unavailable_only_when_the_graph_did_not_answer() -> None:
    payload: dict[str, Any] = {}

    ai_memory_search._note_graph_unavailable(payload, available=True)
    assert "note" not in payload

    ai_memory_search._note_graph_unavailable(payload, available=False)
    assert payload["note"] == "graph_unavailable"


def test_bm25_no_match_survives_a_disabled_graph(world: World) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.graph.enabled = False

    result = ai_memory_search.memory_search("unrelated", mode="hybrid")

    assert result["note"] == "bm25_no_match"


# --- 过滤 ------------------------------------------------------------------


def test_entity_only_hidden_ids_stay_out_unless_search_allows_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("ok", "qdrant is a vector database", score=1.0)
    # 下面五条只从实体路可达：文本里没有查询 token，dense/BM25 都命中不了。
    world.add("sup", "stale material", superseded_by="ok", score=0.9)
    world.add("expired", "old material", invalid_at="2020-01-01T00:00:00+00:00", score=0.8)
    world.add("cold", "archived material", storage_tier="cold", score=0.7)
    world.add("priv", "secret material", sensitivity="private", score=0.6)
    world.add("staged", "pending material", staging=True, score=0.5)
    monkeypatch.setattr(
        rt, "GRAPH", _EntityGraph(["ok", "sup", "expired", "cold", "priv", "staged"])
    )

    default = ai_memory_search.memory_search("qdrant", mode="hybrid", limit=20)
    default_ids = {item["id"] for item in default["results"]}
    assert "ok" in default_ids
    assert {"sup", "expired", "cold", "priv", "staged"}.isdisjoint(default_ids)

    widened = ai_memory_search.memory_search(
        "qdrant", mode="hybrid", limit=20, include_cold=True, include_private=True
    )
    widened_ids = {item["id"] for item in widened["results"]}
    assert {"ok", "cold", "priv"}.issubset(widened_ids)
    assert {"sup", "expired", "staged"}.isdisjoint(widened_ids)


# --- Graphiti 选中时不碰投影 ------------------------------------------------


class _FailingProjection:
    """投影侧任何读取都算失败，用来证明 Graphiti 通道没有碰它。"""

    enabled = True

    def related_scored(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应调用投影的 related_scored")

    def related_channel(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应调用投影的 related_channel")

    def related_ids(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应调用投影的 related_ids")


def _select_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setattr(rt, "GRAPH", _FailingProjection())


def test_graphiti_entity_rrf_ignores_the_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    _select_graphiti(monkeypatch)
    seen: list[tuple[list[str], str, list[str], int]] = []

    def fake_related(
        user_ids: list[str], query: str, seeds: list[str], limit: int
    ) -> tuple[list[tuple[str, float]], bool]:
        seen.append((list(user_ids), query, list(seeds), limit))
        return [("fact1", 1.0)], True

    monkeypatch.setattr(gm, "related", fake_related)

    ids, ok, weights = ai_memory_search._entity_rrf_ids(
        [("global", "global")], "qdrant", [_point("dense-hit")], {}
    )

    assert (ids, ok, weights) == (["fact1"], True, [1.0])
    assert seen[0][1] == "qdrant"


def test_graphiti_graph_related_seeds_from_the_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    _select_graphiti(monkeypatch)
    seen: list[tuple[list[str], str, list[str], int]] = []

    def fake_related(
        user_ids: list[str], query: str, seeds: list[str], limit: int
    ) -> tuple[list[tuple[str, float]], bool]:
        seen.append((list(user_ids), query, list(seeds), limit))
        return [("fact1", 1.0)], True

    monkeypatch.setattr(gm, "related", fake_related)

    result = ai_memory_search._graph_related(
        [("global", "global")], "qdrant", None, None, {"dense-hit"}
    )

    assert result == []
    assert seen[0][2] == ["dense-hit"]


# --- Graphiti 一次边搜索（2026-12-13）--------------------------------------
#
# 混合检索的实体通道和 `related` 共用一次 graphiti.search（num_results=8）。
# 这些用例打桩 `_GraphitiClient._call`，不连 Graphiti，也不调嵌入或对话模型。
# 注意不能打桩 `graphiti_memory.related`，否则就绕开了复用本身。


class _FakeEdgeCall:
    """顶替 `_call`：记下协程参数、关掉协程，返回假的名字列表。"""

    def __init__(self, names: Any, *, raises: bool = False) -> None:
        self.names = list(names)
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def __call__(self, coro: Any, timeout: float) -> Any:
        frame = coro.cr_frame
        self.calls.append(
            {
                "name": coro.cr_code.co_name,
                "user_ids": list(frame.f_locals.get("user_ids", [])),
                "query": frame.f_locals.get("query"),
                "limit": frame.f_locals.get("limit"),
                "timeout": timeout,
            }
        )
        coro.close()  # 假 _call 从不 await，必须关掉协程。
        if self.raises:
            raise RuntimeError("boom")
        return list(self.names)


def _use_fake_edge(monkeypatch: pytest.MonkeyPatch, fake: _FakeEdgeCall) -> None:
    monkeypatch.setattr(gm._CLIENT, "_call", fake)


# --- 一、同一次请求只搜一次 ------------------------------------------------


def test_two_related_calls_share_one_edge_search(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeEdgeCall(["A", "B", "C"])
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    try:
        first, first_ok = gm.related(["global"], "qdrant", ["A"], 8)
        second, second_ok = gm.related(["global"], "qdrant", ["B"], 8)
    finally:
        gm.close_search_pass(token)

    assert len(fake.calls) == 1
    assert first_ok is True and second_ok is True
    assert first == [("B", 1.0), ("C", 1.0)]
    # 第二次丢掉不同的种子，能把第一次被丢掉的 A 拿回来；权重仍是 1.0。
    assert second == [("A", 1.0), ("C", 1.0)]


def test_edge_names_keep_order_dedupe_and_cap_at_eight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ["id0", "id1", "id0", "id2"] + [f"id{i}" for i in range(3, 12)]
    fake = _FakeEdgeCall(names)
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    try:
        found, ok = gm.related(["global"], "qdrant", [], 8)
    finally:
        gm.close_search_pass(token)

    assert ok is True
    assert found == [(f"id{i}", 1.0) for i in range(8)]
    # 边按原顺序保留、重复名字只留第一次；没有为了种子把 num_results 加大。
    assert fake.calls[0]["limit"] == 8
    assert fake.calls[0]["timeout"] == gm._SEARCH_TIMEOUT_S


def test_different_key_researches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeEdgeCall(["A"])
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    try:
        gm.related(["global"], "qdrant", [], 8)
        gm.related(["global"], "other query", [], 8)  # 问句不同
        gm.related(["project"], "qdrant", [], 8)  # user_ids 不同
        gm.related(["global"], "qdrant", [], 7)  # limit 不同
    finally:
        gm.close_search_pass(token)

    assert len(fake.calls) == 4
    assert "other query" in {call["query"] for call in fake.calls}


def test_blank_query_skips_the_edge_search(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeEdgeCall(["A"])
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    try:
        assert gm.related(["global"], "   ", ["A"], 8) == ([], True)
    finally:
        gm.close_search_pass(token)

    assert fake.calls == []


def test_failed_search_is_cached_and_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeEdgeCall([], raises=True)
    _use_fake_edge(monkeypatch, fake)
    warnings: list[str] = []
    monkeypatch.setattr(rt.logger, "warning", lambda msg, *a, **kw: warnings.append(str(msg)))

    token = gm.open_search_pass()
    try:
        first = gm.related(["global"], "qdrant", [], 8)
        second = gm.related(["global"], "qdrant", [], 8)
    finally:
        gm.close_search_pass(token)

    assert first == ([], False)
    assert second == ([], False)
    # 失败也写进 pass，同键的第二次不再调用 _call。
    assert len(fake.calls) == 1
    assert any("graphiti search failed" in line for line in warnings)


def test_close_search_pass_stops_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    assert gm._SEARCH_PASS.get() is None
    fake = _FakeEdgeCall(["A"])
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    gm.close_search_pass(token)
    gm.related(["global"], "qdrant", [], 8)
    gm.related(["global"], "qdrant", [], 8)

    assert len(fake.calls) == 2


def test_without_a_pass_every_related_calls_the_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory_graph` 和裸 related() 这条：没有 pass，每次都搜。"""
    assert gm._SEARCH_PASS.get() is None
    fake = _FakeEdgeCall(["A"])
    _use_fake_edge(monkeypatch, fake)

    gm.related(["global"], "qdrant", [], 8)
    gm.related(["global"], "qdrant", [], 8)

    assert len(fake.calls) == 2


def test_empty_query_never_reads_a_cached_pass_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """memory_graph 用空问句，即使 pass 里有同键结果也不能吃进去。"""
    fake = _FakeEdgeCall(["A"])
    _use_fake_edge(monkeypatch, fake)

    token = gm.open_search_pass()
    try:
        assert gm.related(["global"], "qdrant", [], 8) == ([("A", 1.0)], True)
        assert gm.related(["global"], "", [], 8) == ([], True)
    finally:
        gm.close_search_pass(token)

    assert len(fake.calls) == 1


# --- 二、检索页 ------------------------------------------------------------


def _use_graphiti(world: World, monkeypatch: pytest.MonkeyPatch, names: Any) -> _FakeEdgeCall:
    del world
    _select_graphiti(monkeypatch)  # Graphiti 选中，投影侧的读取一被调用就失败。
    fake = _FakeEdgeCall(names)
    _use_fake_edge(monkeypatch, fake)
    return fake


def test_hybrid_page_shares_one_search_with_related(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.add("n1", "neighbour one", score=0.0)
    world.add("n2", "neighbour two", score=0.0)
    fake = _use_graphiti(world, monkeypatch, ["p1", "n1", "n2"])

    result = ai_memory_search.memory_search("qdrant", mode="hybrid", limit=1)

    assert result["ok"] is True
    assert [item["id"] for item in result["results"]] == ["p1"]
    # 结果页里的 id 不重复进 related；没进结果页的邻居回填了。
    assert {item["id"] for item in result["related"]} == {"n1", "n2"}
    # 实体通道和 related 只做了一次边搜索，num_results=8。
    assert len(fake.calls) == 1
    assert fake.calls[0]["limit"] == 8
    assert fake.calls[0]["query"] == "qdrant"


def test_hybrid_related_thread_sees_the_search_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.add("n1", "neighbour one", score=0.0)
    fake = _use_graphiti(world, monkeypatch, ["p1", "n1"])

    original = ai_memory_search._attach_related
    seen: list[tuple[str, Any]] = []

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append((threading.current_thread().name, gm._SEARCH_PASS.get()))
        return original(*args, **kwargs)

    monkeypatch.setattr(ai_memory_search, "_attach_related", spy)

    result = ai_memory_search.memory_search("qdrant", mode="hybrid", limit=1)

    assert any(name == "ai-memory-related" for name, _slot in seen)
    assert all(slot is not None for _name, slot in seen)
    assert "related" in result
    assert len(fake.calls) == 1


def test_entity_channel_keeps_its_own_seeds(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.add("e1", "entity only one", score=0.0)
    world.add("e2", "entity only two", score=0.0)
    fake = _use_graphiti(world, monkeypatch, ["p1", "e1", "e2"])

    result = ai_memory_search.memory_search("qdrant", mode="hybrid", limit=3)

    sources = {item["id"]: item["sources"] for item in result["results"]}
    # 实体通道自己的种子是稠密命中 p1，p1 不能被算成实体命中。
    assert "entity" not in sources["p1"]
    assert "entity" in sources["e1"]
    assert "entity" in sources["e2"]
    assert len(fake.calls) == 1
    assert fake.calls[0]["limit"] == 8


def test_empty_page_has_no_related(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _use_graphiti(world, monkeypatch, [])

    result = ai_memory_search.memory_search("qdrant", mode="hybrid")

    assert result["ok"] is True
    assert result["results"] == []
    assert "related" not in result
    # 实体通道仍搜了一次，只是没有边。
    assert len(fake.calls) == 1
    assert fake.calls[0]["limit"] == 8


def test_abstained_page_has_no_related(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("p1", "qdrant vector database notes", score=0.3)
    world.add("n1", "neighbour one", score=0.0)
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.5)
    fake = _use_graphiti(world, monkeypatch, ["p1", "n1"])

    result = ai_memory_search.memory_search("qdrant", mode="hybrid")

    assert result["note"] == "no_relevant_match"
    assert result["results"] == []
    assert "related" not in result
    assert len(fake.calls) == 1
    assert fake.calls[0]["limit"] == 8


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_non_hybrid_modes_search_once_for_related(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    world.add("p1", "qdrant vector database notes", score=1.0)
    world.add("n1", "neighbour one", score=0.0)
    fake = _use_graphiti(world, monkeypatch, ["p1", "n1"])

    result = ai_memory_search.memory_search("qdrant", mode=mode)

    assert result["ok"] is True
    assert result["results"]
    # 没有实体通道，只有 related 这一次边搜索。
    assert len(fake.calls) == 1
    assert {item["id"] for item in result["related"]} == {"n1"}


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_non_hybrid_empty_page_does_not_search(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    fake = _use_graphiti(world, monkeypatch, ["n1"])

    result = ai_memory_search.memory_search("qdrant", mode=mode)

    assert result["ok"] is True
    assert result["results"] == []
    assert "related" not in result
    assert fake.calls == []


def test_memory_graph_does_not_consume_the_search_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("seed", "qdrant vector database notes", score=1.0)
    fake = _use_graphiti(world, monkeypatch, ["seed", "n1"])

    # 一次 hybrid 把 pass 打开又关掉。
    ai_memory_search.memory_search("qdrant", mode="hybrid", limit=1)
    before = len(fake.calls)
    assert before == 1

    graph_result = ai_memory_search.memory_graph()

    # memory_graph 用空问句读自己的邻居，不吃上一次搜索留下的 pass。
    assert gm._SEARCH_PASS.get() is None
    assert "related" not in graph_result
    assert len(fake.calls) == before
