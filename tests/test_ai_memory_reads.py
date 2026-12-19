"""Coverage for the MCP tools in `app.ai_memory_mcp` — 检索与读取.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_mcp, ai_memory_runtime, policy
from app.ai_memory_search import memory_graph
from app.distill_queue import MemoryDistillQueue
from tests.fakes import World, _patch_hub

# --- reads -----------------------------------------------------------------


def test_search_semantic_ranks_and_drops_low_scores(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "backup target is webdav", score=0.5)
    world.add("p3", "unrelated noise", score=0.05)

    result = ai_memory_mcp.memory_search("how does qdrant listen", mode="semantic")

    assert result["ok"] is True
    assert result["mode"] == "semantic"
    assert [item["id"] for item in result["results"]] == ["p1", "p2"]
    assert result["results"][0]["memory"] == "qdrant listens on 6333"
    assert result["results"][0]["scope"] == "global"


def test_search_keyword_matches_an_identifier(world: World) -> None:
    world.add("p1", "the ai-memory service listens on port 8765")
    world.add("p2", "backup uses webdav")

    result = ai_memory_mcp.memory_search("8765", mode="keyword")

    assert result["mode"] == "keyword"
    assert [item["id"] for item in result["results"]] == ["p1"]
    assert result["results"][0]["sources"] == ["bm25"]


def test_search_hybrid_fuses_dense_and_keyword_ranks(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "backup target is webdav", score=0.4)

    result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid")

    top = result["results"][0]
    assert top["id"] == "p1"
    assert top["sources"] == ["bm25", "dense"]
    assert top["rrf_score"] > result["results"][1]["rrf_score"]


def test_hybrid_bm25_warm_overlaps_embed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    ai_memory_runtime.HYBRID_CACHE.invalidate()
    original_embed = ai_memory_runtime._embed_query
    original_index_for = ai_memory_runtime.HYBRID_CACHE.index_for
    embed_started = threading.Event()
    index_started = threading.Event()
    waited = {"embed": False, "index": False}

    def embed(text: str) -> list[float] | None:
        embed_started.set()
        waited["embed"] = index_started.wait(2)
        return original_embed(text)

    def index_for(user_id: str):
        index_started.set()
        waited["index"] = embed_started.wait(2)
        return original_index_for(user_id)

    monkeypatch.setattr(ai_memory_runtime, "_embed_query", embed)
    monkeypatch.setattr(ai_memory_runtime.HYBRID_CACHE, "index_for", index_for)

    result = ai_memory_mcp.memory_search("qdrant", mode="hybrid")

    assert waited == {"embed": True, "index": True}
    assert result["ok"] is True
    assert "p1" in [item["id"] for item in result["results"]]


def test_embed_query_reuses_a_vector_until_the_ttl_expires(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def embed(text: str, action: str) -> list[float]:
        del action
        calls.append(text)
        return [0.2, 0.3]

    def clear() -> None:
        ai_memory_runtime.EMBED_CACHE.clear()

    world.memory.embedding_model.embed = embed
    clear()
    try:
        first = ai_memory_runtime._embed_query("redis port")
        second = ai_memory_runtime._embed_query("redis port")

        assert calls == ["redis port"]
        assert first == second == [0.2, 0.3]

        ai_memory_runtime._embed_query("backup window")
        assert calls == ["redis port", "backup window"]

        _patch_hub(monkeypatch, "EMBED_CACHE_TTL", 0.0)
        clear()
        ai_memory_runtime._embed_query("redis port")
        ai_memory_runtime._embed_query("redis port")

        assert calls == ["redis port", "backup window", "redis port", "redis port"]
    finally:
        clear()


def test_health_reports_collection_counts_and_queue_depth(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.qdrant.collection_info = SimpleNamespace(
        points_count=4, indexed_vectors_count=0, segments_count=2
    )
    queued = MemoryDistillQueue(maxsize=4)
    assert queued.put("global", "mem-1")
    _patch_hub(monkeypatch, "_DISTILL_QUEUE", queued)

    result = ai_memory_mcp.memory_health()

    assert result["ok"] is True
    assert result["qdrant_points"] == 4
    assert result["qdrant_indexed"] == 0
    assert result["qdrant_segments"] == 2
    assert result["distill_queued"] == 1
    assert result["embed_cache"] == "memory"
    assert world.qdrant.scrolls == 0
    assert world.qdrant.collection_reads == [ai_memory_runtime.COLLECTION]


def test_health_fails_when_the_collection_read_fails(world: World) -> None:
    world.qdrant.fail_collection = True

    result = ai_memory_mcp.memory_health()

    assert result["ok"] is False
    assert world.qdrant.scrolls == 0


def test_search_hides_superseded_points_unless_as_of_rewinds(world: World) -> None:
    world.add(
        "p1",
        "old decision about the queue",
        score=0.9,
        superseded_by="p2",
        invalid_at="2026-01-02T00:00:00+00:00",
    )
    world.add("p2", "new decision about the queue", score=0.8)

    current = ai_memory_mcp.memory_search("decision about the queue", mode="semantic")
    rewound = ai_memory_mcp.memory_search(
        "decision about the queue", mode="semantic", as_of="2026-01-01"
    )

    assert [item["id"] for item in current["results"]] == ["p2"]
    # The first search stamps access on p2, so the rewound pass may rank it first.
    assert {item["id"] for item in rewound["results"]} == {"p1", "p2"}


def test_search_filters_by_category(world: World) -> None:
    world.add("p1", "use postgres", score=0.9, category="decision")
    world.add("p2", "prefer tabs", score=0.8, category="preference")

    result = ai_memory_mcp.memory_search("postgres", mode="semantic", category="preference")

    assert result["category"] == "preference"
    assert [item["id"] for item in result["results"]] == ["p2"]


def test_search_reads_project_and_global_scopes(world: World) -> None:
    project_id = policy.project_user_id("ai-memory")
    world.add("g1", "global preference", score=0.9)
    world.add("p1", "project decision", user_id=project_id, score=0.8)

    both = ai_memory_mcp.memory_search("preference decision", project="ai-memory", mode="semantic")
    local = ai_memory_mcp.memory_search(
        "preference decision", project="ai-memory", include_global=False, mode="semantic"
    )

    assert {item["id"] for item in both["results"]} == {"g1", "p1"}
    assert [item["id"] for item in local["results"]] == ["p1"]
    assert local["results"][0]["scope"] == "project"


def test_search_attaches_graph_related_memories(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p9", "tls certs live in certs/")
    world.graph.related = ["p9"]

    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert [item["id"] for item in result["related"]] == ["p9"]
    assert result["related"][0]["sources"] == ["graph"]


def test_search_drops_graph_related_outside_scope(world: World) -> None:
    project_id = policy.project_user_id("ai-memory")
    world.add("p1", "qdrant listens on 6333", user_id=project_id, score=0.9)
    world.add("leak", "foreign related", user_id=policy.project_user_id("other"))
    world.graph.related = ["leak"]

    result = ai_memory_mcp.memory_search(
        "qdrant", project="ai-memory", include_global=False, mode="semantic"
    )

    assert "related" not in result


def test_search_skips_graph_ids_already_in_the_results(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.graph.related = ["p1"]

    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert "related" not in result


def test_search_overlaps_reinforce_and_related(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p9", "tls certs live in certs/")
    world.graph.related = ["p9"]
    original_reinforce = ai_memory_runtime._reinforce
    original_related = world.graph.related_ids
    stamp_started = threading.Event()
    link_started = threading.Event()
    waited = {"stamp": False, "link": False}

    def reinforce(items: Any) -> None:
        stamp_started.set()
        waited["stamp"] = link_started.wait(2)
        original_reinforce(items)

    def related_ids(*args: Any, **kwargs: Any) -> list[str]:
        link_started.set()
        waited["link"] = stamp_started.wait(2)
        return original_related(*args, **kwargs)

    monkeypatch.setattr(ai_memory_runtime, "_reinforce", reinforce)
    monkeypatch.setattr(world.graph, "related_ids", related_ids)

    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert waited == {"stamp": True, "link": True}
    assert [item["id"] for item in result["results"]] == ["p1"]
    assert [item["id"] for item in result["related"]] == ["p9"]
    assert world.points["p1"]["access_count"] == 1


def test_memory_graph_seeds_from_brief_and_returns_a_neighbour(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333", updated_at="2026-12-03T00:00:00+00:00")
    world.add("p2", "tls certs live in certs/", updated_at="2020-01-01T00:00:00+00:00")
    world.graph.related = ["p2"]

    result = memory_graph(limit=1)

    assert result["ok"] is True
    assert [item["id"] for item in result["memories"]] == ["p1"]
    assert [item["id"] for item in result["related"]] == ["p2"]
    assert result["related"][0]["sources"] == ["graph"]
    assert "view" not in result


def test_memory_graph_omits_neighbours_that_are_seeds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333")
    world.graph.related = ["p1"]

    result = memory_graph()

    assert result["ok"] is True
    assert "related" not in result


def test_memory_graph_keeps_private_neighbours_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333", updated_at="2026-12-03T00:00:00+00:00")
    world.add(
        "p2",
        "private neighbour",
        sensitivity="private",
        updated_at="2020-01-01T00:00:00+00:00",
    )
    world.graph.related = ["p2"]

    result = memory_graph(limit=1)

    assert result["ok"] is True
    assert "related" not in result


def test_memory_graph_keeps_cold_neighbours(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333", updated_at="2026-12-03T00:00:00+00:00")
    world.add(
        "p2",
        "cold neighbour",
        storage_tier="cold",
        updated_at="2020-01-01T00:00:00+00:00",
    )
    world.graph.related = ["p2"]

    result = memory_graph(limit=1)

    assert [item["id"] for item in result["related"]] == ["p2"]


def test_memory_graph_puts_brief_ids_before_core_slots(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333")
    core_id = ai_memory_mcp.memory_core_set("always answer in Chinese")["id"]
    seen: dict[str, Any] = {}
    original = world.graph.related_ids

    def related_ids(user_ids: list[str], tokens: list[str], seed_ids: list[str], *, limit: int = 8):
        seen["tokens"] = list(tokens)
        seen["seed_ids"] = list(seed_ids)
        return original(user_ids, tokens, seed_ids, limit=limit)

    monkeypatch.setattr(world.graph, "related_ids", related_ids)

    result = memory_graph()

    assert result["ok"] is True
    assert seen["tokens"] == []
    assert seen["seed_ids"][0] == "p1"
    assert seen["seed_ids"][-1] == core_id


def test_memory_graph_requires_a_project_without_global(world: World) -> None:
    result = memory_graph(project=None, include_global=False)

    assert result["ok"] is False
    assert "project is required" in result["error"]


def test_memory_graph_rejects_a_bad_limit(world: World) -> None:
    result = memory_graph(limit="many")

    assert result["ok"] is False
    assert "limit" in result["error"]


def test_search_stamps_access_for_reinforcement(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)

    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert world.points["p1"]["access_count"] == 1
    assert world.points["p1"]["last_accessed_at"]
    assert world.points["p1"]["storage_tier"] == "hot"
    assert ("batch_update_points", False) in world.waits
    assert result["results"][0]["quality_factor"] >= 0.85


def test_search_skips_cold_unless_include_cold(world: World) -> None:
    world.add(
        "p1",
        "qdrant listens on 6333",
        score=0.9,
        storage_tier="cold",
        category="fact",
    )

    listed = ai_memory_mcp.memory_list(include_cold=False)
    assert listed["results"] == []
    assert [item["id"] for item in ai_memory_mcp.memory_list(include_cold=True)["results"]] == [
        "p1"
    ]

    hidden = ai_memory_mcp.memory_search("qdrant", mode="semantic")
    assert hidden["results"] == []

    shown = ai_memory_mcp.memory_search("qdrant", mode="semantic", include_cold=True)
    assert [item["id"] for item in shown["results"]] == ["p1"]
    assert world.points["p1"]["storage_tier"] == "hot"


def test_brief_keeps_cold_memories_visible(world: World) -> None:
    """Q1: cold is a search-tier signal; brief stays the always-visible surface."""
    world.add(
        "p1",
        "qdrant listens on 6333",
        score=0.9,
        storage_tier="cold",
        category="fact",
        created_at="2020-01-01T00:00:00+00:00",
        updated_at="2020-01-01T00:00:00+00:00",
    )

    brief = ai_memory_mcp.memory_brief(include_cold=False)
    assert [item["id"] for item in brief["memories"]] == ["p1"]
    assert "_user_id" not in brief["memories"][0]
    # Brief does not reinforce, so the point stays cold.
    assert world.points["p1"]["storage_tier"] == "cold"


def test_brief_pages_with_offset_and_reports_total(world: World) -> None:
    """The dashboard pages through the brief; offset must not repeat the first page."""
    world.add("p1", "first decision", category="decision")
    world.add("p2", "second decision", category="decision")
    world.add("p3", "a plain fact", category="fact")

    first = ai_memory_mcp.memory_brief(limit=1)
    second = ai_memory_mcp.memory_brief(limit=1, offset=1)
    beyond = ai_memory_mcp.memory_brief(limit=1, offset=9)

    assert first["total"] == 3
    assert first["offset"] == 0
    assert second["offset"] == 1
    assert first["memories"][0]["id"] != second["memories"][0]["id"]
    assert beyond["memories"] == []
    assert beyond["total"] == 3


def test_duplicate_add_skips_the_second_embedding(world: World) -> None:
    """A re-added sentence must not pay for another embedding request."""
    calls: list[str] = []
    embedder = world.memory.embedding_model
    original = embedder.embed

    def counting(text: str, action: str) -> list[float]:
        calls.append(text)
        return original(text, action)

    embedder.embed = counting  # type: ignore[method-assign]
    first = ai_memory_mcp.memory_add("keep the distill queue on redis", category="decision")
    second = ai_memory_mcp.memory_add("KEEP the distill queue on  redis.", category="decision")

    assert first["count"] == 1
    assert second["count"] == 0
    assert second["deduped"]
    assert calls == ["keep the distill queue on redis"]


def test_brief_cache_is_invalidated_by_core_set(world: World, monkeypatch) -> None:
    """A pinned core must show up in the next brief, not 60s later."""
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 60.0)
    assert ai_memory_mcp.memory_brief()["core"] == []

    ai_memory_mcp.memory_core_set("always answer in Chinese")

    brief = ai_memory_mcp.memory_brief()
    assert [item["memory"] for item in brief["core"]] == ["always answer in Chinese"]


def test_brief_cache_skips_as_of_reads(world: World, monkeypatch) -> None:
    """Historical reads have an unbounded key space, so they bypass the cache."""
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 60.0)
    world.add("p1", "qdrant listens on 6333", category="fact")
    ai_memory_mcp.memory_brief()

    ai_memory_runtime._BRIEF_CACHE.clear()
    ai_memory_mcp.memory_brief(as_of="2020-01-01")
    assert ai_memory_runtime._BRIEF_CACHE == {}


def test_reinforce_skips_retrieve_when_user_id_present(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q3: _payload_item carries _user_id so reinforce avoids a per-hit retrieve."""
    world.add("p1", "qdrant listens on 6333", score=0.9)
    calls: list[str] = []
    original = ai_memory_runtime._load_point

    def spy(point_id: str) -> Any:
        calls.append(point_id)
        return original(point_id)

    monkeypatch.setattr(ai_memory_runtime, "_load_point", spy)
    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert result["results"][0]["id"] == "p1"
    assert "_user_id" not in result["results"][0]
    assert calls == []
    assert world.points["p1"]["access_count"] == 1


def test_hybrid_upsert_skips_rebuild_when_tokens_unchanged(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    # Prime the BM25 cache for the global scope.
    ai_memory_mcp.memory_search("qdrant", mode="keyword")
    before = ai_memory_runtime.HYBRID_CACHE.stats()["rebuilds"]
    index_before = ai_memory_runtime.HYBRID_CACHE._indexes.get("global")

    ai_memory_runtime.HYBRID_CACHE.upsert("global", "p1", "qdrant listens on 6333")

    assert ai_memory_runtime.HYBRID_CACHE.stats()["rebuilds"] == before
    assert ai_memory_runtime.HYBRID_CACHE._indexes.get("global") is index_before


def test_touch_unknown_point_keeps_built_scopes(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    ai_memory_mcp.memory_search("qdrant", mode="keyword")
    assert "global" in ai_memory_runtime.HYBRID_CACHE.stats()["ages_s"]

    ai_memory_runtime.HYBRID_CACHE.touch("missing-id", "a different sentence")

    assert "global" in ai_memory_runtime.HYBRID_CACHE.stats()["ages_s"]


def test_graph_related_batch_loads_points(world: World) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9, category="fact")
    # Keep p2 out of dense hits so related lookup must fetch it.
    world.add("p2", "neo4j bolt on 7687", score=0.01, category="fact")
    world.graph.related = ["p2"]
    retrieves: list[list[str]] = []
    original = world.qdrant.retrieve

    def spy(*, collection_name: str, ids: list[str], **kwargs: Any) -> Any:
        retrieves.append(list(ids))
        return original(collection_name=collection_name, ids=ids, **kwargs)

    world.qdrant.retrieve = spy  # type: ignore[method-assign]
    result = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert result["ok"] is True
    assert any(item["id"] == "p2" for item in result.get("related") or [])
    assert any(batch == ["p2"] for batch in retrieves)


def test_memory_list_offset_pages_results(world: World) -> None:
    for index in range(5):
        world.add(
            f"p{index}",
            f"fact {index}",
            category="fact",
            updated_at=f"2026-01-0{index + 1}T00:00:00+00:00",
        )

    page = ai_memory_mcp.memory_list(limit=2, offset=2)
    assert page["ok"] is True
    assert page["total"] == 5
    assert page["offset"] == 2
    assert [item["id"] for item in page["results"]] == ["p2", "p1"]


def test_memory_list_all_projects_reads_every_scope_once(world: World) -> None:
    first_project = policy.project_user_id("ai-memory")
    second_project = policy.project_user_id("other/repo")
    group_id = policy.group_user_id("platform")
    world.add(
        "g1",
        "global fact",
        category="fact",
        updated_at="2026-01-04T00:00:00+00:00",
    )
    world.add(
        "p1",
        "project fact",
        user_id=first_project,
        project="ai-memory",
        category="fact",
        updated_at="2026-01-03T00:00:00+00:00",
    )
    world.add(
        "p2",
        "other decision",
        user_id=second_project,
        project="other/repo",
        category="decision",
        updated_at="2026-01-02T00:00:00+00:00",
    )
    world.add(
        "grp1",
        "group fact",
        user_id=group_id,
        category="fact",
        updated_at="2026-01-01T00:00:00+00:00",
    )
    world.add(
        "hidden1",
        "retired project fact",
        user_id=first_project,
        project="ai-memory",
        category="fact",
        invalid_at="2020-01-01T00:00:00+00:00",
    )

    listed = ai_memory_mcp.memory_list(all_projects=True, limit=10)
    assert listed["ok"] is True
    assert listed["total"] == 4
    assert [item["id"] for item in listed["results"]] == ["g1", "p1", "p2", "grp1"]
    assert [item["scope"] for item in listed["results"]] == [
        "global",
        "project",
        "project",
        "group",
    ]

    projects_only = ai_memory_mcp.memory_list(
        all_projects=True, include_global=False, limit=10
    )
    assert [item["id"] for item in projects_only["results"]] == ["p1", "p2", "grp1"]

    decisions = ai_memory_mcp.memory_list(
        all_projects=True, category="decision", limit=10
    )
    assert [item["id"] for item in decisions["results"]] == ["p2"]
    assert decisions["total"] == 1

    second_page = ai_memory_mcp.memory_list(all_projects=True, limit=2, offset=2)
    assert second_page["total"] == 4
    assert [item["id"] for item in second_page["results"]] == ["p2", "grp1"]


def test_purge_removes_old_superseded_without_expiration(world: World, monkeypatch) -> None:
    """R2: real supersede chains only set invalid_at, never expiration_date."""
    _patch_hub(monkeypatch, "PURGE", True)
    _patch_hub(monkeypatch, "PURGE_AFTER_DAYS", 90)
    world.add(
        "old",
        "retired fact",
        superseded_by="new",
        invalid_at="2020-01-01T00:00:00+00:00",
        updated_at="2020-01-01T00:00:00+00:00",
    )
    world.add(
        "fresh",
        "still superseded but recent",
        superseded_by="newer",
        invalid_at=(datetime.now(UTC) - timedelta(days=10)).isoformat(),
        updated_at=(datetime.now(UTC) - timedelta(days=10)).isoformat(),
    )
    world.add("keep", "active fact")

    removed = ai_memory_mcp._purge_batch(limit=10)

    assert removed == 1
    assert "old" not in world.points
    assert "fresh" in world.points
    assert "keep" in world.points


def test_purge_follows_real_supersede_write_path(world: World, monkeypatch) -> None:
    _patch_hub(monkeypatch, "PURGE", True)
    _patch_hub(monkeypatch, "PURGE_AFTER_DAYS", 90)
    world.add("p1", "use Redis for the queue", category="decision")
    added = ai_memory_mcp.memory_add(
        "use SQLite for the queue", category="decision", supersedes="p1"
    )
    assert added["superseded"] is True
    assert "expiration_date" not in world.points["p1"]
    world.points["p1"]["invalid_at"] = (datetime.now(UTC) - timedelta(days=400)).isoformat()

    assert ai_memory_mcp._purge_batch(limit=10) == 1
    assert "p1" not in world.points


def test_mark_cold_respects_page_budget(world: World, monkeypatch) -> None:
    _patch_hub(monkeypatch, "COLD", True)
    _patch_hub(monkeypatch, "COLD_SCROLL_PAGES", 2)
    _patch_hub(monkeypatch, "COLD_BATCH", 32)
    _patch_hub(monkeypatch, "_COLD_SCROLL_OFFSET", None)
    for index in range(600):
        world.add(
            f"c{index}",
            f"already cold {index}",
            storage_tier="cold",
            created_at="2020-01-01T00:00:00+00:00",
        )

    before = world.qdrant.scrolls
    marked = ai_memory_mcp._mark_cold_batch(limit=32)
    after = world.qdrant.scrolls

    assert marked == 0
    assert after - before == 2
    assert ai_memory_runtime._COLD_SCROLL_OFFSET is not None


def test_dense_failure_reports_dense_unavailable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)

    def boom(_text: str) -> None:
        return None

    monkeypatch.setattr(ai_memory_runtime, "_embed_query", boom)
    result = ai_memory_mcp.memory_search("qdrant", mode="hybrid")

    assert result["ok"] is True
    assert result["note"] == "dense_unavailable"


def test_mark_cold_batch_labels_decayed_points(world: World, monkeypatch) -> None:
    _patch_hub(monkeypatch, "COLD", True)
    _patch_hub(monkeypatch, "COLD_AFTER_DAYS", 10)
    _patch_hub(monkeypatch, "ACCESS_HALF_LIFE", 1)
    now = datetime.now(UTC)
    world.add(
        "p1",
        "old fact",
        created_at="2020-01-01T00:00:00+00:00",
        category="fact",
    )
    world.add("p2", "core note", core=True, created_at="2020-01-01T00:00:00+00:00")
    world.add(
        "p3",
        "touched yesterday",
        created_at="2020-01-01T00:00:00+00:00",
        last_accessed_at=(now - timedelta(days=1)).isoformat(),
    )
    world.add(
        "p4", "cooled for eleven days", last_accessed_at=(now - timedelta(days=11)).isoformat()
    )

    marked = ai_memory_mcp._mark_cold_batch(limit=10)

    assert marked == 2
    assert world.points["p1"]["storage_tier"] == "cold"
    assert world.points["p2"].get("storage_tier") != "cold"
    assert world.points["p3"].get("storage_tier") != "cold"
    assert world.points["p4"]["storage_tier"] == "cold"


def test_search_rejects_bad_arguments(world: World) -> None:
    assert ai_memory_mcp.memory_search("  ")["error"] == "query is empty"
    assert "limit" in ai_memory_mcp.memory_search("q", limit="many")["error"]
    assert "category must be one of" in ai_memory_mcp.memory_search("q", category="gossip")["error"]
    assert (
        ai_memory_mcp.memory_search("q", as_of="yesterday")["error"]
        == "as_of must be YYYY-MM-DD or an ISO timestamp"
    )
    assert (
        ai_memory_mcp.memory_search("q", include_global=False)["error"]
        == "project is required when include_global is false"
    )


def test_search_requires_semantic_when_hybrid_is_disabled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "HYBRID_ENABLED", False)
    world.add("p1", "qdrant listens on 6333", score=0.9)

    result = ai_memory_mcp.memory_search("qdrant", mode="hybrid")

    assert result["mode"] == "semantic"
    assert [item["id"] for item in result["results"]] == ["p1"]

# --- 检索分段计量 ----------------------------------------------------------

_SEARCH_LOG = "ai-memory-mcp"
_SEARCH_TIMING_FIELDS = ("embed_ms", "query_ms", "payload_ms", "stamp_ms")


def _search_timing_line(caplog: pytest.LogCaptureFixture, label: str) -> str:
    lines = [
        record.getMessage()
        for record in caplog.records
        if f"{label} timing" in record.getMessage()
    ]
    assert len(lines) == 1, lines
    return lines[0]


def _search_timing_fields(line: str) -> dict[str, float]:
    return {
        name: float(value)
        for name, value in re.findall(
            r"(embed_ms|query_ms|payload_ms|stamp_ms)=([0-9.]+)", line
        )
    }


def _assert_one_decimal(line: str) -> None:
    for name in _SEARCH_TIMING_FIELDS:
        assert re.search(rf"\b{name}=\d+\.\d\b", line), line


def test_semantic_search_logs_timing_and_keeps_it_out_of_the_return(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)

    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        result = ai_memory_mcp.memory_search("qdrant listens", mode="semantic")

    assert result["ok"] is True
    line = _search_timing_line(caplog, "memory_search semantic")
    _assert_one_decimal(line)
    fields = _search_timing_fields(line)
    assert set(fields) == set(_SEARCH_TIMING_FIELDS)
    assert all(value >= 0 for value in fields.values())
    assert set(fields).isdisjoint(result)


def test_payload_timing_is_zero_for_semantic_and_positive_for_bm25_only_hybrid(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("dense", "qdrant listens on 6333", score=0.9)
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        semantic = ai_memory_mcp.memory_search("qdrant", mode="semantic")
    assert semantic["ok"] is True
    semantic_line = _search_timing_line(caplog, "memory_search semantic")
    assert _search_timing_fields(semantic_line)["payload_ms"] == 0.0

    caplog.clear()
    world.add("bm25-only", "zqzq magnet line", score=0.0)
    original_retrieve = world.qdrant.retrieve

    def slow_retrieve(**kwargs: Any) -> Any:
        time.sleep(0.005)
        return original_retrieve(**kwargs)

    monkeypatch.setattr(world.qdrant, "retrieve", slow_retrieve)
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        hybrid = ai_memory_mcp.memory_search(
            "zqzq", mode="hybrid", abstain_cosine_min=0
        )

    assert hybrid["ok"] is True
    assert "bm25-only" in [item["id"] for item in hybrid["results"]]
    hybrid_line = _search_timing_line(caplog, "memory_search hybrid")
    assert _search_timing_fields(hybrid_line)["payload_ms"] > 0


def test_stamp_timing_stays_on_the_line_when_graph_and_reinforce_run_in_parallel(
    world: World, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    assert ai_memory_runtime.GRAPH.enabled is True
    calls: list[list[Any]] = []
    original_reinforce = ai_memory_runtime._reinforce

    def spy(items: Any) -> Any:
        calls.append([item.get("id") for item in items])
        return original_reinforce(items)

    monkeypatch.setattr(ai_memory_runtime, "_reinforce", spy)
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        result = ai_memory_mcp.memory_search("qdrant listens", mode="semantic")

    assert result["ok"] is True and result["results"]
    assert calls == [["p1"]]
    line = _search_timing_line(caplog, "memory_search semantic")
    assert _search_timing_fields(line)["stamp_ms"] >= 0.0


def test_keyword_timing_zeros_embed_and_query_but_keeps_payload_and_stamp(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("p1", "the ai-memory service listens on port 8765")

    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        result = ai_memory_mcp.memory_search("8765", mode="keyword")

    assert result["ok"] is True and result["results"]
    line = _search_timing_line(caplog, "memory_search keyword")
    fields = _search_timing_fields(line)
    assert fields["embed_ms"] == 0.0
    assert fields["query_ms"] == 0.0
    assert fields["payload_ms"] >= 0.0
    assert fields["stamp_ms"] >= 0.0


def test_invalid_search_writes_no_timing_line(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        empty = ai_memory_mcp.memory_search("   ")
        bad_limit = ai_memory_mcp.memory_search("q", limit="many")
        float_limit = ai_memory_mcp.memory_search("q", limit=object())

    assert empty["ok"] is False
    assert bad_limit["ok"] is False
    assert float_limit["ok"] is False
    assert [
        record.getMessage() for record in caplog.records if "timing" in record.getMessage()
    ] == []


def test_timing_does_not_change_result_id_order(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.add("a", "qdrant listens on 6333", score=0.9)
    world.add("b", "qdrant backup target", score=0.6)
    world.add("c", "unrelated noise", score=0.05)

    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        first = ai_memory_mcp.memory_search("qdrant", mode="semantic")
    with caplog.at_level(logging.INFO, logger=_SEARCH_LOG):
        second = ai_memory_mcp.memory_search("qdrant", mode="semantic")

    assert [item["id"] for item in first["results"]] == ["a", "b"]
    assert [item["id"] for item in second["results"]] == ["a", "b"]
