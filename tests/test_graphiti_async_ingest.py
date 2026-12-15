"""Graphiti 抽取异步投递：投递、消费、distill 收尾、护栏、health 与队列热切换。

不连 Qdrant、不连 Neo4j、不调 Graphiti 的模型。队列、计数和 Graphiti 客户端全部
替换成假对象；消费线程在用例结束前收到停止信号，不把任务留给下一条用例。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_background,
    ai_memory_mcp,
    ai_memory_runtime,
    graph_store,
    graphiti_memory,
    secret_store,
)
from app.distill_queue import MemoryDistillQueue
from tests.fakes import World, _patch_hub

_WHEN = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
_LINK_REPLY = "LINK Qdrant | 部署在 | 局域网"


class _FastGraphitiQueue(MemoryDistillQueue):
    """消费线程正常会在空队列上阻塞 20 秒，用例收尾会被拖住。"""

    def get(self, timeout: float) -> tuple[str, str] | None:
        return super().get(0.02)


class _RefusingQueue(MemoryDistillQueue):
    def put(self, user_id: str, memory_id: str) -> bool:
        del user_id, memory_id
        return False


class _OpenedQueue:
    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = 0

    def depth(self) -> int:
        return 0

    def close(self) -> None:
        self.closed += 1

    def put(self, user_id: str, memory_id: str) -> bool:
        del user_id, memory_id
        return True

    def get(self, timeout: float) -> None:
        del timeout
        return None


class _LogCapture:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.lines.append(message % args if args else message)

    def warning(self, message: str, *args: Any) -> None:
        self.lines.append(message % args if args else message)

    def error(self, message: str, *args: Any) -> None:
        self.lines.append(message % args if args else message)

    def debug(self, message: str, *args: Any) -> None:
        del message, args


class _HealthInner:
    def __init__(self) -> None:
        self.enabled = True
        self.calls = 0

    def connected(self) -> bool:
        self.calls += 1
        return True


@pytest.fixture()
def graphiti_async(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FastGraphitiQueue:
    active = _FastGraphitiQueue(64)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", active)
    monkeypatch.setattr(
        ai_memory_runtime,
        "_GRAPHITI_STATS",
        {"submitted": 0, "added": 0, "exists": 0, "failed": 0, "dropped": 0},
    )
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_STOP", threading.Event())
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_ASYNC", True)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_OWNER", True)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_STATE_PATH", tmp_path / "graphiti_queue.json")
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_RETRY_BASE_S", 0.01)
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_RETRY_FACTOR", 2.0)
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_RETRY_CAP_S", 0.05)
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_RETRY_POLL_S", 0.01)
    return active


def _select_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")


def _install_health_gate(monkeypatch: pytest.MonkeyPatch, inner: _HealthInner) -> None:
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)
    monkeypatch.setattr(ai_memory_runtime, "GRAPH", graph_store.ProjectionGate(inner))
    monkeypatch.setattr(ai_memory_background, "_read_graphiti_state", lambda: None)
    monkeypatch.setattr(ai_memory_runtime, "_last_backup_at", lambda: None)


def _drain_until(predicate: Any) -> None:
    thread = threading.Thread(target=ai_memory_background._graphiti_loop, daemon=True)
    thread.start()
    for _ in range(500):
        if predicate():
            break
        threading.Event().wait(0.01)
    ai_memory_runtime._GRAPHITI_STOP.set()
    thread.join(2.0)
    assert not thread.is_alive(), "消费线程没有响应停止信号"


def _backfill_points(failed: int) -> list[Any]:
    points = []
    for index in range(10):
        payload = {
            "data": f"第 {index} 条原文",
            "distilled_on": "2026-12-08T12:00:00Z",
            "created_at": "2026-12-08T12:00:00Z",
        }
        points.append(SimpleNamespace(id=f"ep{index}", payload=payload))
    if failed:
        points[0].payload["status"] = "failed"
    return points


# --- 投递 ------------------------------------------------------------------


def test_enqueue_falls_back_to_a_synchronous_ingest_without_a_consumer(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_ASYNC", False)
    monkeypatch.setattr(
        graphiti_memory, "ingest_status", lambda *args: calls.append(args) or "added"
    )

    def fail(*args: Any) -> bool:
        del args
        raise AssertionError("同步路径调用 ingest_status，不再调用 ingest")

    monkeypatch.setattr(graphiti_memory, "ingest", fail)

    result = ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    assert result is True
    assert calls == [("u1", "anchor1", "原文", _WHEN)]
    assert graphiti_async.depth() == 0
    assert ai_memory_runtime._GRAPHITI_STATS["submitted"] == 0


def test_enqueue_queues_every_field_of_one_task(graphiti_async: _FastGraphitiQueue) -> None:
    result = ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    assert result is True
    assert graphiti_async.depth() == 1
    assert ai_memory_runtime._GRAPHITI_STATS["submitted"] == 1
    user_id, payload = graphiti_async.get(0.01)
    assert user_id == "u1"
    assert ai_memory_background._unpack_graphiti(payload) == ("ep1", "anchor1", "原文", _WHEN, 0.0)


def test_enqueue_counts_a_refused_queue_without_raising(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", _RefusingQueue(64))

    result = ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    assert result is False
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 1
    assert ai_memory_runtime._GRAPHITI_STATS["submitted"] == 0
    dead = ai_memory_runtime._GRAPHITI_STATE_PATH.parent / "graphiti-dead-letter.jsonl"
    assert dead.is_file(), "队列拒收也要留底，否则正文就永久丢了"
    entries = [json.loads(line) for line in dead.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1
    assert entries[0]["text"] == "原文"
    assert entries[0]["reason"] == "queue refused the task"


def test_a_failed_sync_ingest_keeps_the_body_in_the_dead_letter(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_ASYNC", False)
    statuses = ["failed", "exists"]
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *args: statuses.pop(0))
    dead = ai_memory_runtime._GRAPHITI_STATE_PATH.parent / "graphiti-dead-letter.jsonl"

    assert ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN) is False
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 1
    assert ai_memory_runtime._GRAPHITI_STATS["submitted"] == 0
    assert dead.is_file(), "同步调用失败时正文要落到死信"
    entries = [json.loads(line) for line in dead.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 1
    assert entries[0]["anchor_id"] == "anchor1"
    assert entries[0]["text"] == "原文"
    assert entries[0]["reason"] == "sync ingest failed"

    assert ai_memory_background._enqueue_graphiti("u1", "ep2", "anchor2", "另一段", _WHEN) is False
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 1, "exists 不是失败，不能计丢弃"
    kept = dead.read_text(encoding="utf-8").splitlines()
    assert len(kept) == 1, "exists 不写死信"


def test_absorb_queues_the_fact_it_stored_directly(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    written = {"added": [{"id": "srv1", "memory": "Qdrant 走局域网"}]}

    ai_memory_background._enqueue_absorbed_graphiti(None, "Qdrant 走局域网", written)

    assert graphiti_async.depth() == 1
    user_id, payload = graphiti_async.get(0.01)
    assert user_id == "global"
    episode_id, anchor_id, text, _when, _due_at = ai_memory_background._unpack_graphiti(payload)
    assert (episode_id, anchor_id, text) == ("srv1", "srv1", "Qdrant 走局域网")


def test_absorb_queues_nothing_without_an_added_fact(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    ai_memory_background._enqueue_absorbed_graphiti(None, "Qdrant 走局域网", {"added": []})

    assert graphiti_async.depth() == 0


def test_absorb_queues_nothing_without_a_graphiti_uri(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    written = {"added": [{"id": "srv1", "memory": "Qdrant 走局域网"}]}

    ai_memory_background._enqueue_absorbed_graphiti(None, "Qdrant 走局域网", written)

    assert graphiti_async.depth() == 0


# --- 消费 ------------------------------------------------------------------


def test_consumer_counts_an_added_episode_and_empties_the_queue(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a: "added")
    ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["added"] >= 1)

    assert graphiti_async.depth() == 0
    assert ai_memory_runtime._GRAPHITI_STATS == {
        "submitted": 1,
        "added": 1,
        "exists": 0,
        "failed": 0,
        "dropped": 0,
    }


def test_consumer_counts_an_existing_episode_once(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        del user_id, text, when
        calls.append(memory_id)
        return "exists"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["exists"] >= 1)

    assert calls == ["anchor1"]
    assert ai_memory_runtime._GRAPHITI_STATS["exists"] == 1
    assert ai_memory_runtime._GRAPHITI_STATS["failed"] == 0
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 0


def test_consumer_drops_an_episode_after_three_failed_tries(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    log = _LogCapture()
    monkeypatch.setattr(ai_memory_runtime, "logger", log)

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        del user_id, text, when
        calls.append(memory_id)
        return "failed"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["dropped"] >= 1)

    assert calls == ["anchor1"] * 3
    assert ai_memory_runtime._GRAPHITI_STATS["failed"] == 3
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 1
    assert graphiti_async.depth() == 0
    dead = ai_memory_runtime._GRAPHITI_STATE_PATH.parent / "graphiti-dead-letter.jsonl"
    assert dead.is_file(), "重试耗尽后落死信，不能只丢"
    assert any("replay python -m app.relink --dead-letter" in line for line in log.lines), (
        "死信已落盘，首次丢弃要指向可以重放它的命令"
    )


def test_consumer_clears_the_attempt_count_after_a_late_success(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        del user_id, text, when
        calls.append(memory_id)
        return "added" if len(calls) >= 3 else "failed"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["added"] >= 1)

    assert len(calls) == 3
    assert ai_memory_runtime._GRAPHITI_STATS["added"] == 1
    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 0


def test_an_unreadable_task_is_counted_and_the_next_one_still_runs(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a: "added")
    graphiti_async.put("u1", "{not json")
    ai_memory_background._enqueue_graphiti("u1", "ep1", "anchor1", "原文", _WHEN)

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["added"] >= 1)

    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 1
    assert ai_memory_runtime._GRAPHITI_STATS["added"] == 1
    assert graphiti_async.depth() == 0


def test_a_missing_field_in_the_task_payload_is_dropped(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a: "added")
    graphiti_async.put("u1", json.dumps({"e": "ep1", "a": "anchor1", "w": "bad"}))

    _drain_until(lambda: ai_memory_runtime._GRAPHITI_STATS["dropped"] >= 1)

    assert ai_memory_background._unpack_graphiti('{"e": "ep1", "a": "a", "w": "bad"}') is None
    assert graphiti_async.depth() == 0


# --- distill 收尾 -----------------------------------------------------------


def test_distill_enqueues_once_with_the_extracted_fact_as_anchor(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    world.add(
        "ep1",
        "Qdrant 现在走局域网，不再走 外部代理，因为 外部代理 的隧道在高峰期经常断开，"
        "团队决定生产环境的检索服务以后都直接连接局域网。",
        kind="episode",
    )
    world.memory.llm.responses = ["FACT decision Qdrant 现在走局域网", _LINK_REPLY]
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: calls.append(args) or True
    )

    def fail(*args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        raise AssertionError("异步模式不能同步调 ingest")

    monkeypatch.setattr(graphiti_memory, "ingest", fail)

    ai_memory_mcp._distill_group("global", ["ep1"])

    assert len(calls) == 1
    assert calls[0][:3] == ("global", "ep1", "srv1")
    assert calls[0][3].startswith("Qdrant 现在走局域网，不再走 外部代理")


def test_distill_does_not_lend_one_episodes_fact_to_another(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    world.add(
        "ep1",
        "Qdrant 现在走局域网，不再走 外部代理，因为 外部代理 的隧道在高峰期经常断开，"
        "团队决定生产环境的检索服务以后都直接连接局域网。",
        kind="episode",
    )
    world.add(
        "ep2",
        "周报模板改成三段：先写这周的进展，再写风险和阻塞，最后写下一步的安排。",
        kind="episode",
    )
    world.memory.llm.responses = ["FACT decision Qdrant 现在走局域网", _LINK_REPLY]
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: calls.append(args) or True
    )

    ai_memory_mcp._distill_group("global", ["ep1", "ep2"])

    assert [call[:3] for call in calls] == [("global", "ep1", "srv1"), ("global", "ep2", "ep2")], (
        "批次里只有第一条产出了事实，第二条要用自己的 id 做锚点"
    )


def test_distill_enqueues_each_fact_of_one_episode(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    first = (
        "Qdrant 现在走局域网，不再走 外部代理，因为 外部代理 的隧道在高峰期经常断开，"
        "团队决定生产环境的检索服务以后都直接连接局域网。运维同事上周把 DNS 也一起迁到了内网。"
    )
    world.add("ep1", first, kind="episode")
    world.add(
        "ep2",
        "周报模板改成三段：先写这周的进展，再写风险和阻塞，最后写下一步的安排。",
        kind="episode",
    )
    world.memory.llm.responses = [
        "FACT decision Qdrant 现在走局域网\n"
        "FACT decision 团队决定生产环境的检索服务以后都直接连接局域网",
        _LINK_REPLY,
    ]
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: calls.append(args) or True
    )

    counts = ai_memory_mcp._distill_group("global", ["ep1", "ep2"])

    assert counts["facts"] == 2
    assert len(calls) == 3, "两条事实各投递一次，第二篇原文用自己的一条"
    assert {call[2] for call in calls if call[1] == "ep1"} == {"srv1", "srv2"}, (
        "一篇原文里的每条事实各有一个锚点"
    )
    assert all(call[3] == first for call in calls if call[1] == "ep1"), "正文都是第一篇原文"
    assert [call[2] for call in calls if call[1] == "ep2"] == ["ep2"]
    assert {call[1] for call in calls} == {"ep1", "ep2"}, "episode id 不串台"


def test_distill_falls_back_to_the_episode_id_without_a_fact(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    world.add("ep1", "Qdrant 走局域网，不再走 外部代理", kind="episode")
    world.memory.llm.responses = [_LINK_REPLY]
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        ai_memory_background, "_enqueue_graphiti", lambda *args: calls.append(args) or True
    )

    ai_memory_mcp._distill_group("global", ["ep1"])

    assert calls[0][:3] == ("global", "ep1", "ep1")


def test_distill_without_a_consumer_still_ingests_synchronously(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _select_graphiti(monkeypatch)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_ASYNC", False)
    world.add(
        "ep1",
        "Qdrant 现在走局域网，不再走 外部代理，因为 外部代理 的隧道在高峰期经常断开，"
        "团队决定生产环境的检索服务以后都直接连接局域网。",
        kind="episode",
    )
    world.memory.llm.responses = ["FACT decision Qdrant 现在走局域网"]
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        graphiti_memory, "ingest_status", lambda *args: calls.append(args) or "added"
    )

    def fail(*args: Any) -> bool:
        del args
        raise AssertionError("同步路径调用 ingest_status，不再调用 ingest")

    monkeypatch.setattr(graphiti_memory, "ingest", fail)
    before = graphiti_async.depth()

    counts = ai_memory_mcp._distill_group("global", ["ep1"])

    assert len(calls) == 1
    assert calls[0][:2] == ("global", "srv1")
    assert calls[0][2].startswith("Qdrant 现在走局域网，不再走 外部代理")
    assert counts == {"facts": 1, "links": 0, "promoted": 0}
    assert graphiti_async.depth() == before
    assert ai_memory_runtime._GRAPHITI_STATS["submitted"] == 0


def test_distill_graphiti_mode_keeps_the_counts_to_three_keys(
    world: World, graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    world.add("ep1", "Qdrant 走局域网，不再走 外部代理", kind="episode")
    world.memory.llm.responses = [_LINK_REPLY]
    monkeypatch.setattr(ai_memory_background, "_enqueue_graphiti", lambda *a: True)

    counts = ai_memory_mcp._distill_group("global", ["ep1"])

    assert counts == {"facts": 0, "links": 0, "promoted": 0}


# --- 护栏 ------------------------------------------------------------------


def _backfill_io(monkeypatch: pytest.MonkeyPatch, statuses: list[str]) -> None:
    monkeypatch.setattr(ai_memory_background, "GRAPHITI_MAX_ATTEMPTS", 1)
    _patch_hub(monkeypatch, "QDRANT_CLIENT", object())
    monkeypatch.setattr(
        ai_memory_background,
        "_iter_collection_points",
        lambda: iter(_backfill_points(len(statuses))),
    )
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a: statuses.pop(0))


def test_backfill_fails_the_run_when_too_many_episodes_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses = ["failed"] * 3 + ["added"] * 7
    _backfill_io(monkeypatch, statuses)

    result = ai_memory_background._replay_graphiti()

    assert result["ok"] is False
    assert (result["failed"], result["links"]) == (3, 7)
    assert "3/10" in result["error"]


def test_backfill_one_failure_still_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses = ["failed"] + ["added"] * 9
    _backfill_io(monkeypatch, statuses)

    result = ai_memory_background._replay_graphiti()

    assert result["ok"] is True
    assert result["failed"] == 1


def test_backfill_all_existing_episodes_are_skipped_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _backfill_io(monkeypatch, ["exists"] * 10)

    result = ai_memory_background._replay_graphiti()

    assert result["ok"] is True
    assert (result["skipped"], result["failed"]) == (10, 0)


def test_the_first_drop_shouts_and_later_ones_only_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _LogCapture()
    monkeypatch.setattr(ai_memory_runtime, "logger", log)
    monkeypatch.setattr(
        ai_memory_runtime,
        "_GRAPHITI_STATS",
        {"submitted": 0, "added": 0, "exists": 0, "failed": 0, "dropped": 0},
    )

    ai_memory_background._graphiti_drop("ep1", "queue refused the task")
    ai_memory_background._graphiti_drop("ep2", "queue refused the task")

    assert ai_memory_runtime._GRAPHITI_STATS["dropped"] == 2
    assert "body was not saved; memory_relink only rebuilds original episodes" in log.lines[0]
    assert "memory_relink" not in log.lines[1]
    assert "dead-letter" not in log.lines[1]


# --- health ----------------------------------------------------------------


def test_health_reports_the_graphiti_queue_counters(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    _select_graphiti(monkeypatch)
    _install_health_gate(monkeypatch, _HealthInner())

    result = ai_memory_mcp.memory_health()

    assert result["ok"] is True
    queue = result["graphiti_queue"]
    assert {
        "enabled",
        "async",
        "depth",
        "submitted",
        "added",
        "exists",
        "failed",
        "dropped",
    } <= set(queue)


def test_health_without_a_graphiti_uri_reports_a_disabled_queue(
    graphiti_async: _FastGraphitiQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    del graphiti_async
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    _install_health_gate(monkeypatch, _HealthInner())

    result = ai_memory_mcp.memory_health()

    assert result["ok"] is True
    assert result["graphiti_queue"]["enabled"] is False


# --- 队列后端与热切换 ------------------------------------------------------


def test_memory_backend_keeps_extraction_on_the_distill_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AI_MEMORY_DISTILL_BACKEND", raising=False)
    opened = MemoryDistillQueue(8)
    monkeypatch.setattr(
        ai_memory_background.distill_queue_lib, "open_distill_queue", lambda *a, **k: opened
    )
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", MemoryDistillQueue(8))
    log = _LogCapture()
    monkeypatch.setattr(ai_memory_runtime, "logger", log)

    ai_memory_background._configure_graphiti_queue()

    assert ai_memory_runtime._GRAPHITI_ASYNC is False
    assert ai_memory_runtime._GRAPHITI_QUEUE.name == "memory"
    assert any("extraction stays on the distill path" in line for line in log.lines)


def test_nats_backend_gets_its_own_stream_subject_and_durable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "nats")
    monkeypatch.setenv("AI_MEMORY_NATS_STREAM", "s1")
    monkeypatch.setenv("AI_MEMORY_NATS_SUBJECT", "ai-memory.a")
    monkeypatch.setenv("AI_MEMORY_NATS_DURABLE", "d1")
    captured: dict[str, Any] = {}

    def fake_open(*args: Any, **kwargs: Any) -> _OpenedQueue:
        captured.update(kwargs)
        captured["backend"] = args[0]
        return _OpenedQueue("nats")

    monkeypatch.setattr(ai_memory_background.distill_queue_lib, "open_distill_queue", fake_open)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", MemoryDistillQueue(8))

    ai_memory_background._configure_graphiti_queue()

    assert captured["backend"] == "nats"
    assert captured["nats_stream"] == "s1-graphiti"
    assert captured["nats_subject"] == "ai-memory.a.graphiti"
    assert captured["nats_durable"] == "d1-graphiti"
    assert captured["key"] == "ai-memory:distill:graphiti"
    assert ai_memory_runtime._GRAPHITI_ASYNC is True


def test_configuring_without_graphiti_settings_still_opens_a_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in list(os.environ):
        if name.startswith("AI_MEMORY_GRAPHITI_"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AI_MEMORY_DISTILL_BACKEND", raising=False)
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", MemoryDistillQueue(8))

    ai_memory_background._configure_graphiti_queue()

    assert ai_memory_runtime._GRAPHITI_QUEUE.name == "memory"


def test_a_second_configuration_swaps_the_queue_and_closes_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "nats")
    opened = [_OpenedQueue("nats-1"), _OpenedQueue("nats-2")]
    monkeypatch.setattr(
        ai_memory_background.distill_queue_lib,
        "open_distill_queue",
        lambda *a, **k: opened.pop(0),
    )
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", MemoryDistillQueue(8))
    monkeypatch.setattr(ai_memory_runtime, "logger", _LogCapture())

    ai_memory_background._configure_graphiti_queue()
    switchable = ai_memory_runtime._GRAPHITI_QUEUE
    first = switchable._active
    ai_memory_background._configure_graphiti_queue()

    assert ai_memory_runtime._GRAPHITI_QUEUE is switchable
    assert first.closed >= 1
    assert switchable.name == "nats-2"


def test_the_switch_logs_under_the_graphiti_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "nats")
    opened = [_OpenedQueue("nats-1"), _OpenedQueue("nats-2")]
    monkeypatch.setattr(
        ai_memory_background.distill_queue_lib,
        "open_distill_queue",
        lambda *a, **k: opened.pop(0),
    )
    monkeypatch.setattr(ai_memory_runtime, "_GRAPHITI_QUEUE", MemoryDistillQueue(8))
    monkeypatch.setattr(ai_memory_runtime, "logger", _LogCapture())
    log = _LogCapture()
    monkeypatch.setattr(ai_memory_background.distill_queue_lib, "logger", log)

    ai_memory_background._configure_graphiti_queue()
    ai_memory_background._configure_graphiti_queue()

    assert ai_memory_runtime._GRAPHITI_QUEUE.name == "nats-2"
    assert any("graphiti queue switched" in line for line in log.lines)


def test_queue_config_changes_reconfigure_every_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    fired: list[str] = []
    monkeypatch.setattr(secret_store, "overlay_disabled", lambda: False)

    def apply_environ() -> bool:
        monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "nats")
        return True

    monkeypatch.setattr(secret_store, "overlay_process_environ", apply_environ)
    for name in ("_configure_distill_queue", "_configure_doc_ingest_queue"):
        monkeypatch.setattr(
            ai_memory_background, name, lambda *a, _name=name, **k: fired.append(_name)
        )
    monkeypatch.setattr(
        ai_memory_background,
        "_configure_graphiti_queue",
        lambda: fired.append("_configure_graphiti_queue"),
    )

    applied, error = ai_memory_background.apply_live_config("queue")

    assert (applied, error) == (True, None)
    assert fired == [
        "_configure_distill_queue",
        "_configure_doc_ingest_queue",
        "_configure_graphiti_queue",
    ]
