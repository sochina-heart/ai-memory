import hashlib
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_background, ai_memory_runtime, sqlite_store
from app.embed_cache import (
    GarnetEmbedCache,
    MemoryEmbedCache,
    RedisEmbedCache,
    cache_key,
    open_embed_cache,
)


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}

    def ping(self) -> bool:
        return True

    def close(self) -> None:
        return None

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        del ex
        self.values[key] = value

    def lrem(self, key: str, count: int, value: str) -> None:
        del count
        self.lists[key] = [item for item in self.lists.get(key, []) if item != value]

    def rpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).append(value)

    def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    def lpop(self, key: str) -> str | None:
        items = self.lists.get(key, [])
        if not items:
            return None
        return items.pop(0)

    def lrange(self, key: str, start: int, stop: int) -> list[str]:
        items = self.lists.get(key, [])
        if stop < 0:
            return list(items[start:])
        return list(items[start : stop + 1])

    def delete(self, *keys: str) -> None:
        for key in keys:
            self.values.pop(key, None)
            self.lists.pop(key, None)


def test_cache_key_includes_model_and_width() -> None:
    assert cache_key("a", 4, "redis") != cache_key("b", 4, "redis")
    assert cache_key("a", 4, "redis") != cache_key("a", 8, "redis")


def test_memory_cache_is_a_bounded_lru() -> None:
    cache = MemoryEmbedCache(maxsize=2, ttl=lambda: 60.0)
    cache.put("a", [1.0])
    cache.put("b", [2.0])
    found = cache.get("a")
    assert found == [1.0]
    assert found is not None
    found.append(9.0)
    assert cache.get("a") == [1.0]

    cache.put("c", [3.0])

    assert cache.get("b") is None
    assert cache.get("a") == [1.0]
    assert cache.get("c") == [3.0]


def test_memory_cache_drops_an_expired_vector_and_ignores_a_disabled_put() -> None:
    ttl = {"value": 0.01}
    cache = MemoryEmbedCache(maxsize=2, ttl=lambda: ttl["value"])
    cache.put("a", [1.0])
    time.sleep(0.02)
    assert cache.get("a") is None
    ttl["value"] = 60.0
    assert cache.get("a") is None

    ttl["value"] = 0.0
    cache.put("b", [2.0])
    ttl["value"] = 60.0
    assert cache.get("b") is None


def test_redis_cache_survives_a_new_client_wrapper() -> None:
    client = _Redis()
    first = RedisEmbedCache(client, maxsize=4, ttl=lambda: 60.0)
    first.put("redis port", [0.2, 0.3])

    second = RedisEmbedCache(client, maxsize=4, ttl=lambda: 60.0)

    assert second.get("redis port") == [0.2, 0.3]
    assert second.name == "redis"


def test_redis_cache_evicts_the_least_recently_used() -> None:
    cache = RedisEmbedCache(_Redis(), maxsize=2, ttl=lambda: 60.0)
    cache.put("a", [1.0])
    cache.put("b", [2.0])
    assert cache.get("a") == [1.0]
    cache.put("c", [3.0])

    assert cache.get("b") is None
    assert cache.get("a") == [1.0]
    assert cache.get("c") == [3.0]


def test_redis_cache_misses_corrupt_json_and_clears() -> None:
    client = _Redis()
    cache = RedisEmbedCache(client, maxsize=4, ttl=lambda: 60.0)
    cache.put("redis port", [0.2, 0.3])
    slot = hashlib.sha256(b"redis port").hexdigest()
    client.values[f"ai-memory:embed:v:{slot}"] = "not-json"
    assert cache.get("redis port") is None

    cache.put("redis port", [0.2, 0.3])
    cache.clear()
    assert cache.get("redis port") is None
    assert client.values == {}


def test_redis_cache_respects_a_disabled_ttl() -> None:
    ttl = {"value": 60.0}
    cache = RedisEmbedCache(_Redis(), maxsize=2, ttl=lambda: ttl["value"])
    cache.put("a", [1.0])
    ttl["value"] = 0.0
    assert cache.get("a") is None
    cache.put("b", [2.0])
    ttl["value"] = 60.0
    assert cache.get("a") == [1.0]
    assert cache.get("b") is None


def test_open_embed_cache_falls_back_to_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    assert open_embed_cache("memory", maxsize=2, ttl=lambda: 1.0).name == "memory"
    assert open_embed_cache("", maxsize=2, ttl=lambda: 1.0).name == "memory"
    assert open_embed_cache("disk", maxsize=2, ttl=lambda: 1.0).name == "memory"
    assert open_embed_cache("redis", maxsize=2, ttl=lambda: 1.0, redis_url="").name == "memory"

    class Broken:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> "Broken":
            del url, kwargs
            raise RuntimeError("redis down")

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=Broken))
    opened = open_embed_cache(
        "redis", maxsize=2, ttl=lambda: 1.0, redis_url="redis://127.0.0.1:6379/0"
    )
    assert opened.name == "memory"


def test_open_embed_cache_uses_redis_when_ping_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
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
    opened = open_embed_cache(
        "redis",
        maxsize=8,
        ttl=lambda: 5.0,
        redis_url="redis://127.0.0.1:6379/0",
        socket_timeout=30,
    )

    assert opened.name == "redis"
    assert recorded["url"] == "redis://127.0.0.1:6379/0"
    assert recorded["decode_responses"] is True
    assert recorded["socket_connect_timeout"] == 2
    assert recorded["socket_timeout"] == 30


def test_configure_embed_cache_installs_redis(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setenv("AI_MEMORY_EMBED_CACHE_BACKEND", "redis")
    monkeypatch.setenv("AI_MEMORY_REDIS_URL", "redis://127.0.0.1:6379/0")
    previous = ai_memory_runtime.EMBED_CACHE
    try:
        ai_memory_background._configure_embed_cache()
        assert ai_memory_runtime.EMBED_CACHE.name == "redis"
        assert recorded["socket_timeout"] == ai_memory_background._EMBED_CACHE_SOCKET_TIMEOUT
    finally:
        ai_memory_runtime.EMBED_CACHE = previous


def test_garnet_cache_round_trip_uses_the_same_lru() -> None:
    cache = GarnetEmbedCache(_Redis(), maxsize=2, ttl=lambda: 60.0, prefix="ai-memory:embed")
    cache.put("q", [0.25, 0.5])
    assert cache.name == "garnet"
    assert cache.get("q") == [0.25, 0.5]


def test_open_embed_cache_garnet_requires_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeRedis:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> "FakeRedis":
            del kwargs
            calls.append(url)
            return FakeRedis()

        def ping(self) -> bool:
            return True

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=FakeRedis))
    assert open_embed_cache("garnet", maxsize=2, ttl=lambda: 1.0, garnet_url="").name == "memory"
    opened = open_embed_cache(
        "garnet",
        maxsize=2,
        ttl=lambda: 1.0,
        garnet_url="redis://127.0.0.1:3278/0",
    )
    assert opened.name == "memory"
    assert calls == []


def test_open_embed_cache_garnet_falls_back_when_ping_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> "Broken":
            del url, kwargs
            raise RuntimeError("garnet down")

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=Broken))
    opened = open_embed_cache(
        "garnet",
        maxsize=2,
        ttl=lambda: 1.0,
        garnet_url="redis://:secret@127.0.0.1:3278/0",
    )
    assert opened.name == "memory"


def test_open_embed_cache_uses_garnet_when_the_url_has_a_password(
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
    url = "redis://:p%40ss@127.0.0.1:3278/0"
    opened = open_embed_cache(
        "garnet",
        maxsize=8,
        ttl=lambda: 5.0,
        garnet_url=url,
        socket_timeout=30,
    )

    assert opened.name == "garnet"
    assert not isinstance(opened, GarnetEmbedCache)
    assert recorded["url"] == url
    assert recorded["decode_responses"] is True
    assert recorded["socket_connect_timeout"] == 2
    assert recorded["socket_timeout"] == 30


def test_configure_embed_cache_installs_garnet(monkeypatch: pytest.MonkeyPatch) -> None:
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
    monkeypatch.setenv("AI_MEMORY_EMBED_CACHE_BACKEND", "garnet")
    monkeypatch.setenv("AI_MEMORY_GARNET_URL", "redis://:secret@127.0.0.1:3278/0")
    previous = ai_memory_runtime.EMBED_CACHE
    try:
        ai_memory_background._configure_embed_cache()
        assert ai_memory_runtime.EMBED_CACHE.name == "garnet"
        assert recorded["url"] == "redis://:secret@127.0.0.1:3278/0"
        assert recorded["socket_timeout"] == ai_memory_background._EMBED_CACHE_SOCKET_TIMEOUT
    finally:
        ai_memory_runtime.EMBED_CACHE = previous


def _cache(connection: sqlite3.Connection, **overrides: Any) -> sqlite_store.SqliteEmbedCache:
    options: dict[str, Any] = {"maxsize": 4, "ttl": lambda: 60.0}
    options.update(overrides)
    return sqlite_store.SqliteEmbedCache(connection, **options)


def test_sqlite_cache_survives_a_reopened_file(tmp_path: Path) -> None:
    path = str(tmp_path / "ai-memory.sqlite")
    first = sqlite_store.connect(path)
    _cache(first).put("redis port", [0.2, 0.3])
    first.close()

    second = sqlite_store.connect(path)
    reopened = _cache(second)

    assert reopened.name == "sqlite"
    assert reopened.get("redis port") == [0.2, 0.3]


def test_sqlite_cache_evicts_the_least_recently_used(tmp_path: Path) -> None:
    connection = sqlite_store.connect(str(tmp_path / "ai-memory.sqlite"))
    cache = _cache(connection, maxsize=2)

    cache.put("a", [1.0])
    cache.put("b", [2.0])
    assert cache.get("a") == [1.0]
    cache.put("c", [3.0])

    assert cache.get("b") is None
    assert cache.get("a") == [1.0]
    assert cache.get("c") == [3.0]


def test_sqlite_cache_respects_a_disabled_ttl_and_expires_on_the_wall_clock(
    tmp_path: Path,
) -> None:
    ttl = {"value": 60.0}
    cache = _cache(
        sqlite_store.connect(str(tmp_path / "ai-memory.sqlite")),
        ttl=lambda: ttl["value"],
    )

    cache.put("a", [1.0])
    ttl["value"] = 0.0
    assert cache.get("a") is None
    cache.put("b", [2.0])
    ttl["value"] = 60.0
    assert cache.get("b") is None

    ttl["value"] = 0.01
    cache.put("c", [3.0])
    time.sleep(0.02)
    ttl["value"] = 60.0
    assert cache.get("c") is None
    assert cache.get("a") == [1.0]


def test_sqlite_cache_misses_corrupt_json_and_clears(tmp_path: Path) -> None:
    connection = sqlite_store.connect(str(tmp_path / "ai-memory.sqlite"))
    cache = _cache(connection)

    cache.put("redis port", [0.2, 0.3])
    slot = hashlib.sha256(b"redis port").hexdigest()
    connection.execute("UPDATE embed_cache SET payload = ? WHERE slot = ?", ("not-json", slot))
    assert cache.get("redis port") is None

    cache.put("redis port", [0.2, 0.3])
    cache.clear()
    assert cache.get("redis port") is None


def test_sqlite_cache_file_is_readable_only_by_this_user(tmp_path: Path) -> None:
    path = tmp_path / "ai-memory.sqlite"
    sqlite_store.connect(str(path))

    assert path.stat().st_mode & 0o777 == 0o600


def test_open_embed_cache_sqlite_falls_back_without_a_file(tmp_path: Path) -> None:
    missing = tmp_path / "ai-memory.sqlite"
    opened = open_embed_cache("sqlite", maxsize=2, ttl=lambda: 1.0, sqlite_path="")

    assert opened.name == "memory"
    assert not missing.exists()


def test_open_embed_cache_sqlite_falls_back_when_the_path_is_a_directory(
    tmp_path: Path,
) -> None:
    opened = open_embed_cache("sqlite", maxsize=2, ttl=lambda: 1.0, sqlite_path=str(tmp_path))

    assert opened.name == "memory"


def test_open_embed_cache_uses_sqlite_when_the_file_opens(tmp_path: Path) -> None:
    path = tmp_path / "ai-memory.sqlite"
    opened = open_embed_cache("sqlite", maxsize=2, ttl=lambda: 1.0, sqlite_path=str(path))

    assert opened.name == "sqlite"
    assert not isinstance(opened, sqlite_store.SqliteEmbedCache)
    assert path.exists()
    opened.close()


def test_configure_embed_cache_installs_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_EMBED_CACHE_BACKEND", "sqlite")
    monkeypatch.setenv("AI_MEMORY_SQLITE_PATH", str(tmp_path / "ai-memory.sqlite"))
    previous = ai_memory_runtime.EMBED_CACHE
    try:
        ai_memory_background._configure_embed_cache()
        assert ai_memory_runtime.EMBED_CACHE.name == "sqlite"
    finally:
        ai_memory_runtime.EMBED_CACHE = previous


def _install_redis(monkeypatch: pytest.MonkeyPatch, client: _Redis) -> dict[str, Any]:
    recorded: dict[str, Any] = {}

    class FakeRedis:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> _Redis:
            recorded["url"] = url
            recorded.update(kwargs)
            return client

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=FakeRedis))
    return recorded


class _BlockingRedis(_Redis):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.started.set()
        assert self.release.wait(2.0)
        super().set(key, value, ex)


class _BoomRedis(_Redis):
    def get(self, key: str) -> str | None:
        del key
        raise TimeoutError("cache get timed out")

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        del key, value, ex
        raise TimeoutError("cache put timed out")


def test_open_embed_cache_wraps_redis_and_keeps_the_backend_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_redis(monkeypatch, _Redis())
    opened = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    try:
        assert opened.name == "redis"
        assert not isinstance(opened, RedisEmbedCache)
        assert not isinstance(opened, MemoryEmbedCache)
    finally:
        opened.close()


def test_open_embed_cache_wraps_garnet_and_keeps_the_backend_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_redis(monkeypatch, _Redis())
    opened = open_embed_cache(
        "garnet",
        maxsize=4,
        ttl=lambda: 60.0,
        garnet_url="redis://:secret@127.0.0.1:3278/0",
    )
    try:
        assert opened.name == "garnet"
        assert not isinstance(opened, GarnetEmbedCache)
    finally:
        opened.close()


def test_tiered_cache_hits_local_lru_after_the_store_is_cleared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis_client = _Redis()
    _install_redis(monkeypatch, redis_client)
    redis_cache = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    garnet_client = _Redis()
    _install_redis(monkeypatch, garnet_client)
    garnet_cache = open_embed_cache(
        "garnet",
        maxsize=4,
        ttl=lambda: 60.0,
        garnet_url="redis://:secret@127.0.0.1:3278/0",
    )
    sqlite_path = tmp_path / "ai-memory.sqlite"
    sqlite_cache = open_embed_cache(
        "sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(sqlite_path)
    )
    try:
        for cache in (redis_cache, garnet_cache, sqlite_cache):
            cache.put("port", [0.2, 0.3])
            cache.close()
        _install_redis(monkeypatch, redis_client)
        redis_cache = open_embed_cache(
            "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
        )
        _install_redis(monkeypatch, garnet_client)
        garnet_cache = open_embed_cache(
            "garnet",
            maxsize=4,
            ttl=lambda: 60.0,
            garnet_url="redis://:secret@127.0.0.1:3278/0",
        )
        sqlite_cache = open_embed_cache(
            "sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(sqlite_path)
        )
        assert redis_cache.get("port") == [0.2, 0.3]
        assert garnet_cache.get("port") == [0.2, 0.3]
        assert sqlite_cache.get("port") == [0.2, 0.3]
        redis_client.values.clear()
        redis_client.lists.clear()
        garnet_client.values.clear()
        garnet_client.lists.clear()
        connection = sqlite3.connect(sqlite_path)
        connection.execute("DELETE FROM embed_cache")
        connection.commit()
        connection.close()
        assert redis_cache.get("port") == [0.2, 0.3]
        assert garnet_cache.get("port") == [0.2, 0.3]
        assert sqlite_cache.get("port") == [0.2, 0.3]
    finally:
        redis_cache.close()
        garnet_cache.close()
        sqlite_cache.close()


def test_tiered_cache_refills_from_the_persistent_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    redis_client = _Redis()
    _install_redis(monkeypatch, redis_client)
    first = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    first.put("redis port", [0.4, 0.5])
    first.close()
    second = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    sqlite_path = tmp_path / "ai-memory.sqlite"
    sqlite_first = open_embed_cache(
        "sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(sqlite_path)
    )
    sqlite_first.put("sqlite port", [0.6, 0.7])
    sqlite_first.close()
    sqlite_second = open_embed_cache(
        "sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(sqlite_path)
    )
    try:
        assert second.get("redis port") == [0.4, 0.5]
        redis_client.values.clear()
        redis_client.lists.clear()
        assert second.get("redis port") == [0.4, 0.5]
        assert sqlite_second.get("sqlite port") == [0.6, 0.7]
        connection = sqlite3.connect(sqlite_path)
        connection.execute("DELETE FROM embed_cache")
        connection.commit()
        connection.close()
        assert sqlite_second.get("sqlite port") == [0.6, 0.7]
    finally:
        second.close()
        sqlite_second.close()


def test_redis_put_hits_locally_before_the_remote_write_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _BlockingRedis()
    _install_redis(monkeypatch, client)
    cache = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    try:
        cache.put("slow", [1.0, 2.0])
        assert client.started.wait(2.0)
        assert cache.get("slow") == [1.0, 2.0]
        assert client.values == {}
    finally:
        client.release.set()
        cache.close()


def test_sqlite_put_is_visible_to_a_reopened_wrapper(tmp_path: Path) -> None:
    path = tmp_path / "ai-memory.sqlite"
    first = open_embed_cache("sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(path))
    first.put("redis port", [0.2, 0.3])
    first.close()
    second = open_embed_cache("sqlite", maxsize=4, ttl=lambda: 60.0, sqlite_path=str(path))
    try:
        assert second.get("redis port") == [0.2, 0.3]
    finally:
        second.close()


def test_clear_drops_local_and_remote_and_ignores_an_inflight_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _BlockingRedis()
    _install_redis(monkeypatch, client)
    cache = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    finished = threading.Event()

    def _clear() -> None:
        cache.clear()
        finished.set()

    try:
        cache.put("stale", [9.0])
        assert client.started.wait(2.0)
        worker = threading.Thread(target=_clear)
        worker.start()
        client.release.set()
        worker.join(2.0)
        assert finished.is_set()
        assert cache.get("stale") is None
        assert client.values == {}
    finally:
        client.release.set()
        cache.close()


def test_close_waits_for_the_async_remote_write(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _BlockingRedis()
    _install_redis(monkeypatch, client)
    cache = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    closed = threading.Event()

    def _close() -> None:
        cache.close()
        closed.set()

    cache.put("slow", [1.0])
    assert client.started.wait(2.0)
    worker = threading.Thread(target=_close)
    worker.start()
    assert not closed.wait(0.1)
    client.release.set()
    worker.join(2.0)
    assert closed.is_set()
    assert client.values


def test_open_embed_cache_defaults_to_a_one_second_socket_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_redis(monkeypatch, _Redis())
    opened = open_embed_cache(
        "redis", maxsize=2, ttl=lambda: 1.0, redis_url="redis://127.0.0.1:6379/0"
    )
    try:
        assert recorded["socket_timeout"] == 1.0
        assert recorded["socket_connect_timeout"] == 2
    finally:
        opened.close()


def test_queue_socket_timeout_stays_thirty() -> None:
    assert ai_memory_background._REDIS_SOCKET_TIMEOUT == 30.0
    assert ai_memory_background._EMBED_CACHE_SOCKET_TIMEOUT == 1.0
    assert (
        ai_memory_background._EMBED_CACHE_SOCKET_TIMEOUT
        != ai_memory_background._REDIS_SOCKET_TIMEOUT
    )


def test_cache_timeouts_miss_and_do_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_redis(monkeypatch, _BoomRedis())
    cache = open_embed_cache(
        "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
    )
    try:
        cache.put("q", [1.0])
        cache.close()
        cache = open_embed_cache(
            "redis", maxsize=4, ttl=lambda: 60.0, redis_url="redis://127.0.0.1:6379/0"
        )
        assert cache.get("q") is None
    finally:
        cache.close()


def test_memory_fallback_stays_an_unwrapped_memory_cache() -> None:
    opened = open_embed_cache("memory", maxsize=2, ttl=lambda: 1.0)
    assert isinstance(opened, MemoryEmbedCache)
    assert opened.name == "memory"
