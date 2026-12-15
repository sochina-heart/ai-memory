"""Graphiti 单独库：地址判定、检索回指、写入去重和命令入口。

不连 Qdrant、不连 Bolt、不调用 Graphiti 的模型。假客户端直接替换
`_GraphitiClient._call`，所以既不开线程，也不读写 `data/`。
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from graphiti_core.nodes import EpisodicNode

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import graphiti_memory as gm
from app import relink

_STAMP = "2026-12-08T00:00:00+00:00"
_WHEN = datetime(2026, 12, 8, tzinfo=UTC)


# --- 地址和分组 ------------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "port"),
    [("bolt://127.0.0.1:7688", 7688), ("bolt://127.0.0.1", 7687)],
)
def test_bolt_port_reads_the_uri_port_or_defaults(uri: str, port: int) -> None:
    assert gm.bolt_port(uri) == port


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("bolt://127.0.0.1:7687", "bolt+ssc://127.0.0.1:7687", True),
        ("bolt://127.0.0.1:7688", "bolt://127.0.0.1:7687", False),
    ],
)
def test_same_endpoint_compares_host_and_port(left: str, right: str, same: bool) -> None:
    assert gm.same_endpoint(left, right) is same


@pytest.mark.parametrize(
    ("user_id", "group"),
    [("project:ab", "project_ab"), ("", "global")],
)
def test_group_id_sanitizes_project_scopes(user_id: str, group: str) -> None:
    assert gm.group_id(user_id) == group


def test_enabled_is_false_without_a_graphiti_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")

    assert gm.enabled() is False


def test_enabled_is_true_when_bolt_endpoints_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")

    assert gm.enabled() is True


def test_enabled_is_true_on_a_separate_bolt_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt+ssc://127.0.0.1:7687")

    assert gm.enabled() is True


# --- 客户端打开 ------------------------------------------------------------


def test_ensure_retries_after_a_failed_open(monkeypatch: pytest.MonkeyPatch) -> None:
    target = gm._GraphitiClient()
    serves: list[int] = []

    def flaky_serve() -> None:
        serves.append(threading.get_ident())
        if len(serves) == 1:
            target._error = RuntimeError("down")
        else:
            target._error = None
            target._graphiti = object()
        target._ready.set()

    def fail_open() -> Any:
        raise AssertionError("_ensure 不应直接打开驱动，那条路径归 _serve")

    monkeypatch.setattr(target, "_serve", flaky_serve)
    monkeypatch.setattr(target, "_open", fail_open)

    with pytest.raises(RuntimeError, match="down"):
        target._ensure()
    assert target._graphiti is None, "开库失败不能留下半成品"
    assert target._thread is not None
    target._thread.join(2.0)

    target._ensure()

    assert target._graphiti is not None
    assert len(serves) == 2, "失败一次之后要允许再开一次"
    assert all(ident != threading.main_thread().ident for ident in serves)


def test_ensure_does_not_start_a_second_serve_while_one_is_still_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = gm._GraphitiClient()
    monkeypatch.setattr(gm, "_OPEN_TIMEOUT_S", 0.05)
    started = threading.Event()
    release = threading.Event()
    serves: list[int] = []
    outcomes: list[BaseException | None] = []

    def slow_serve() -> None:
        serves.append(threading.get_ident())
        started.set()
        assert release.wait(5.0), "_serve 没有被放行"
        target._graphiti = object()
        target._ready.set()

    def fail_open() -> Any:
        raise AssertionError("_ensure 不应直接打开驱动，那条路径归 _serve")

    monkeypatch.setattr(target, "_serve", slow_serve)
    monkeypatch.setattr(target, "_open", fail_open)

    def call_ensure() -> None:
        try:
            target._ensure()
        except BaseException as exc:  # noqa: BLE001 —— 超时类型要断言
            outcomes.append(exc)
        else:
            outcomes.append(None)

    first = threading.Thread(target=call_ensure, daemon=True)
    first.start()
    assert started.wait(2.0), "第一次 _ensure 应该进入 _serve"
    first.join(2.0)
    assert not first.is_alive()
    assert isinstance(outcomes[0], TimeoutError), "开库超时要抛 TimeoutError"

    second = threading.Thread(target=call_ensure, daemon=True)
    second.start()
    second.join(2.0)
    assert not second.is_alive()
    assert len(serves) == 1, "上一次 _serve 还在开库，第二次调用不能再起一个"
    assert isinstance(outcomes[1], TimeoutError), "第二次也要等同一个 ready，不另起线程"

    release.set()
    assert target._thread is not None
    target._thread.join(2.0)
    assert target._graphiti is not None
    assert len(serves) == 1, "整场只允许一次 _serve"


# --- 检索回指 --------------------------------------------------------------


@dataclass(frozen=True)
class _Edge:
    episodes: list[str]
    invalid_at: datetime | None = None
    expired_at: datetime | None = None


@dataclass(frozen=True)
class _Node:
    uuid: str
    name: str | None


class _FakeDriver:
    def __init__(self, *, existing: bool = False) -> None:
        self.existing = existing
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_query(self, cypher: str, **params: Any) -> Any:
        self.calls.append((cypher, params))
        records = [{"uuid": "old"}] if self.existing else []
        return type("Result", (), {"records": records})()


class _FakeGraphiti:
    def __init__(self, edges: list[_Edge] | Exception, *, existing: bool = False) -> None:
        self.edges = edges
        self.driver = _FakeDriver(existing=existing)
        self.search_calls: list[tuple[str, dict[str, Any]]] = []
        self.add_calls: list[dict[str, Any]] = []

    async def search(self, query: str, **kwargs: Any) -> list[_Edge]:
        self.search_calls.append((query, kwargs))
        if isinstance(self.edges, Exception):
            raise self.edges
        return self.edges

    async def add_episode(self, **kwargs: Any) -> None:
        self.add_calls.append(kwargs)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> gm._GraphitiClient:
    target = gm._GraphitiClient()
    monkeypatch.setattr(target, "_call", lambda coro, timeout: asyncio.run(coro))
    return target


def _name_nodes(monkeypatch: pytest.MonkeyPatch, names: dict[str, str | None]) -> None:
    async def fake_get_by_uuids(driver: Any, uuids: list[str]) -> list[_Node]:
        del driver
        return [_Node(uuid, names[uuid]) for uuid in uuids if uuid in names]

    monkeypatch.setattr(EpisodicNode, "get_by_uuids", staticmethod(fake_get_by_uuids))


def test_related_returns_the_episode_name_as_a_memory_id(
    client: gm._GraphitiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _FakeGraphiti([_Edge(["u1"])])
    client._graphiti = graph
    _name_nodes(monkeypatch, {"u1": "fact1"})

    found, ok = client.related(["project:ab"], "qdrant", [], 8)

    assert found == [("fact1", 1.0)]
    assert ok is True
    assert graph.search_calls[0][1]["group_ids"] == ["project_ab"]


def test_related_drops_edges_with_an_invalid_timestamp(
    client: gm._GraphitiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _FakeGraphiti([_Edge(["u1"], invalid_at=datetime(2025, 1, 1, tzinfo=UTC))])
    client._graphiti = graph
    _name_nodes(monkeypatch, {"u1": "fact1"})

    found, ok = client.related(["global"], "qdrant", [], 8)

    assert found == []
    assert ok is True


def test_related_drops_episodes_already_in_seeds(
    client: gm._GraphitiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _FakeGraphiti([_Edge(["u1"])])
    client._graphiti = graph
    _name_nodes(monkeypatch, {"u1": "fact1"})

    found, ok = client.related(["global"], "qdrant", ["fact1"], 8)

    assert found == []
    assert ok is True


def test_related_skips_search_for_an_empty_query(client: gm._GraphitiClient) -> None:
    graph = _FakeGraphiti([_Edge(["u1"])])
    client._graphiti = graph

    found, ok = client.related(["global"], "   ", [], 8)

    assert found == []
    assert ok is True
    assert graph.search_calls == []


def test_related_marks_a_failed_search_unavailable(client: gm._GraphitiClient) -> None:
    client._graphiti = _FakeGraphiti(RuntimeError("search failed"))

    found, ok = client.related(["global"], "qdrant", [], 8)

    assert found == []
    assert ok is False


# --- 写入和回放 ------------------------------------------------------------


def test_ingest_adds_an_episode_named_with_the_memory_id(
    client: gm._GraphitiClient,
) -> None:
    graph = _FakeGraphiti([])
    client._graphiti = graph

    added = client.ingest("project:ab", "fact1", " Qdrant 部署在 服务器 上 ", _WHEN)

    assert added is True
    assert len(graph.add_calls) == 1
    call = graph.add_calls[0]
    assert call["name"] == "fact1"
    assert call["group_id"] == "project_ab"
    assert call["episode_body"] == "Qdrant 部署在 服务器 上"
    assert call["reference_time"] == _WHEN
    assert graph.driver.calls[0][1] == {
        "memory_name": "fact1",
        "group_id": "project_ab",
        "content": "Qdrant 部署在 服务器 上",
    }


def test_ingest_does_not_add_an_existing_episode(client: gm._GraphitiClient) -> None:
    graph = _FakeGraphiti([], existing=True)
    client._graphiti = graph

    assert client.ingest("global", "fact1", "原文", _WHEN) is False
    assert graph.add_calls == []


def test_ingest_status_reports_added_when_the_episode_is_new(
    client: gm._GraphitiClient,
) -> None:
    graph = _FakeGraphiti([])
    client._graphiti = graph

    assert client.ingest_status("global", "fact1", "原文", _WHEN) == "added"
    assert client.ingest("global", "fact1", "原文", _WHEN) is True
    assert len(graph.add_calls) == 2


def test_ingest_status_reports_exists_without_adding(
    client: gm._GraphitiClient,
) -> None:
    graph = _FakeGraphiti([], existing=True)
    client._graphiti = graph

    assert client.ingest_status("global", "fact1", "原文", _WHEN) == "exists"
    assert client.ingest("global", "fact1", "原文", _WHEN) is False
    assert graph.add_calls == []


class _BodyAwareDriver:
    """存在性查询按 content 判断：name 和 group 相同、正文相同才算已经存在。"""

    def __init__(self, stored: set[tuple[str, str, str]]) -> None:
        self.stored = stored
        self.calls: list[dict[str, Any]] = []

    async def execute_query(self, cypher: str, **params: Any) -> Any:
        del cypher
        self.calls.append(params)
        key = (params["memory_name"], params["group_id"], params["content"])
        records = [{"uuid": "old"}] if key in self.stored else []
        return type("Result", (), {"records": records})()


class _BodyAwareGraphiti:
    def __init__(self) -> None:
        self.stored: set[tuple[str, str, str]] = set()
        self.driver = _BodyAwareDriver(self.stored)
        self.add_calls: list[dict[str, Any]] = []

    async def add_episode(self, **kwargs: Any) -> None:
        self.add_calls.append(kwargs)
        self.stored.add((kwargs["name"], kwargs["group_id"], kwargs["episode_body"]))


def test_ingest_status_adds_a_different_body_under_the_same_name(
    client: gm._GraphitiClient,
) -> None:
    graph = _BodyAwareGraphiti()
    client._graphiti = graph

    assert client.ingest_status("global", "fact1", "原文", _WHEN) == "added"
    assert graph.add_calls[0]["name"] == "fact1"

    assert client.ingest_status("global", "fact1", "原文", _WHEN) == "exists"
    assert len(graph.add_calls) == 1, "同名同正文不能重复进抽取"

    assert client.ingest_status("global", "fact1", "Qdrant 部署在 局域网", _WHEN) == "added"
    assert len(graph.add_calls) == 2
    assert graph.add_calls[1]["name"] == "fact1", "不同的正文仍用同一个 name"
    assert graph.add_calls[1]["episode_body"] == "Qdrant 部署在 局域网"


def test_call_cancels_the_timed_out_coroutine_before_the_next_call() -> None:
    target = gm._GraphitiClient()
    target._graphiti = object()
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def serve() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(started.set)
        loop.run_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert started.wait(2.0), "事件循环没有起来"
    target._loop = loop
    seen: list[str] = []

    async def blocked() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            seen.append("cancelled")
            raise

    async def quick() -> str:
        return "ok"

    try:
        with pytest.raises(TimeoutError):
            target._call(blocked(), 0.2)

        assert seen == ["cancelled"], "超时的协程必须收到 CancelledError 并退出"

        assert target._call(quick(), 1.0) == "ok", "上一轮任务退出后下一次调用要能跑完"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2.0)
        assert not thread.is_alive(), "事件循环线程没有停掉"
        loop.close()


def test_ingest_status_reports_failed_when_the_call_raises(
    client: gm._GraphitiClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def boom(coro: Any, timeout: float) -> str:
        del timeout
        calls.append(1)
        coro.close()
        raise RuntimeError("gateway down")

    monkeypatch.setattr(client, "_call", boom)

    assert client.ingest_status("global", "fact1", "原文", _WHEN) == "failed"
    assert client.ingest("global", "fact1", "原文", _WHEN) is False
    assert len(calls) == 2


@pytest.mark.parametrize(("body", "memory_id"), [("", "fact1"), ("原文", "")])
def test_ingest_status_reports_failed_for_an_empty_body_or_id(
    client: gm._GraphitiClient,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    memory_id: str,
) -> None:
    calls: list[int] = []

    def fail(coro: Any, timeout: float) -> str:
        del coro, timeout
        calls.append(1)
        raise AssertionError("空正文或空 id 不应调用客户端")

    client._graphiti = None
    monkeypatch.setattr(client, "_call", fail)

    assert client.ingest_status("global", memory_id, body, _WHEN) == "failed"
    assert calls == []


@dataclass(frozen=True)
class _Point:
    id: str
    payload: dict[str, Any]


def test_replay_sends_fact_ids_to_graphiti_without_the_llm_or_neo4j(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    points = [
        _Point(
            "ep1",
            {
                "data": "Qdrant 部署在局域网的 服务器 上",
                "distilled_on": _STAMP,
                "created_at": _STAMP,
            },
        ),
        _Point("fact1", {"data": "Qdrant 部署在局域网", "kind": "fact", "episode_id": "ep1"}),
    ]
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter(points))
    ingested: list[tuple[str, str, str, datetime]] = []

    def fake_ingest(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        ingested.append((user_id, memory_id, text, when))
        return "added"

    monkeypatch.setattr(gm, "ingest_status", fake_ingest)

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("Graphiti 回放不应再调用模型或写 Neo4j")

    monkeypatch.setattr(rt, "_llm_summary", fail)
    monkeypatch.setattr(rt.GRAPH, "relate", fail)

    result = bg.replay_entity_links()

    assert result["ok"] is True
    assert result["links"] == 1
    assert ingested == [("global", "fact1", "Qdrant 部署在局域网的 服务器 上", _WHEN)]


def test_replay_sends_every_fact_id_of_one_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    body = "Qdrant 部署在局域网的 服务器 上"
    points = [
        _Point("ep1", {"data": body, "distilled_on": _STAMP, "created_at": _STAMP}),
        _Point("fact1", {"data": "Qdrant 部署在局域网", "kind": "fact", "episode_id": "ep1"}),
        _Point("fact2", {"data": "服务器 在局域网里", "kind": "fact", "episode_id": "ep1"}),
    ]
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter(points))
    ingested: list[tuple[str, str, str, datetime]] = []

    def fake_ingest(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        ingested.append((user_id, memory_id, text, when))
        return "added"

    monkeypatch.setattr(gm, "ingest_status", fake_ingest)

    result = bg.replay_entity_links()

    assert result["ok"] is True
    assert result["links"] == 2, "一篇原文里的两条事实各投递一次"
    assert [(user_id, anchor_id, text) for user_id, anchor_id, text, _when in ingested] == [
        ("global", "fact1", body),
        ("global", "fact2", body),
    ], "不能只留下 scroll 遇到的最后一条"


# --- 命令入口 --------------------------------------------------------------


def test_relink_main_refuses_a_production_collection_with_graphiti_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "COLLECTION", "ai-memory-v4")
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.delenv("AI_MEMORY_RELINK_ALLOW_PROD", raising=False)

    def fail(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("拒绝生产集合时不应打开 Qdrant")

    monkeypatch.setattr(rt, "_open_qdrant", fail)
    monkeypatch.setattr(rt, "_connect_memory", fail)

    assert relink.main() == 2
