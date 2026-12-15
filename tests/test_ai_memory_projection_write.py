"""Coverage for the MCP tools in `app.ai_memory_mcp` — 投影退出链接写入.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_runtime
from tests.fakes import World

_LINK_REPLY = "LINK Qdrant | 部署在 | 局域网"


def _select_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")


# --- 投影退出链接写入 ------------------------------------------------------


def test_distill_graphiti_selected_writes_no_projection_link(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    world.add("ep1", "Qdrant 走局域网，不再走 外部代理", kind="episode")
    world.memory.llm.responses = [_LINK_REPLY]

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应写投影")

    monkeypatch.setattr(ai_memory_runtime.GRAPH, "relate", fail, raising=False)
    monkeypatch.setattr(ai_memory_background, "_enqueue_graphiti", lambda *a, **k: True)

    counts = ai_memory_mcp._distill_group("global", ["ep1"])

    assert counts["links"] == 0


def test_distill_projection_selected_writes_one_link(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    world.add("ep1", "Qdrant 走局域网，不再走 外部代理", kind="episode")
    world.memory.llm.responses = [_LINK_REPLY]
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ai_memory_runtime.GRAPH, "relate", lambda **kw: calls.append(kw), raising=False
    )

    counts = ai_memory_mcp._distill_group("global", ["ep1"])

    assert counts["links"] == 1
    assert len(calls) == 1
    assert calls[0]["source"] == "Qdrant"
    assert calls[0]["target"] == "局域网"
    assert calls[0]["fact_id"] == "ep1"


def test_evolve_graphiti_selected_writes_no_projection_link(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    world.add("f1", "Qdrant 走局域网", kind="fact")
    world.memory.llm.responses = [_LINK_REPLY]

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应写投影")

    monkeypatch.setattr(ai_memory_runtime.GRAPH, "relate", fail, raising=False)
    queued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: queued.append(args) or True
    )

    counts = ai_memory_background._evolve_group("global", ["f1"])

    assert counts["links"] == 0
    assert len(queued) == 1, "LINK 行要搭在新事实或原事实上进 Graphiti"
    user_id, episode_id, anchor_id, text, _when = queued[0]
    assert (user_id, episode_id, anchor_id) == ("global", "f1", "f1")
    assert text == "Qdrant 部署在 局域网"


def test_evolve_graphiti_queues_the_new_fact_with_its_link_line(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    world.add("f1", "Qdrant 走 外部代理", kind="fact", source="distilled_fact")
    world.add("f2", "Qdrant 部署在 局域网；平时走 外部代理", kind="fact", source="distilled_fact")
    world.memory.llm.responses = [
        "SUPERSEDE decision Qdrant 部署在 局域网 | Qdrant 走 外部代理\n" + _LINK_REPLY
    ]

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应写投影")

    monkeypatch.setattr(ai_memory_runtime.GRAPH, "relate", fail, raising=False)
    queued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: queued.append(args) or True
    )

    counts = ai_memory_background._evolve_group("global", ["f1", "f2"])

    assert counts["facts"] == 1
    assert counts["links"] == 0
    assert len(queued) == 1
    user_id, episode_id, anchor_id, text, _when = queued[0]
    assert (user_id, episode_id, anchor_id) == ("global", "srv1", "srv1")
    assert episode_id != "f1", "anchor 是新事实 id，不是被取代的旧事实"
    assert text.startswith("Qdrant 部署在 局域网")
    assert text.endswith("\nQdrant 部署在 局域网"), "LINK 行拼在新事实正文最后"


def test_evolve_graphiti_attributes_the_link_to_the_fact_that_names_both_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    world.add("f1", "别的系统走公网", kind="fact")
    world.add("f2", "Qdrant 走局域网", kind="fact")
    world.memory.llm.responses = [_LINK_REPLY]

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 选中时不应写投影")

    monkeypatch.setattr(ai_memory_runtime.GRAPH, "relate", fail, raising=False)
    queued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: queued.append(args) or True
    )

    counts = ai_memory_background._evolve_group("global", ["f1", "f2"])

    assert counts["links"] == 0
    assert len(queued) == 1, "LINK 行要搭在含有两端的事实上进 Graphiti"
    user_id, episode_id, anchor_id, text, _when = queued[0]
    assert (user_id, episode_id, anchor_id) == ("global", "f2", "f2"), (
        "anchor 是正文同时出现两端的 f2，不是第一条 f1"
    )
    assert text == "Qdrant 部署在 局域网"


def test_evolve_writes_no_projection_link_once_projection_is_retired(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    world.add("f1", "Qdrant 走局域网", kind="fact")
    world.memory.llm.responses = [_LINK_REPLY]
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ai_memory_runtime.GRAPH, "relate", lambda **kw: calls.append(kw), raising=False
    )

    counts = ai_memory_background._evolve_group("global", ["f1"])

    assert counts["links"] == 0
    assert calls == []
