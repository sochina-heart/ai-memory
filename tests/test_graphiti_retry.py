"""抽取失败的重试：退避、延迟投递、死信落盘与重放。

网关断连和模型返回不可解析的响应是常态。固定 5 秒间隔的三次重试会在一次抖动
里全部烧完，episode 只能靠全量回填找回。这里的用例锁住新的行为：退避间隔递增、
未到期的重试不占住消费线程、重试用尽的任务落到死信文件、死信可以只重放失败的。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import distill_queue as dq
from app import graphiti_memory

_WHEN = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


class _FastQueue(dq.MemoryDistillQueue):
    """消费线程正常会在空队列上阻塞 20 秒，用例收尾会被拖住。"""

    def get(self, timeout: float) -> tuple[str, str] | None:
        return super().get(0.02)


def _empty_stats() -> dict[str, int]:
    return {"submitted": 0, "added": 0, "exists": 0, "failed": 0, "dropped": 0, "dead_letter": 0}


@pytest.fixture()
def state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "graphiti_queue.json"
    monkeypatch.setattr(rt, "_GRAPHITI_STATE_PATH", path)
    monkeypatch.setattr(rt, "_GRAPHITI_STATS", _empty_stats())
    return path


@pytest.fixture()
def queue(state_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FastQueue:
    active = _FastQueue(64)
    monkeypatch.setattr(rt, "_GRAPHITI_QUEUE", active)
    monkeypatch.setattr(rt, "_GRAPHITI_STOP", threading.Event())
    monkeypatch.setattr(rt, "_GRAPHITI_ASYNC", True)
    monkeypatch.setattr(rt, "_GRAPHITI_OWNER", True)
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_BASE_S", 0.01)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_FACTOR", 2.0)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_CAP_S", 0.08)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_POLL_S", 0.01)
    return active


def _run_loop_until(predicate, deadline: float = 5.0) -> None:
    thread = threading.Thread(target=bg._graphiti_loop, daemon=True)
    thread.start()
    end = time.time() + deadline
    while time.time() < end:
        if predicate():
            break
        time.sleep(0.01)
    rt._GRAPHITI_STOP.set()
    thread.join(2.0)
    assert not thread.is_alive(), "消费线程没有响应停止信号"


def _enqueue(queue: _FastQueue, episode_id: str, due_at: float | None = None) -> None:
    body = "正文 " + episode_id
    queue.put(
        "u1",
        bg._pack_graphiti("u1", episode_id, "anchor-" + episode_id, body, _WHEN, due_at),
    )


def test_retry_delay_grows_and_stops_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_BASE_S", 5.0)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_FACTOR", 4.0)
    monkeypatch.setattr(bg, "GRAPHITI_RETRY_CAP_S", 300.0)

    assert bg.graphiti_retry_delay(0) == 0.0
    assert [bg.graphiti_retry_delay(n) for n in (1, 2, 3, 4, 9)] == [5.0, 20.0, 80.0, 300.0, 300.0]


def test_transient_failure_is_retried_then_counted_as_added(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        calls.append(memory_id)
        return "failed" if len(calls) < 3 else "added"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    _enqueue(queue, "ep1")

    _run_loop_until(lambda: rt._GRAPHITI_STATS["added"] >= 1)

    assert calls == ["anchor-ep1"] * 3, "同一条 episode 连续失败两次后第三次成功"
    assert rt._GRAPHITI_STATS["failed"] == 2
    assert rt._GRAPHITI_STATS["dropped"] == 0
    assert not bg._graphiti_dead_letter_path().exists()


def test_exhausted_retries_keep_the_body_in_the_dead_letter_file(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a, **k: "failed")
    _enqueue(queue, "ep1")

    _run_loop_until(lambda: rt._GRAPHITI_STATS["dead_letter"] >= 1)

    lines = bg._graphiti_dead_letter_path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["episode_id"] == "ep1"
    assert entry["anchor_id"] == "anchor-ep1"
    assert entry["text"] == "正文 ep1", "正文必须随死信留下，重放时不回查 Qdrant"
    assert entry["tries"] == 2
    assert rt._GRAPHITI_STATS["dropped"] == 1


def test_a_task_that_is_not_due_yet_does_not_block_the_queue(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        seen.append(memory_id)
        return "added"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    _enqueue(queue, "later", due_at=time.time() + 3600)
    _enqueue(queue, "now")

    _run_loop_until(lambda: rt._GRAPHITI_STATS["added"] >= 1)

    assert seen == ["anchor-now"], "未到期的重试应该让位，不能占住消费线程"
    assert queue.depth() == 0, "未到期的重试留在 inflight 里，不再塞回队列"
    journal = json.loads(bg._graphiti_inflight_path().read_text(encoding="utf-8"))
    assert len(journal["items"]) == 1
    assert set(journal["items"][0]) == {"scope_id", "payload"}
    assert journal["items"][0]["scope_id"] == "u1"
    assert bg._unpack_graphiti(journal["items"][0]["payload"])[0] == "later"


def test_a_journaled_task_is_put_back_on_the_queue_by_recover(
    queue: _FastQueue, state_path: Path
) -> None:
    payload = bg._pack_graphiti("u1", "ep1", "anchor-ep1", "正文 ep1", _WHEN)
    journal = state_path.parent / "graphiti-inflight.json"
    journal.write_text(
        json.dumps({"items": [{"user_id": "u1", "payload": payload}]}, ensure_ascii=False),
        encoding="utf-8",
    )

    bg._recover_graphiti_inflight()

    assert queue.depth() == 1
    user_id, replayed = queue.get(0.01)
    assert (user_id, replayed) == ("u1", payload)
    assert bg._unpack_graphiti(replayed)[:3] == ("ep1", "anchor-ep1", "正文 ep1")
    assert not journal.exists(), "重放后要删掉 journal，否则重启会再放一次"


def test_dead_letter_replay_keeps_only_the_ones_that_fail_again(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 1)
    path = bg._graphiti_dead_letter_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ok_entry = {
        "at": _WHEN.isoformat(),
        "user_id": "u1",
        "episode_id": "ep1",
        "anchor_id": "anchor-ep1",
        "text": "会成功的",
        "when": _WHEN.isoformat(),
        "tries": 5,
        "reason": "5 failed tries",
    }
    bad_entry = {**ok_entry, "episode_id": "ep2", "anchor_id": "anchor-ep2", "text": "还会失败"}
    path.write_text(
        "\n".join([json.dumps(ok_entry), json.dumps(bad_entry), "{not json"]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        graphiti_memory,
        "ingest_status",
        lambda user_id, memory_id, text, when: "added" if memory_id == "anchor-ep1" else "failed",
    )

    result = bg.replay_dead_letter()

    assert result["entries"] == 2, "损坏的行跳过，不占计数"
    assert result["added"] == 1
    assert result["failed"] == 1
    assert result["ok"] is False
    kept_text = path.read_text(encoding="utf-8")
    kept = [json.loads(line)["episode_id"] for line in kept_text.splitlines()]
    assert kept == ["ep2"], "成功的移出死信，失败的留下"

    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a, **k: "exists")
    assert bg.replay_dead_letter()["ok"] is True
    assert not path.exists(), "全部成功后删掉文件"


def test_pack_round_trip_carries_the_due_stamp() -> None:
    payload = bg._pack_graphiti("u1", "ep1", "anchor-ep1", "正文", _WHEN, due_at=1234.5)
    assert bg._unpack_graphiti(payload) == ("ep1", "anchor-ep1", "正文", _WHEN, 1234.5)
    no_due = bg._pack_graphiti("u1", "ep1", "anchor-ep1", "正文", _WHEN)
    assert bg._unpack_graphiti(no_due)[4] == 0.0


def test_backfill_failure_keeps_the_body_in_a_shard_file(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    stamp = "2026-12-08T12:00:00Z"
    points = [
        SimpleNamespace(
            id="ep1",
            payload={"data": "回填失败的正文", "distilled_on": stamp, "created_at": stamp},
        )
    ]
    monkeypatch.setattr(bg, "_iter_collection_points", lambda: iter(points))
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a, **k: "failed")

    result = bg._replay_graphiti((0, 2))

    assert result["failed"] == 1
    path = state_path.parent / "graphiti-dead-letter-backfill-0of2.jsonl"
    entry = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert entry["text"] == "回填失败的正文"
    assert entry["episode_id"] == "ep1"
    assert entry["reason"] == "backfill retries exhausted"


def test_a_full_dead_letter_file_stops_growing(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_DEAD_LETTER_MAX_BYTES", 10)

    bg._graphiti_dead_letter("u1", "ep1", "anchor-ep1", "正文" * 20, _WHEN, 5, "test")

    assert not bg._graphiti_dead_letter_path().exists(), "超上限不写文件，不能无限长"
    assert rt._GRAPHITI_STATS["unpersisted"] == 1, "没落盘的正文单独计数，不算可重放的死信"
    assert rt._GRAPHITI_STATS["dead_letter"] == 0, "没写进文件就不是死信"
    assert rt._GRAPHITI_STATS["dropped"] == 1


def test_recover_keeps_the_journal_entry_when_the_queue_refuses_it(
    queue: _FastQueue, state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = bg._pack_graphiti("u1", "ep1", "anchor-ep1", "正文 ep1", _WHEN)
    journal = bg._graphiti_inflight_path()
    journal.write_text(
        json.dumps({"items": [{"user_id": "u1", "payload": payload}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(queue, "put", lambda *a: False)

    bg._recover_graphiti_inflight()

    items = json.loads(journal.read_text(encoding="utf-8"))["items"]
    assert items == [{"scope_id": "u1", "payload": payload}], "队列拒收时载荷留在文件里"
    del state_path


def test_finished_and_dead_lettered_tasks_leave_no_inflight_record(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 1)

    def fake(user_id: str, memory_id: str, text: str, when: datetime) -> str:
        return "added" if memory_id == "anchor-ep1" else "failed"

    monkeypatch.setattr(graphiti_memory, "ingest_status", fake)
    _enqueue(queue, "ep1")
    _enqueue(queue, "ep2")

    _run_loop_until(
        lambda: rt._GRAPHITI_STATS["added"] >= 1 and rt._GRAPHITI_STATS["dead_letter"] >= 1
    )

    assert not bg._graphiti_inflight_path().exists(), "成功和死信都要把 journal 里的载荷删掉"
    entry = json.loads(bg._graphiti_dead_letter_path().read_text(encoding="utf-8").splitlines()[0])
    assert entry["episode_id"] == "ep2"
    assert entry["text"] == "正文 ep2", "死信文件仍留着正文"


def test_retries_keep_the_attempt_count_and_stay_out_of_the_queue(
    queue: _FastQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a, **k: "failed")
    first = bg._pack_graphiti("u1", "ep1", "anchor-ep1", "正文 ep1", _WHEN)
    bg._remember_graphiti_inflight("u1", first)
    pending: list[tuple[float, str, str]] = []

    bg._consume_graphiti_task("u1", first, pending)

    assert len(pending) == 1
    due_at, user_id, retry = pending[0]
    assert user_id == "u1"
    assert due_at > time.time(), "重试带 not-before，不能立刻又跑"
    retry_body = json.loads(retry)
    assert retry_body["k"] == 1, "第一次失败后 k 从 1 起"
    assert abs(retry_body["n"] - due_at) < 0.01, "n 就是 pending 的 not-before"
    assert queue.depth() == 0, "等待中的重试不塞回队列"
    items = json.loads(bg._graphiti_inflight_path().read_text(encoding="utf-8"))["items"]
    assert [item["payload"] for item in items] == [retry], "journal 换成带次数的重试载荷"

    again: list[tuple[float, str, str]] = []
    bg._consume_graphiti_task("u1", retry, again)
    assert json.loads(again[0][2])["k"] == 2, "用恢复后的载荷再失败，次数接着涨"
    assert bg._graphiti_attempt(retry) == 1
    assert bg._graphiti_attempt(json.dumps({"e": "ep1"})) == 0
    assert bg._graphiti_attempt("{not json") == 0


def test_dead_letter_replay_reads_every_writer(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "GRAPHITI_MAX_ATTEMPTS", 1)
    consumer = bg._graphiti_dead_letter_path()
    shard = bg._graphiti_dead_letter_path("backfill-0of2")
    consumer.parent.mkdir(parents=True, exist_ok=True)
    for path, episode_id in ((consumer, "ep1"), (shard, "ep2")):
        entry = {
            "at": _WHEN.isoformat(),
            "user_id": "u1",
            "episode_id": episode_id,
            "anchor_id": "anchor-" + episode_id,
            "text": "正文 " + episode_id,
            "when": _WHEN.isoformat(),
            "tries": 5,
            "reason": "5 failed tries",
        }
        path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(graphiti_memory, "ingest_status", lambda *a, **k: "added")

    result = bg.replay_dead_letter()

    assert (result["files"], result["entries"], result["added"]) == (2, 2, 2)
    assert result["ok"] is True
    assert not consumer.exists() and not shard.exists(), "两个写入者的文件都要清掉"
