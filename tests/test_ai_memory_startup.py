"""Coverage for the MCP tools in `app.ai_memory_mcp` — 启动、去重与惰性client.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_mcp, ai_memory_runtime
from tests.fakes import World, _patch_hub

# --- startup ---------------------------------------------------------------


def test_import_leaves_the_store_client_unbuilt() -> None:
    assert isinstance(ai_memory_runtime.memory, ai_memory_runtime._LazyStore)


def test_lazy_store_builds_once(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []

    class Built:
        marker = "ready"

    def fake_open() -> str:
        return "client"

    def fake_build(client: Any) -> Built:
        built.append(client)
        return Built()

    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)
    monkeypatch.setattr(ai_memory_runtime, "_open_qdrant", fake_open)
    monkeypatch.setattr(ai_memory_runtime, "_build_store", fake_build)

    lazy = ai_memory_mcp._LazyStore()
    assert built == []
    assert lazy.marker == "ready"
    assert lazy.marker == "ready"
    assert built == ["client"]


# --- exact-text dedupe -----------------------------------------------------


def test_find_duplicate_returns_the_active_point(world: World) -> None:
    world.add("p1", "use Redis for the distill queue")
    found = ai_memory_mcp._find_duplicate(["global"], "USE redis  for the distill queue.")
    assert found == {
        "id": "p1",
        "memory": "use Redis for the distill queue",
        "event": "DEDUPED",
    }


def test_find_duplicate_ignores_hidden_points(world: World) -> None:
    world.add("p1", "old decision", superseded_by="p2", invalid_at="2026-01-01T00:00:00+00:00")
    assert ai_memory_mcp._find_duplicate(["global"], "old decision") is None


def test_find_duplicate_returns_none_when_disabled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "duplicate text")
    _patch_hub(monkeypatch, "DEDUPE_ENABLED", False)
    assert ai_memory_mcp._find_duplicate(["global"], "duplicate text") is None
    assert world.qdrant.scrolls == 0


def test_find_duplicate_returns_none_without_qdrant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "duplicate text")
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)
    assert ai_memory_mcp._find_duplicate(["global"], "duplicate text") is None


def test_find_duplicate_survives_a_store_error(world: World) -> None:
    world.add("p1", "duplicate text")
    world.qdrant.fail_scroll = True
    assert ai_memory_mcp._find_duplicate(["global"], "duplicate text") is None
