"""O2 single-source facts: layer keys, write-path dedupe, ranked search, brief folding."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_search, ai_memory_write, consolidate, policy
from tests.fakes import World

TEXT = "the queue moved to redis"


@pytest.fixture(autouse=True)
def _no_brief_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)


def _action(text: str, *, op: str = "add", category: str = "fact") -> consolidate.Action:
    return consolidate.Action(op=op, category=category, text=text)


def _fact(world: World, point_id: str, text: str, **extra: Any) -> None:
    world.add(point_id, text, kind="fact", source="distilled_fact", **extra)


# --- 键与层判断 ------------------------------------------------------------


def test_canonical_key_normalizes_text_and_scopes_by_user() -> None:
    text = "  QDRANT   listens on\n6333.  "

    assert policy.canonical_key("proj-1", text) == policy.canonical_key(
        "proj-1", "qdrant listens on 6333"
    )
    assert policy.canonical_key("proj-1", text) != policy.canonical_key("proj-2", text)
    assert policy.canonical_key("proj-1", text) != policy.canonical_key(
        "proj-1", "qdrant listens on 6334"
    )
    assert policy.canonical_key("", text) == policy.canonical_key("global", text)
    assert policy.canonical_key("  ", text) == policy.canonical_key("global", text)


def test_is_fact_layer_only_for_distilled_facts() -> None:
    assert policy.is_fact_layer({"source": "distilled_fact", "kind": "fact"}) is True
    assert policy.is_fact_layer({"source": "distilled_fact", "kind": "episode"}) is False
    assert policy.is_fact_layer({"source": "episode", "kind": "fact"}) is False
    assert policy.is_fact_layer({"source": "document", "kind": "fact"}) is False


def test_is_summary_layer_only_for_daily_summaries() -> None:
    assert policy.is_summary_layer({"source": "daily_summary"}) is True
    assert policy.is_summary_layer({"source": "core"}) is False
    assert policy.is_summary_layer({"source": "distilled_fact", "kind": "fact"}) is False
    assert policy.is_core({"core": True, "core_slot": "who"}) is True
    assert policy.is_core({"source": "distilled_fact", "kind": "fact"}) is False


# --- 写入时带上键与跨层查重 ------------------------------------------------


def test_store_fact_reuses_an_existing_fact_without_superseding(world: World) -> None:
    _fact(world, "old", TEXT)

    stored = bg._store_fact("global", "global", None, _action("  The Queue  moved to Redis "), "ep")

    assert stored == "old"
    assert world.memory.add_calls == []
    for key in ("supersedes", "superseded_by", "invalid_at"):
        assert key not in world.points["old"]


def test_store_fact_writes_despite_core_and_summary_collisions(world: World) -> None:
    world.add("core1", TEXT, core=True, core_slot="who", source="core")
    world.add(
        "sum1",
        TEXT,
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )

    stored = bg._store_fact("global", "global", None, _action(TEXT), "ep")

    assert stored and stored not in {"core1", "sum1"}
    assert world.points[stored]["kind"] == "fact"
    for untouched in ("core1", "sum1"):
        assert "invalid_at" not in world.points[untouched]
        assert "superseded_by" not in world.points[untouched]


def test_store_fact_ignores_a_document_point_with_the_same_text(world: World) -> None:
    world.add("doc1", TEXT, source="document", document_path="docs/runbook.md")

    stored = bg._store_fact("global", "global", None, _action(TEXT), "ep")

    assert stored and stored != "doc1"
    assert world.points[stored]["kind"] == "fact"
    assert "invalid_at" not in world.points["doc1"]
    assert "superseded_by" not in world.points["doc1"]


def test_store_fact_supersedes_a_strictly_contained_fact(world: World) -> None:
    _fact(world, "old", TEXT)

    stored = bg._store_fact("global", "global", None, _action(f"{TEXT} in production"), "ep")

    assert stored and stored != "old"
    assert world.points["old"]["superseded_by"] == stored
    assert world.points["old"]["invalid_at"]
    history = ai_memory_search.memory_history(stored)
    assert history["ok"] is True
    assert {item["id"] for item in history["versions"]} == {"old", stored}


def test_new_writes_carry_canonical_key_and_norm_hash(world: World) -> None:
    fact_id = bg._store_fact("global", "global", None, _action(TEXT), "ep")
    assert fact_id
    summary_id = bg._store_summary(
        {"user_id": "global", "label": "global"}, "a digest sentence", date(2026, 12, 7)
    )
    assert summary_id
    ai_memory_write._apply_core("global", "global", None, "always answer in Chinese")
    core_point = next(
        point_id for point_id, point in world.points.items() if point.get("source") == "core"
    )

    for point_id, text, user_id in (
        (fact_id, TEXT, "global"),
        (summary_id, "a digest sentence", "global"),
    ):
        payload = world.points[point_id]
        assert payload["norm_hash"] == policy.text_digest(text)
        assert payload["canonical_key"] == policy.canonical_key(user_id, text)
    assert world.points[core_point]["norm_hash"] == policy.text_digest("always answer in Chinese")
    assert world.points[core_point]["canonical_key"] == policy.canonical_key(
        "global", "always answer in Chinese"
    )


def test_daily_summary_overwrites_the_same_day_without_superseding(world: World) -> None:
    world.add(
        "sum1",
        "yesterday digest",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )
    _fact(world, "fact1", "a fact about the digest")
    world.add("core1", "identity pin", core=True, core_slot="who", source="core")
    batch = {"user_id": "global", "label": "global", "existing_id": "sum1"}

    stored = bg._store_summary(batch, "today digest", date(2026, 12, 7))

    assert stored == "sum1"
    assert world.memory.add_calls == []
    assert [call["memory_id"] for call in world.memory.update_calls] == ["sum1"]
    for untouched in ("fact1", "core1"):
        assert "invalid_at" not in world.points[untouched]
        assert "superseded_by" not in world.points[untouched]


def test_store_fact_without_a_vector_skips_cosine_and_embeds_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a missing vector must not reach the cosine path")

    embeds: list[str] = []
    monkeypatch.setattr(world.memory.vector_store, "search", refuse)
    monkeypatch.setattr(world.qdrant, "retrieve", refuse)
    monkeypatch.setattr(
        world.memory.embedding_model,
        "embed",
        lambda text, action: embeds.append(text) or [0.1] * rt.EMBED_DIMS,
    )

    stored = bg._store_fact("global", "global", None, _action("tls certs live in certs"), "ep")

    assert stored
    assert embeds == []
    assert world.points[stored]["norm_hash"] == policy.text_digest("tls certs live in certs")
    assert rt.DEDUPE_COSINE == 0.92
    assert ai_memory_write._find_near_duplicate(["global"], None) is None


# --- 检索只排 fact 层 ------------------------------------------------------


def test_search_excludes_core_slots_and_daily_summaries(world: World) -> None:
    _fact(world, "f1", "qdrant listens on 6333", score=0.9)
    world.add("core1", "identity pin", core=True, core_slot="who", source="core", score=0.8)
    world.add(
        "sum1",
        "the digest mentions qdrant",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
        score=0.7,
    )

    result = ai_memory_search.memory_search("qdrant", mode="semantic", limit=10)

    assert [item["id"] for item in result["results"]] == ["f1"]


def test_search_with_summary_category_keeps_daily_summaries(world: World) -> None:
    world.add(
        "sum1",
        "the digest mentions qdrant",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
        score=0.9,
    )

    result = ai_memory_search.memory_search("digest", mode="semantic", category="summary")

    assert [item["id"] for item in result["results"]] == ["sum1"]


def test_memory_list_still_lists_core_slots_and_daily_summaries(world: World) -> None:
    world.add("core1", "identity pin", core=True, core_slot="who", source="core")
    world.add(
        "sum1",
        "the digest mentions qdrant",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )
    _fact(world, "f1", "qdrant listens on 6333")

    listed = ai_memory_search.memory_list(limit=10)

    assert {"core1", "sum1", "f1"}.issubset({item["id"] for item in listed["results"]})


def test_graph_related_is_unchanged_and_graph_sources_survive(world: World) -> None:
    _fact(world, "f1", "qdrant listens on 6333", score=0.9)
    world.add("core1", "identity pin", core=True, core_slot="who", source="core")
    world.add(
        "sum1",
        "digest text",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )
    world.graph.related = ["core1", "sum1"]

    result = ai_memory_search.memory_search("qdrant", mode="semantic")

    assert [item["id"] for item in result["related"]] == ["core1", "sum1"]
    assert all(item["sources"] == ["graph"] for item in result["related"])
    assert [item["id"] for item in result["results"]] == ["f1"]


# --- brief 返回前折叠 ------------------------------------------------------


def test_brief_folds_a_same_key_fact_into_its_core_slot(world: World) -> None:
    key = policy.canonical_key("global", "always answer in Chinese")
    world.add(
        "core1",
        "always answer in Chinese",
        core=True,
        core_slot="who",
        source="core",
        canonical_key=key,
    )
    _fact(world, "f1", "always answer in Chinese", canonical_key=key)

    brief = ai_memory_search.memory_brief(limit=10)

    assert [item["id"] for item in brief["core"]] == ["core1"]
    assert "f1" not in {item["id"] for item in brief["memories"]}
    assert brief["core"][0]["folded_ids"] == ["f1"]
    assert brief["core"][0]["memory"] == "always answer in Chinese"


def test_brief_memories_exclude_summaries_but_other_reads_keep_them(world: World) -> None:
    world.add(
        "sum1",
        "the digest mentions qdrant",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
        score=0.9,
    )
    _fact(world, "f1", "qdrant listens on 6333")

    brief = ai_memory_search.memory_brief(limit=10)

    assert "sum1" not in {item["id"] for item in brief["memories"]}
    assert "sum1" in {item["id"] for item in ai_memory_search.memory_list(limit=10)["results"]}
    found = ai_memory_search.memory_search("digest", mode="semantic", category="summary")
    assert "sum1" in {item["id"] for item in found["results"]}


def test_brief_cosine_folds_only_at_or_above_the_threshold(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    monkeypatch.setattr(ai_memory_search, "cosine_similarity", lambda left, right: left[0])
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis backs the queue", category="fact")
    _fact(world, "p3", "garnet backs the queue", category="fact")
    _fact(world, "p4", "memcached backs the queue", category="fact")
    world.vectors.update({"p1": [1.0], "p2": [0.94], "p3": [0.93]})

    brief = ai_memory_search.memory_brief(limit=10)
    by_id = {item["id"]: item for item in brief["memories"]}

    assert [item["id"] for item in brief["memories"]] == ["p1", "p3", "p4"]
    assert by_id["p1"]["folded_ids"] == ["p2"]
    assert "folded_ids" not in by_id["p3"]
    assert "folded_ids" not in by_id["p4"]


def test_brief_does_not_fold_across_categories(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    monkeypatch.setattr(ai_memory_search, "cosine_similarity", lambda left, right: 1.0)
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis is the queue today", category="decision")
    world.vectors.update({"p1": [1.0], "p2": [1.0]})

    brief = ai_memory_search.memory_brief(limit=10)

    assert {item["id"] for item in brief["memories"]} == {"p1", "p2"}


def test_brief_fetches_vectors_only_for_candidates(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    seen: list[list[str]] = []
    original_retrieve = world.qdrant.retrieve

    def spy(**kwargs: Any) -> Any:
        seen.append(list(kwargs.get("ids") or []))
        return original_retrieve(**kwargs)

    monkeypatch.setattr(world.qdrant, "retrieve", spy)
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis backs the queue", category="fact")
    _fact(world, "lonely", "garnet is the cache", category="decision")
    world.vectors.update({"p1": [1.0], "p2": [1.0], "lonely": [1.0]})

    ai_memory_search.memory_brief(limit=10)

    assert seen and all(set(batch) == {"p1", "p2"} for batch in seen)


def test_brief_retrieve_failure_keeps_the_same_key_fold(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = policy.canonical_key("global", "always answer in Chinese")
    world.add(
        "core1",
        "always answer in Chinese",
        core=True,
        core_slot="who",
        source="core",
        canonical_key=key,
    )
    _fact(world, "f1", "always answer in Chinese", canonical_key=key)

    def fail(**kwargs: Any) -> Any:
        raise RuntimeError("retrieve is down")

    monkeypatch.setattr(world.qdrant, "retrieve", fail)

    brief = ai_memory_search.memory_brief(limit=10)

    assert brief["core"][0]["folded_ids"] == ["f1"]
    assert "f1" not in {item["id"] for item in brief["memories"]}


def test_brief_folding_does_not_write_and_keeps_points_readable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis backs the queue", category="fact")
    world.vectors.update({"p1": [1.0], "p2": [1.0]})
    before = {key: dict(value) for key, value in world.points.items()}

    brief = ai_memory_search.memory_brief(limit=10)

    assert world.points == before
    folded_id = next(item for item in brief["memories"] if item["id"] == "p1")["folded_ids"][0]
    assert ai_memory_search.memory_get(folded_id)["ok"] is True


def test_brief_keeps_each_fact_text_only_once(world: World) -> None:
    key = policy.canonical_key("global", "always answer in Chinese")
    world.add(
        "core1",
        "always answer in Chinese",
        core=True,
        core_slot="who",
        source="core",
        canonical_key=key,
    )
    _fact(world, "f1", "always answer in Chinese", canonical_key=key)

    brief = ai_memory_search.memory_brief(limit=10)
    texts = [item["memory"] for item in (*brief["core"], *brief["memories"])]

    assert texts.count("always answer in Chinese") == 1


def test_brief_total_counts_folded_memories(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis backs the queue", category="fact")
    world.vectors.update({"p1": [1.0], "p2": [1.0]})

    brief = ai_memory_search.memory_brief(limit=10)

    assert brief["total"] == 1
    assert len(brief["memories"]) == 1


def test_memory_graph_uses_the_folded_brief(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "p1" else 0.5
    )
    _fact(world, "p1", "redis is the queue", category="fact")
    _fact(world, "p2", "redis backs the queue", category="fact")
    world.vectors.update({"p1": [1.0], "p2": [1.0]})

    graph = ai_memory_search.memory_graph(limit=10)

    assert [item["id"] for item in graph["memories"]] == ["p1"]
    assert graph["count"] == 1
