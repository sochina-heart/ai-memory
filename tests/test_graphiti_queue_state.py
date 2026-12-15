"""Graphiti 队列计数跨进程可见性。

Granian 的 HTTP worker 是独立进程，队列和计数在那里永远是空的。
父进程把快照写到 data/，worker 的 memory_health 读这份快照。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt

_EMPTY = {"submitted": 0, "added": 0, "exists": 0, "failed": 0, "dropped": 0}


@pytest.fixture()
def state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "graphiti_queue.json"
    monkeypatch.setattr(rt, "_GRAPHITI_STATE_PATH", path)
    monkeypatch.setattr(rt, "_GRAPHITI_STATS", dict(_EMPTY))
    monkeypatch.setattr(rt, "_GRAPHITI_ASYNC", True)
    monkeypatch.setattr(rt, "_GRAPHITI_OWNER", True)
    return path


def _become_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mirror a spawned worker: fresh globals, no consumer, no counters."""
    monkeypatch.setattr(rt, "_GRAPHITI_OWNER", False)
    monkeypatch.setattr(rt, "_GRAPHITI_ASYNC", False)
    monkeypatch.setattr(rt, "_GRAPHITI_STATS", dict(_EMPTY))


def _age(path: Path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_health_reports_local_counters_in_the_consumer_process(state_path: Path) -> None:
    rt._GRAPHITI_STATS.update({"submitted": 3, "added": 2})

    health = bg.graphiti_queue_health()

    assert health["source"] == "self"
    assert health["async"] is True
    assert health["submitted"] == 3
    assert health["added"] == 2


def test_health_reads_the_parent_snapshot_in_the_worker_process(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt._GRAPHITI_STATS.update({"submitted": 7, "added": 6, "dropped": 1})
    bg._graphiti_publish_state()
    _become_worker(monkeypatch)

    health = bg.graphiti_queue_health()

    assert health["source"] == "parent"
    assert health["async"] is True, "worker 里 async 恒为 False，只能来自父进程"
    assert health["submitted"] == 7
    assert health["added"] == 6
    assert health["dropped"] == 1
    assert health["owner_pid"] == os.getpid()


def test_stale_snapshot_falls_back_to_local_zeros(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bg._graphiti_publish_state()
    _age(state_path, bg._GRAPHITI_STATE_MAX_AGE_S + 5)
    _become_worker(monkeypatch)

    health = bg.graphiti_queue_health()

    assert health["source"] == "self"
    assert health["async"] is False
    assert health["submitted"] == 0


def test_missing_snapshot_falls_back_to_local(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _become_worker(monkeypatch)

    health = bg.graphiti_queue_health()

    assert health["source"] == "self"
    assert health["depth"] == 0


def test_publish_writes_one_file_and_leaves_no_temp(state_path: Path) -> None:
    bg._graphiti_publish_state()

    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert data["owner_pid"] == os.getpid()
    assert data["async"] is True
    assert set(_EMPTY).issubset(data)
    assert not list(state_path.parent.glob("*.tmp"))


def test_broken_snapshot_is_ignored(state_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path.write_text("{not json", encoding="utf-8")
    _become_worker(monkeypatch)

    health = bg.graphiti_queue_health()

    assert health["source"] == "self"


def test_health_names_the_active_queue(state_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "_GRAPHITI_QUEUE", SimpleNamespace(name="nats-shared", depth=lambda: 0))

    assert bg.graphiti_queue_health()["queue"] == "nats-shared"


def test_dead_letter_count_comes_from_the_owner_and_its_snapshot(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt._GRAPHITI_STATS["dead_letter"] = 2
    assert bg.graphiti_queue_health()["dead_letter"] == 2

    bg._graphiti_publish_state()
    _become_worker(monkeypatch)
    assert bg.graphiti_queue_health()["dead_letter"] == 2

    state_path.write_text(json.dumps({"async": True}), encoding="utf-8")
    assert bg.graphiti_queue_health()["dead_letter"] == 0


def test_unpersisted_count_comes_from_the_owner_and_its_snapshot(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt._GRAPHITI_STATS["unpersisted"] = 3
    assert bg.graphiti_queue_health()["unpersisted"] == 3

    bg._graphiti_publish_state()
    _become_worker(monkeypatch)
    assert bg.graphiti_queue_health()["unpersisted"] == 3

    state_path.write_text(json.dumps({"async": True}), encoding="utf-8")
    assert bg.graphiti_queue_health()["unpersisted"] == 0


def test_worker_with_a_shared_backend_reads_the_real_depth(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt._GRAPHITI_STATS.update({"submitted": 4, "added": 3})
    bg._graphiti_publish_state()
    _become_worker(monkeypatch)
    monkeypatch.setattr(rt, "_GRAPHITI_ASYNC", True)
    monkeypatch.setattr(rt, "_GRAPHITI_QUEUE", SimpleNamespace(name="shared", depth=lambda: 5))

    health = bg.graphiti_queue_health()

    assert health["source"] == "parent"
    assert health["depth"] == 5, "worker 能读共享流的真实深度"
    assert (health["submitted"], health["added"]) == (4, 3)


def test_worker_with_a_memory_backend_uses_the_published_depth(
    state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bg._graphiti_publish_state()
    _become_worker(monkeypatch)
    monkeypatch.setattr(rt, "_GRAPHITI_QUEUE", SimpleNamespace(name="memory", depth=lambda: 9))

    health = bg.graphiti_queue_health()

    assert health["source"] == "parent"
    assert health["depth"] == 0, "私有内存队列在 worker 里是空的，不能报 9"
