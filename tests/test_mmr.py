"""MMR pushes a near copy down when a different hit is almost as relevant."""

from __future__ import annotations

from app import ai_memory_mcp, ai_memory_runtime
from app.retrieval import mmr_select
from tests.fakes import World


def test_mmr_keeps_relevance_order_when_lambda_is_one() -> None:
    ids = mmr_select(
        ["a", "b", "c"],
        {"a": 0.2, "b": 0.9, "c": 0.5},
        {"a": ["one"], "b": ["two"], "c": ["three"]},
        3,
        lam=1.0,
    )
    assert ids == ["b", "c", "a"]


def test_mmr_swaps_in_a_different_fact_ahead_of_a_copy() -> None:
    copy = ["qdrant", "listens", "port", "6333", "nas"]
    other = ["nightly", "backup", "webdav"]
    ids = mmr_select(
        ["dup-a", "dup-b", "other"],
        {"dup-a": 0.99, "dup-b": 0.981, "other": 0.98},
        {"dup-a": copy, "dup-b": [*copy, "box"], "other": other},
        2,
        lam=0.7,
    )
    assert ids == ["dup-a", "other"]


def test_search_does_not_stack_two_copies_at_the_top(world: World) -> None:
    world.add(
        "dup-a",
        "Qdrant listens on port 6333 on the server",
        score=0.99,
        category="fact",
        kind="episode",
    )
    world.add(
        "dup-b",
        "Qdrant listens on port 6333 on the server box",
        score=0.981,
        category="fact",
        kind="episode",
    )
    world.add(
        "other",
        "Nightly backup target is WebDAV under data backups",
        score=0.98,
        category="fact",
        kind="episode",
    )

    result = ai_memory_mcp.memory_search("qdrant 6333", mode="semantic", limit=2)

    assert result["ok"] is True
    assert [item["id"] for item in result["results"]] == ["dup-a", "other"]
    assert ai_memory_runtime.MMR_LAMBDA == 0.7
