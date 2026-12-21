import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_background, ai_memory_runtime, sqlite_store
from app.distill_queue import (
    MemoryDistillQueue,
    NatsDistillQueue,
    RedisDistillQueue,
    open_distill_queue,
    pack,
    unpack,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.items: list[str] = []

    def llen(self, key: str) -> int:
        return len(self.items)

    def rpush(self, key: str, value: str) -> None:
        self.items.append(value)

    def lpop(self, key: str) -> str | None:
        if not self.items:
            return None
        return self.items.pop(0)

    def blpop(self, key: str, timeout: int = 0) -> tuple[str, str] | None:
        item = self.lpop(key)
        if item is None:
            return None
        return key, item


def test_memory_queue_stops_at_the_cap() -> None:
    queued = MemoryDistillQueue(maxsize=1)

    assert queued.depth() == 0
    assert queued.put("global", "mem-1")
    assert queued.depth() == 1
    assert not queued.put("global", "mem-2")
    assert queued.get(timeout=0.01) == ("global", "mem-1")
    assert queued.depth() == 0
    assert queued.get_nowait() is None


def test_redis_queue_round_trip_and_cap() -> None:
    queued = RedisDistillQueue(_FakeRedis(), maxsize=1)

    assert queued.put("project:abc", "mem-1")
    assert not queued.put("project:abc", "mem-2")
    assert queued.get(timeout=1) == ("project:abc", "mem-1")
    assert queued.get_nowait() is None
    assert unpack(pack("global", "mem-9")) == ("global", "mem-9")
    assert unpack("missing") is None


def test_redis_queue_depth_is_llen_and_none_when_llen_fails() -> None:
    client = _FakeRedis()
    queued = RedisDistillQueue(client, maxsize=4)

    assert queued.depth() == 0
    assert queued.put("global", "mem-1")
    assert queued.depth() == 1

    def boom(key: str) -> int:
        del key
        raise RuntimeError("redis down")

    client.llen = boom  # type: ignore[method-assign]
    assert queued.depth() is None
    assert queued.put("global", "mem-2") is False


def test_open_distill_queue_falls_back_to_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    assert open_distill_queue("memory").name == "memory"
    assert open_distill_queue("").name == "memory"
    assert open_distill_queue("disk").name == "memory"
    assert open_distill_queue("redis", redis_url="").name == "memory"

    class Broken:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> "Broken":
            del url, kwargs
            raise RuntimeError("redis down")

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=Broken))
    opened = open_distill_queue("redis", redis_url="redis://127.0.0.1:6379/0")
    assert opened.name == "memory"


def test_open_distill_queue_uses_redis_when_ping_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    class FakeRedis:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> "FakeRedis":
            recorded["url"] = url
            recorded.update(kwargs)
            return FakeRedis()

        def ping(self) -> bool:
            return True

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=FakeRedis))
    opened = open_distill_queue(
        "redis",
        redis_url="redis://127.0.0.1:6379/0",
        key="ai-memory:distill",
        socket_timeout=30,
    )

    assert opened.name == "redis"
    assert isinstance(opened, RedisDistillQueue)
    assert recorded["url"] == "redis://127.0.0.1:6379/0"
    assert recorded["decode_responses"] is True
    assert recorded["socket_connect_timeout"] == 2
    assert recorded["socket_timeout"] == 30


class _Nats:
    def __init__(self) -> None:
        self.payloads: list[bytes] = []
        self.fetches: list[float] = []
        self.full = False
        self.fail_publish = False
        self.fail_depth = False

    def publish(self, payload: bytes) -> bool:
        if self.fail_publish:
            raise RuntimeError("nats down")
        if self.full:
            return False
        self.payloads.append(payload)
        return True

    def fetch(self, timeout: float) -> bytes | None:
        self.fetches.append(timeout)
        if not self.payloads:
            return None
        return self.payloads.pop(0)

    def depth(self) -> int:
        if self.fail_depth:
            raise RuntimeError("nats down")
        return len(self.payloads)


def test_nats_queue_round_trip_acks_by_taking() -> None:
    client = _Nats()
    queued = NatsDistillQueue(client)
    other = NatsDistillQueue(client)

    assert queued.put("global", "mem-1")
    assert other.get(timeout=1) == ("global", "mem-1")
    assert other.get_nowait() is None
    assert client.fetches[-1] == NatsDistillQueue._NOWAIT_S
    assert queued.depth() == 0


def test_nats_queue_full_and_transport_errors_do_not_raise() -> None:
    client = _Nats()
    queued = NatsDistillQueue(client)
    client.full = True
    assert queued.put("global", "mem-1") is False
    client.full = False
    client.fail_publish = True
    assert queued.put("global", "mem-2") is False
    client.fail_depth = True
    assert queued.depth() is None


def test_nats_queue_drops_a_payload_that_is_not_an_episode_id() -> None:
    client = _Nats()
    client.payloads.append(b"not-an-id")
    assert NatsDistillQueue(client).get(timeout=1) is None


def test_open_distill_queue_nats_falls_back_without_a_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert open_distill_queue("nats", nats_url="").name == "memory"

    def boom(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise RuntimeError("nats down")

    monkeypatch.setattr("app.distill_nats.connect", boom)
    opened = open_distill_queue("nats", nats_url="nats://127.0.0.1:4222")
    assert opened.name == "memory"


def test_open_distill_queue_nats_uses_the_given_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    class FakeNats:
        def publish(self, payload: bytes) -> bool:
            del payload
            return True

        def fetch(self, timeout: float) -> bytes | None:
            del timeout
            return None

        def depth(self) -> int:
            return 0

    def fake_connect(url: str, **kwargs: Any) -> FakeNats:
        recorded["url"] = url
        recorded.update(kwargs)
        return FakeNats()

    monkeypatch.setattr("app.distill_nats.connect", fake_connect)
    opened = open_distill_queue(
        "nats",
        nats_url="nats://ai-memory:secret@127.0.0.1:4222",
        nats_stream="s",
        nats_subject="ai-memory.s",
        nats_durable="d",
        maxsize=8,
        socket_timeout=30,
    )

    assert opened.name == "nats"
    assert isinstance(opened, NatsDistillQueue)
    assert recorded["url"] == "nats://ai-memory:secret@127.0.0.1:4222"
    assert recorded["stream"] == "s"
    assert recorded["subject"] == "ai-memory.s"
    assert recorded["durable"] == "d"
    assert recorded["max_msgs"] == 8
    assert recorded["connect_timeout"] == 2
    assert recorded["request_timeout"] == 30


def test_sqlite_queue_survives_a_reopened_file(tmp_path: Path) -> None:
    path = str(tmp_path / "ai-memory.sqlite")
    first = sqlite_store.SqliteDistillQueue(sqlite_store.connect(path))
    assert first.put("global", "mem-1")
    first._conn.close()

    reopened = sqlite_store.SqliteDistillQueue(sqlite_store.connect(path))

    assert reopened.get_nowait() == ("global", "mem-1")
    assert reopened.get_nowait() is None


def test_sqlite_queue_stops_at_the_cap(tmp_path: Path) -> None:
    queued = sqlite_store.SqliteDistillQueue(
        sqlite_store.connect(str(tmp_path / "ai-memory.sqlite")), maxsize=1
    )

    assert queued.put("global", "mem-1")
    assert not queued.put("global", "mem-2")
    assert queued.depth() == 1
    assert queued.get_nowait() == ("global", "mem-1")


def test_sqlite_queue_rejects_an_empty_user_or_memory_id(tmp_path: Path) -> None:
    queued = sqlite_store.SqliteDistillQueue(
        sqlite_store.connect(str(tmp_path / "ai-memory.sqlite"))
    )

    assert not queued.put("", "mem-1")
    assert not queued.put("global", "")
    assert queued.depth() == 0


def test_sqlite_queue_get_waits_for_a_later_put(tmp_path: Path) -> None:
    queued = sqlite_store.SqliteDistillQueue(
        sqlite_store.connect(str(tmp_path / "ai-memory.sqlite"))
    )

    assert queued.get(0.05) is None

    def enqueue_later() -> None:
        time.sleep(0.05)
        queued.put("global", "mem-1")

    worker = threading.Thread(target=enqueue_later)
    worker.start()
    try:
        assert queued.get(0.4) == ("global", "mem-1")
    finally:
        worker.join(timeout=2)


def test_sqlite_queue_reports_none_and_false_after_the_file_closes(tmp_path: Path) -> None:
    connection = sqlite_store.connect(str(tmp_path / "ai-memory.sqlite"))
    queued = sqlite_store.SqliteDistillQueue(connection)
    connection.close()

    assert queued.depth() is None
    assert queued.put("global", "mem-1") is False


def test_open_distill_queue_sqlite_falls_back_without_a_file(tmp_path: Path) -> None:
    opened = open_distill_queue("sqlite", sqlite_path="")

    assert opened.name == "memory"
    assert not (tmp_path / "ai-memory.sqlite").exists()


def test_open_distill_queue_uses_sqlite_when_the_file_opens(tmp_path: Path) -> None:
    opened = open_distill_queue("sqlite", sqlite_path=str(tmp_path / "ai-memory.sqlite"))

    assert opened.name == "sqlite"
    assert isinstance(opened, sqlite_store.SqliteDistillQueue)


def test_configure_distill_queue_installs_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "sqlite")
    monkeypatch.setenv("AI_MEMORY_SQLITE_PATH", str(tmp_path / "ai-memory.sqlite"))
    previous = ai_memory_runtime._DISTILL_QUEUE
    try:
        ai_memory_background._configure_distill_queue()
        assert ai_memory_runtime._DISTILL_QUEUE.name == "sqlite"
    finally:
        ai_memory_runtime._DISTILL_QUEUE = previous


def test_sqlite_cache_and_queue_share_one_file(tmp_path: Path) -> None:
    path = str(tmp_path / "ai-memory.sqlite")
    cache = sqlite_store.SqliteEmbedCache(sqlite_store.connect(path), maxsize=4, ttl=lambda: 60.0)
    queued = sqlite_store.SqliteDistillQueue(sqlite_store.connect(path))

    cache.put("redis port", [0.2, 0.3])
    assert queued.put("global", "mem-1")

    assert cache.get("redis port") == [0.2, 0.3]
    assert queued.get_nowait() == ("global", "mem-1")
    assert cache.get("redis port") == [0.2, 0.3]
    assert queued.depth() == 0
