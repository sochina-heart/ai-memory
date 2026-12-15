"""Same-scope cosine dedupe. Search scores are not similarity on the fake store."""

from __future__ import annotations

import pytest

from app import ai_memory_mcp
from app.retrieval import cosine_similarity
from tests.fakes import World, _patch_hub


class _Embed:
    def __init__(self, vector: list[float]) -> None:
        self.vector = vector

    def embed(self, text: str, action: str) -> list[float]:
        del text, action
        return list(self.vector)


def _seed(world: World, vector: list[float], **extra: object) -> None:
    world.add("old-1", "Use redis for the distill queue.", user_id="global", score=0.8, **extra)
    world.vectors["old-1"] = list(vector)


def test_cosine_similarity_handles_identical_orthogonal_and_invalid_vectors() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 0.0], [0.6, 0.8]) == pytest.approx(0.6)
    assert cosine_similarity([1.0], [1.0, 0.0]) is None
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) is None


def test_near_duplicate_reuses_the_existing_memory(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add("Prefer redis when the distill queue backs up.")

    assert result["ok"] is True
    assert result["deduped"] == [
        {
            "id": "old-1",
            "memory": "Use redis for the distill queue.",
            "event": "DEDUPED",
        }
    ]
    assert world.memory.add_calls == []


def test_below_threshold_still_stores(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([0.6, 0.8])

    result = ai_memory_mcp.memory_add("A different decision about the backup window.")

    assert result["ok"] is True
    assert result["deduped"] == []
    assert len(world.memory.add_calls) == 1


def test_zero_threshold_disables_near_merge(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([1.0, 0.0])
    _patch_hub(monkeypatch, "DEDUPE_COSINE", 0.0)

    result = ai_memory_mcp.memory_add("Prefer redis when the distill queue backs up.")

    assert result["deduped"] == []
    assert len(world.memory.add_calls) == 1


def test_hidden_neighbor_is_not_reused(world: World) -> None:
    _seed(world, [1.0, 0.0], superseded_by="gone")
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add("Prefer redis when the distill queue backs up.")

    assert result["deduped"] == []
    assert len(world.memory.add_calls) == 1


def test_other_scope_is_not_reused(world: World) -> None:
    world.add("old-1", "Use redis for the distill queue.", user_id="other-scope", score=0.8)
    world.vectors["old-1"] = [1.0, 0.0]
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add("Prefer redis when the distill queue backs up.")

    assert result["deduped"] == []
    assert len(world.memory.add_calls) == 1


def test_exact_text_still_dedupes_without_a_vector(world: World) -> None:
    first = ai_memory_mcp.memory_add("keep it simple")
    second = ai_memory_mcp.memory_add("keep it simple")

    assert second["deduped"] == [
        {"id": first["ids"][0], "memory": "keep it simple", "event": "DEDUPED"}
    ]
    assert len(world.memory.add_calls) == 1


_LONGER = "Use redis for the distill queue. Bind it to 127.0.0.1:55379."


def test_longer_text_supersedes_the_shorter_neighbor(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add(_LONGER)

    new_id = result["ids"][0]
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["deduped"] == []
    assert result["supersedes"] == "old-1"
    assert result["superseded"] is True
    assert world.points[new_id]["supersedes"] == "old-1"
    assert world.points["old-1"]["superseded_by"] == new_id
    assert "invalid_at" in world.points["old-1"]
    assert "valid_to" in world.points["old-1"]
    assert world.graph.superseded[0]["old_id"] == "old-1"
    assert world.graph.superseded[0]["new_id"] == new_id


def test_longer_text_below_threshold_still_stores(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([0.6, 0.8])

    result = ai_memory_mcp.memory_add(_LONGER)

    assert result["ok"] is True
    assert result["deduped"] == []
    assert result["count"] == 1
    assert len(world.memory.add_calls) == 1
    assert "superseded_by" not in world.points["old-1"]
    assert world.graph.superseded == []


def test_folded_text_that_contains_the_neighbor_supersedes_it(world: World) -> None:
    world.add("old-1", "Use Redis for the queue.", user_id="global", score=0.8)
    world.vectors["old-1"] = [1.0, 0.0]
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add("use redis for the queue, and bind 127.0.0.1:55379")

    new_id = result["ids"][0]
    assert result["deduped"] == []
    assert result["supersedes"] == "old-1"
    assert result["superseded"] is True
    assert world.points["old-1"]["superseded_by"] == new_id


def test_explicit_supersedes_keeps_the_longer_text(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add(_LONGER, supersedes="old-1")

    new_id = result["ids"][0]
    assert result["superseded"] is True
    assert "supersede_error" not in result
    assert len(world.memory.add_calls) == 1
    assert world.points["old-1"]["superseded_by"] == new_id


def test_explicit_supersedes_elsewhere_hides_only_that_one(world: World) -> None:
    _seed(world, [1.0, 0.0])
    world.add("p-other", "keep the backup on webdav")
    world.memory.embedding_model = _Embed([1.0, 0.0])

    result = ai_memory_mcp.memory_add(_LONGER, supersedes="p-other")

    new_id = result["ids"][0]
    assert result["superseded"] is True
    assert world.points["p-other"]["superseded_by"] == new_id
    assert "superseded_by" not in world.points["old-1"]
