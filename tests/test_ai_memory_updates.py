"""Coverage for the MCP tools in `app.ai_memory_mcp` — 更新、删除与读取单条.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

from app import ai_memory_mcp, policy
from tests.fakes import World

# --- update, delete, get ---------------------------------------------------


def test_update_text_refreshes_the_hash_and_the_graph(world: World) -> None:
    world.add("p1", "old text", score=0.5)

    result = ai_memory_mcp.memory_update("p1", text="new text", category="decision")

    assert result["ok"] is True
    assert result["category"] == "decision"
    call = world.memory.update_calls[0]
    assert call["memory_id"] == "p1"
    assert call["text"] == "new text"
    assert call["metadata"] == {
        "norm_hash": policy.text_digest("new text"),
        "category": "decision",
    }
    assert world.graph.touched[0] == {"memory_id": "p1", "text": "new text", "category": "decision"}


def test_update_text_requeues_an_episode_and_leaves_a_fact(world: World) -> None:
    world.add(
        "ep1",
        "old episode",
        kind="episode",
        distilled_on="2026-01-01T00:00:00+00:00",
    )
    world.add(
        "fact1",
        "old fact",
        kind="fact",
        source="distilled_fact",
        distilled_on="2026-01-01T00:00:00+00:00",
    )

    episode = ai_memory_mcp.memory_update("ep1", text="new episode text")
    fact = ai_memory_mcp.memory_update("fact1", text="new fact text")

    assert episode["ok"] is True
    assert fact["ok"] is True
    assert "distilled_on" not in world.points["ep1"]
    assert world.points["fact1"]["distilled_on"] == "2026-01-01T00:00:00+00:00"
    assert world.distilled == [("global", "ep1")]


def test_update_clear_expiration_passes_none(world: World) -> None:
    result = ai_memory_mcp.memory_update("p1", clear_expiration=True)
    assert result["expiration_date"] is None
    assert world.memory.update_calls[0]["expiration_date"] is None


def test_update_rejects_incomplete_or_conflicting_arguments(world: World) -> None:
    assert ai_memory_mcp.memory_update("")["error"] == "memory_id is required"
    assert (
        ai_memory_mcp.memory_update("p1")["error"]
        == "pass text, category, expiration_date, protected, or tags"
    )
    assert (
        ai_memory_mcp.memory_update("p1", category="auto")["error"] == "category auto requires text"
    )
    assert (
        "not both"
        in ai_memory_mcp.memory_update("p1", expiration_date="2026-12-01", clear_expiration=True)[
            "error"
        ]
    )
    assert "too long" in ai_memory_mcp.memory_update("p1", text="x" * 4001)["error"]
    assert world.memory.update_calls == []


def test_delete_removes_the_point_and_the_graph_node(world: World) -> None:
    world.add("p1", "temporary fact", score=0.5)

    result = ai_memory_mcp.memory_delete("p1")

    assert result["ok"] is True
    assert world.memory.delete_calls == ["p1"]
    assert world.graph.deleted == ["p1"]


def test_get_reports_superseded_memories_as_inactive(world: World) -> None:
    world.add("p1", "old decision", superseded_by="p2", invalid_at="2026-01-01T00:00:00+00:00")

    result = ai_memory_mcp.memory_get("p1")

    assert result["ok"] is True
    assert result["found"] is True
    assert result["active"] is False
    assert result["memory"]["memory"] == "old decision"


def test_get_reports_a_missing_point(world: World) -> None:
    result = ai_memory_mcp.memory_get("nope")
    assert result["ok"] is False
    assert result["error"] == "memory not found"
