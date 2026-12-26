"""原文重抽实体关系：事实归属、只收 LINK、拒绝写生产、回放与命令入口。"""

from __future__ import annotations

import sys
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import consolidate, graph_store, relink

_EPISODE_TEXT = "Qdrant 部署在局域网的 服务器 上"
_FACT_TEXT = "Qdrant 部署在局域网"
_STAMP = "2026-12-08T00:00:00Z"


@dataclass(frozen=True)
class _Point:
    id: str
    payload: dict[str, Any]


def _episode(point_id: str = "ep1", *, text: str = _EPISODE_TEXT, **extra: Any) -> _Point:
    payload = {"data": text, "distilled_on": _STAMP}
    payload.update(extra)
    return _Point(point_id, payload)


def _fact(point_id: str = "fact1", *, text: str = _FACT_TEXT, episode_id: str = "ep1") -> _Point:
    return _Point(
        point_id,
        {"data": text, "kind": "fact", "episode_id": episode_id},
    )


# --- 挂到哪条记忆 ----------------------------------------------------------


def test_attribute_link_uses_the_fact_of_the_matching_episode() -> None:
    result = consolidate.attribute_link(
        "Qdrant",
        "局域网",
        [("ep1", _EPISODE_TEXT)],
        [consolidate.LinkedFact("fact1", _FACT_TEXT, "ep1")],
    )

    assert result == "fact1"


def test_attribute_link_uses_a_fact_even_when_its_text_lacks_both_names() -> None:
    result = consolidate.attribute_link(
        "Qdrant",
        "局域网",
        [("ep1", _EPISODE_TEXT)],
        [consolidate.LinkedFact("fact1", "备份放在 服务器 上", "ep1")],
    )

    assert result == "fact1"


def test_attribute_link_prefers_the_later_fact_that_carries_both_names() -> None:
    result = consolidate.attribute_link(
        "Qdrant",
        "局域网",
        [("ep1", _EPISODE_TEXT)],
        [
            consolidate.LinkedFact("fact-old", "备份放在 服务器 上", "ep1"),
            consolidate.LinkedFact("fact-new", _FACT_TEXT, "ep1"),
        ],
    )

    assert result == "fact-new"


def test_attribute_link_falls_back_to_the_episode_id_without_a_fact() -> None:
    result = consolidate.attribute_link("Qdrant", "局域网", [("ep1", _EPISODE_TEXT)], [])

    assert result == "ep1"


def test_attribute_link_returns_empty_when_names_are_in_different_episodes() -> None:
    result = consolidate.attribute_link(
        "Qdrant",
        "局域网",
        [("ep1", "Qdrant 部署在 服务器 上"), ("ep2", "局域网在机房里")],
        [],
    )

    assert result == ""


def test_attribute_link_takes_the_later_episode_when_only_it_has_a_fact() -> None:
    result = consolidate.attribute_link(
        "Qdrant",
        "局域网",
        [("ep1", "Qdrant 部署在 服务器 上"), ("ep2", _EPISODE_TEXT)],
        [consolidate.LinkedFact("fact2", _FACT_TEXT, "ep2")],
    )

    assert result == "fact2"


def test_attribute_link_returns_empty_for_an_empty_source_name() -> None:
    result = consolidate.attribute_link("", "局域网", [("ep1", _EPISODE_TEXT)], [])

    assert result == ""


# --- 只收关系 --------------------------------------------------------------


def test_only_links_keeps_only_the_link_action() -> None:
    raw = "\n".join(
        [
            "FACT fact Qdrant 部署在局域网的 服务器 上",
            "SUPERSEDE fact 新的说法 | 旧的说法",
            "LINK Qdrant | 部署在 | 局域网",
            "PROMOTE fact 这是要放进核心记忆的一句话",
            "NONE",
        ]
    )

    actions = consolidate.only_links(consolidate.parse_lines(raw))

    assert [(item.op, item.source, item.relation, item.target) for item in actions] == [
        ("link", "Qdrant", "部署在", "局域网")
    ]


def test_build_link_prompt_shows_only_episode_text() -> None:
    prompt = consolidate.build_link_prompt("global", [_EPISODE_TEXT])

    assert _EPISODE_TEXT in prompt
    assert "已有事实" not in prompt


# --- 拒绝写到生产 ----------------------------------------------------------


def test_neo4j_host_reads_the_host_from_a_bolt_uri() -> None:
    assert relink.neo4j_host("bolt+ssc://127.0.0.1:7687") == "127.0.0.1"


@pytest.mark.parametrize(
    ("collection", "uri"),
    [
        ("dev-ai-memory-v4", "bolt+ssc://127.0.0.1:7687"),
    ],
)
def test_relink_refusal_allows_local_dev(collection: str, uri: str) -> None:
    assert relink.relink_refusal(collection, uri) is None


@pytest.mark.parametrize(
    ("collection", "uri"),
    [
        ("ai-memory-v4", "bolt://127.0.0.1:7687"),
        ("", "bolt://127.0.0.1:7687"),
        ("dev-ai-memory-v4", ""),
        ("dev-ai-memory-v4", "bolt://192.0.2.22:7687"),
    ],
)
def test_relink_refusal_blocks_production_targets(collection: str, uri: str) -> None:
    assert relink.relink_refusal(collection, uri)


# --- 哪些原文可以再抽 ------------------------------------------------------


def test_relink_episode_accepts_an_already_distilled_plain_episode() -> None:
    payload = {"data": _EPISODE_TEXT, "distilled_on": _STAMP}

    assert bg._is_relink_episode(payload) is True

    del payload["distilled_on"]
    assert bg._is_relink_episode(payload) is True


@pytest.mark.parametrize(
    "payload",
    [
        {"data": _EPISODE_TEXT, "source": "document", "distilled_on": _STAMP},
        {"data": _EPISODE_TEXT, "source": "core", "distilled_on": _STAMP},
        {"data": "git status", "kind": "fact", "distilled_on": _STAMP},
    ],
)
def test_relink_episode_still_excludes_non_episodes(payload: dict[str, Any]) -> None:
    assert bg._is_relink_episode(payload) is False


# --- 回放 ------------------------------------------------------------------


class _ReplaySpy:
    def __init__(self) -> None:
        self.points: list[_Point] = []
        self.relate_calls: list[dict[str, Any]] = []
        self.model_calls: list[tuple[str, str | None]] = []
        self.reply = ""
        self.raises: Exception | None = None

    def relate(self, **kwargs: Any) -> None:
        self.relate_calls.append(kwargs)

    def model(self, prompt: str, system: str | None = None, **kwargs: Any) -> str:
        del kwargs
        self.model_calls.append((prompt, system))
        if self.raises is not None:
            raise self.raises
        return self.reply


@pytest.fixture()
def replay_env(monkeypatch: pytest.MonkeyPatch) -> _ReplaySpy:
    """假 Qdrant 客户端、假图开关和假模型；不连 Qdrant、不连 Neo4j。"""
    spy = _ReplaySpy()
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(type(rt.GRAPH), "enabled", property(lambda _self: True))
    monkeypatch.setattr(rt.GRAPH, "relate", spy.relate)
    monkeypatch.setattr(rt, "_llm_summary", spy.model)
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter(spy.points))
    return spy


def test_replay_writes_one_link_for_a_distilled_episode(replay_env: _ReplaySpy) -> None:
    episode = _episode()
    fact = _fact()
    replay_env.points = [episode, fact]
    before = deepcopy([episode.payload, fact.payload])
    replay_env.reply = "LINK Qdrant | 部署在 | 局域网"

    result = bg.replay_entity_links()

    assert result["ok"] is True
    assert result["links"] == 1
    assert result["episodes"] == 1
    assert len(replay_env.relate_calls) == 1
    call = replay_env.relate_calls[0]
    assert call["fact_id"] == "fact1"
    assert call["source"] == "Qdrant"
    assert call["target"] == "局域网"
    assert replay_env.model_calls[0][1] is consolidate.LINK_PROMPT
    assert [episode.payload, fact.payload] == before


def test_replay_ignores_a_fact_only_reply(replay_env: _ReplaySpy) -> None:
    replay_env.points = [_episode(), _fact()]
    replay_env.reply = "FACT fact Qdrant 部署在局域网"

    result = bg.replay_entity_links()

    assert result["links"] == 0
    assert replay_env.relate_calls == []


def test_replay_skips_a_link_whose_names_are_in_different_episodes(
    replay_env: _ReplaySpy,
) -> None:
    replay_env.points = [
        _episode("ep1", text="Qdrant 部署在 服务器 上"),
        _episode("ep2", text="局域网在机房里"),
    ]
    replay_env.reply = "LINK Qdrant | 部署在 | 局域网"

    result = bg.replay_entity_links()

    assert result["ok"] is True
    assert result["skipped"] >= 1
    assert replay_env.relate_calls == []


def test_replay_skips_a_batch_when_the_model_raises(replay_env: _ReplaySpy) -> None:
    replay_env.points = [_episode(), _fact()]
    replay_env.raises = RuntimeError("模型不可用")

    result = bg.replay_entity_links()

    assert result["ok"] is True
    assert result["skipped"] >= 1
    assert replay_env.relate_calls == []


def test_replay_never_calls_the_model_for_a_document_point(
    replay_env: _ReplaySpy,
) -> None:
    replay_env.points = [_episode("ep1", source="document")]
    replay_env.reply = "LINK Qdrant | 部署在 | 局域网"

    result = bg.replay_entity_links()

    assert result["episodes"] == 0
    assert replay_env.model_calls == []


def test_replay_never_calls_the_model_for_a_fact_point(replay_env: _ReplaySpy) -> None:
    replay_env.points = [_Point("fact1", {"data": _FACT_TEXT, "kind": "fact"})]
    replay_env.reply = "LINK Qdrant | 部署在 | 局域网"

    result = bg.replay_entity_links()

    assert result["episodes"] == 0
    assert replay_env.model_calls == []


def test_replay_requires_qdrant(replay_env: _ReplaySpy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    result = bg.replay_entity_links()

    assert result["ok"] is False
    assert "qdrant" in result["error"].lower()
    assert replay_env.relate_calls == []


def test_replay_requires_neo4j(replay_env: _ReplaySpy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(rt.GRAPH), "enabled", property(lambda _self: False))

    result = bg.replay_entity_links()

    assert result["ok"] is False
    assert "neo4j" in result["error"].lower()
    assert replay_env.relate_calls == []


# --- 命令入口 --------------------------------------------------------------


@pytest.mark.parametrize(
    ("collection", "uri"),
    [
        ("ai-memory-v4", "bolt://127.0.0.1:7687"),
        ("dev-ai-memory-v4", "bolt://192.0.2.22:7687"),
    ],
)
def test_main_refuses_production_targets_before_opening_qdrant(
    collection: str, uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "COLLECTION", collection)
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", uri)

    def fail_if_called() -> None:
        raise AssertionError("_open_qdrant must not be called")

    monkeypatch.setattr(rt, "_open_qdrant", fail_if_called)

    assert relink.main() == 2


# --- 分片回填 --------------------------------------------------------------


class _InfoLog:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.lines.append(message % args if args else message)

    def warning(self, message: str, *args: Any) -> None:
        del message, args

    def error(self, message: str, *args: Any) -> None:
        del message, args


@pytest.mark.parametrize("argv", [[], ["--relink"]])
def test_parse_shard_without_a_flag_replays_everything(argv: list[str]) -> None:
    assert relink.parse_shard(argv) is None


@pytest.mark.parametrize(
    ("argv", "shard"),
    [
        (["--shard", "0/3"], (0, 3)),
        (["--shard=2/3"], (2, 3)),
    ],
)
def test_parse_shard_accepts_both_flag_forms(argv: list[str], shard: tuple[int, int]) -> None:
    assert relink.parse_shard(argv) == shard


@pytest.mark.parametrize(
    "raw",
    ["3/3", "-1/3", "1/0", "abc/3", "1"],
)
def test_parse_shard_rejects_an_out_of_range_or_malformed_slice(raw: str) -> None:
    with pytest.raises(ValueError):
        relink.parse_shard(["--shard", raw])


def test_main_returns_two_for_an_out_of_range_shard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["app.relink", "--shard", "3/3"])

    def fail_if_called(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("越界分片不能触发回放")

    monkeypatch.setattr(bg, "replay_entity_links", fail_if_called)

    assert relink.main() == 2


def test_shard_users_keeps_only_one_sorted_slice() -> None:
    users = {name: [name] for name in ("c", "a", "b")}

    assert list(bg._shard_users(users, (1, 3))) == ["b"]
    assert list(bg._shard_users(users, (0, 2))) == ["a", "c"]
    assert list(bg._shard_users(users, None)) == ["c", "a", "b"]
    assert list(bg._shard_users(users, (1, 3))) == list(bg._shard_users(users, (1, 3))), (
        "同一分片两次结果一致"
    )


def test_replay_entity_links_honours_the_shard_without_graphiti(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setattr(graph_store, "current_name", lambda: "projection")
    monkeypatch.setattr(rt, "GRAPH", type("Graph", (), {"enabled": True})())
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    log = _InfoLog()
    monkeypatch.setattr(rt, "logger", log)
    points = [_episode(f"ep-{user}", user_id=user) for user in ("c", "a", "b")]
    for point in points:
        point.payload["data"] = f"{point.id} Qdrant 部署在 服务器 上"
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter(points))
    seen: list[tuple[str, list[str]]] = []

    def fake_batch(user_id: str, episodes: list[tuple[str, str, str | None]], facts: Any) -> Any:
        del facts
        seen.append((user_id, [item[0] for item in episodes]))
        return len(episodes), 0

    monkeypatch.setattr(bg, "_relink_batch", fake_batch)

    result = bg.replay_entity_links((1, 3))

    assert result["ok"] is True
    assert seen == [("b", ["ep-b"])]
    assert (result["users"], result["episodes"]) == (1, 1)
    assert any("shard=1/3" in line for line in log.lines)


def test_replay_entity_links_logs_all_shards_without_a_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setattr(graph_store, "current_name", lambda: "projection")
    monkeypatch.setattr(rt, "GRAPH", type("Graph", (), {"enabled": True})())
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    log = _InfoLog()
    monkeypatch.setattr(rt, "logger", log)
    point = _episode("ep-a")
    point.payload["data"] = "Qdrant 部署在 服务器 上"
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter([point]))
    monkeypatch.setattr(bg, "_relink_batch", lambda *a, **k: (1, 0))

    result = bg.replay_entity_links(None)

    assert result["users"] == 1
    assert any("shard=all" in line for line in log.lines)
