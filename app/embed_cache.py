"""Query-vector cache with interchangeable stores.

`EmbedCache` is the interface. `MemoryEmbedCache` is a bounded LRU in this
process: it disappears when the process stops. `RedisEmbedCache` and
`GarnetEmbedCache` keep the same bound and the same get/put contract in a RESP
server. `SqliteEmbedCache` keeps it in a local SQLite file. A restart can reuse
vectors from Redis, Garnet, or SQLite. Garnet refuses to start without a
password. `open_embed_cache` selects one at startup. Redis, Garnet, and SQLite
sit behind a process-local LRU: a hit stays in this process, a miss refills
from the persistent store, and Redis/Garnet writes go out asynchronously. If
the chosen store is down or unconfigured, the memory store is used.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger("ai-memory-mcp")


def cache_key(model: str, dims: int, text: str) -> str:
    """One slot per model, width, and exact query text."""
    return f"{model}\n{dims}\n{text}"


class EmbedCache(ABC):
    """Store a query vector and hand it back while it is still fresh."""

    name: str

    @abstractmethod
    def get(self, key: str) -> list[float] | None: ...

    @abstractmethod
    def put(self, key: str, vector: list[float]) -> None: ...

    @abstractmethod
    def clear(self) -> None: ...

    def close(self) -> None:  # noqa: B027 - the in-process store holds nothing
        """Release a server connection. The memory store keeps nothing open."""


class MemoryEmbedCache(EmbedCache):
    """Bounded LRU. Entries live only as long as this process."""

    name = "memory"

    def __init__(self, *, maxsize: int, ttl: Callable[[], float]) -> None:
        self._maxsize = max(1, maxsize)
        self._ttl = ttl
        self._items: OrderedDict[str, tuple[float, list[float]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> list[float] | None:
        ttl = self._ttl()
        if ttl <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            cached = self._items.get(key)
            if cached is None:
                return None
            if now - cached[0] > ttl:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return list(cached[1])

    def put(self, key: str, vector: list[float]) -> None:
        if self._ttl() <= 0 or not vector:
            return
        stored = [float(value) for value in vector]
        now = time.monotonic()
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                self._items[key] = (now, stored)
                return
            while len(self._items) >= self._maxsize:
                self._items.popitem(last=False)
            self._items[key] = (now, stored)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


class TieredEmbedCache(EmbedCache):
    """Process-local LRU in front of a persistent store.

    `name` stays the persistent store's name so health checks still report
    redis, garnet, or sqlite. A local hit does not touch the remote store.
    Redis and Garnet puts return after the local write; the remote write runs
    on one background thread. SQLite puts stay synchronous.
    """

    def __init__(
        self,
        local: MemoryEmbedCache,
        remote: EmbedCache,
        *,
        async_put: bool,
    ) -> None:
        self.name = remote.name
        self._local = local
        self._remote = remote
        self._async_put = async_put
        self._io_lock = threading.Lock()
        self._gen = 0
        self._executor: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="embed-cache")
            if async_put
            else None
        )

    def get(self, key: str) -> list[float] | None:
        cached = self._local.get(key)
        if cached is not None:
            return cached
        with self._io_lock:
            cached = self._local.get(key)
            if cached is not None:
                return cached
            remote = self._remote.get(key)
            if remote is None:
                return None
            self._local.put(key, remote)
            return list(remote)

    def put(self, key: str, vector: list[float]) -> None:
        if not vector:
            return
        stored = [float(value) for value in vector]
        with self._io_lock:
            generation = self._gen
            self._local.put(key, stored)
            if not self._async_put:
                self._remote.put(key, stored)
                return
            executor = self._executor
        if executor is None:
            return
        try:
            executor.submit(self._remote_put, key, stored, generation)
        except RuntimeError:
            return

    def _remote_put(self, key: str, vector: list[float], generation: int) -> None:
        with self._io_lock:
            if generation != self._gen:
                return
            self._remote.put(key, vector)

    def clear(self) -> None:
        with self._io_lock:
            self._gen += 1
            self._local.clear()
            self._remote.clear()

    def close(self) -> None:
        with self._io_lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=True)
        self._remote.close()


def _tiered(local: MemoryEmbedCache, remote: EmbedCache, *, async_put: bool) -> EmbedCache:
    """Keep the memory fallback unwrapped. A live persistent store gets a local LRU."""
    if remote is local:
        return local
    return TieredEmbedCache(local, remote, async_put=async_put)


class RedisEmbedCache(EmbedCache):
    """Same bound as the memory cache, stored in Redis so a restart keeps it.

    The order list is the LRU. Value keys expire on their own TTL. This process
    serializes its own updates; two processes sharing the prefix can race the
    length by a few entries.
    """

    name = "redis"

    def __init__(
        self,
        client: Any,
        *,
        maxsize: int,
        ttl: Callable[[], float],
        prefix: str = "ai-memory:embed",
    ) -> None:
        self._client = client
        self._maxsize = max(1, maxsize)
        self._ttl = ttl
        self._prefix = (prefix or "ai-memory:embed").rstrip(":")
        self._order_key = f"{self._prefix}:order"
        self._lock = threading.Lock()

    def _slot(self, key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _data_key(self, slot: str) -> str:
        return f"{self._prefix}:v:{slot}"

    def get(self, key: str) -> list[float] | None:
        if self._ttl() <= 0:
            return None
        slot = self._slot(key)
        try:
            with self._lock:
                raw = self._client.get(self._data_key(slot))
                if raw is None:
                    self._client.lrem(self._order_key, 0, slot)
                    return None
                # A hit is a use. Keep this slot newest, same rule as the memory LRU.
                self._client.lrem(self._order_key, 0, slot)
                self._client.rpush(self._order_key, slot)
        except Exception:
            logger.warning("embed cache redis get failed", exc_info=True)
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, list) or not parsed:
            return None
        try:
            return [float(value) for value in parsed]
        except (TypeError, ValueError):
            return None

    def put(self, key: str, vector: list[float]) -> None:
        ttl = self._ttl()
        if ttl <= 0 or not vector:
            return
        slot = self._slot(key)
        payload = json.dumps([float(value) for value in vector], separators=(",", ":"))
        expires = max(1, math.ceil(ttl))
        try:
            with self._lock:
                self._client.set(self._data_key(slot), payload, ex=expires)
                self._client.lrem(self._order_key, 0, slot)
                self._client.rpush(self._order_key, slot)
                extra = int(self._client.llen(self._order_key)) - self._maxsize
                while extra > 0:
                    old = self._client.lpop(self._order_key)
                    if old:
                        self._client.delete(self._data_key(str(old)))
                    extra -= 1
        except Exception:
            logger.warning("embed cache redis put failed", exc_info=True)

    def clear(self) -> None:
        try:
            with self._lock:
                slots = self._client.lrange(self._order_key, 0, -1) or []
                keys = [self._data_key(str(slot)) for slot in slots]
                keys.append(self._order_key)
                self._client.delete(*keys)
        except Exception:
            logger.warning("embed cache redis clear failed", exc_info=True)

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            logger.warning("embed cache close failed", exc_info=True)


class GarnetEmbedCache(RedisEmbedCache):
    """Same LRU as Redis. Garnet speaks RESP, so the commands are the same.

    The server is required to demand a password. `open_embed_cache` will not
    select this store when the URL has none.
    """

    name = "garnet"


def _url_has_password(url: str) -> bool:
    """True when `scheme://:secret@host` or `scheme://user:secret@host` is set."""
    return bool(urlsplit(url.strip()).password)


def _open_resp_cache(
    memory: EmbedCache,
    *,
    url: str,
    cache_cls: type[RedisEmbedCache],
    prefix: str,
    maxsize: int,
    ttl: Callable[[], float],
    socket_connect_timeout: float,
    socket_timeout: float,
    empty_message: str,
    down_message: str,
    ready_message: str,
) -> EmbedCache:
    if not url:
        logger.warning(empty_message)
        return memory
    try:
        import redis

        client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=socket_connect_timeout,
            socket_timeout=socket_timeout,
        )
        client.ping()
    except Exception:
        logger.warning(down_message, exc_info=True)
        return memory
    logger.info(ready_message, prefix)
    return cache_cls(client, maxsize=maxsize, ttl=ttl, prefix=prefix)


def open_embed_cache(
    backend: str,
    *,
    maxsize: int,
    ttl: Callable[[], float],
    redis_url: str = "",
    garnet_url: str = "",
    sqlite_path: str = "",
    prefix: str = "ai-memory:embed",
    socket_connect_timeout: float = 2,
    socket_timeout: float = 1.0,
) -> EmbedCache:
    """Pick memory, Redis, Garnet, or SQLite. A failure returns the memory store."""
    chosen = (backend or "memory").strip().lower()
    memory = MemoryEmbedCache(maxsize=maxsize, ttl=ttl)
    if chosen in {"", "memory"}:
        return memory
    if chosen == "garnet":
        url = garnet_url.strip()
        if url and not _url_has_password(url):
            logger.warning(
                "AI_MEMORY_EMBED_CACHE_BACKEND=garnet but AI_MEMORY_GARNET_URL has no password; "
                "using memory cache"
            )
            return memory
        return _tiered(
            memory,
            _open_resp_cache(
                memory,
                url=url,
                cache_cls=GarnetEmbedCache,
                prefix=prefix,
                maxsize=maxsize,
                ttl=ttl,
                socket_connect_timeout=socket_connect_timeout,
                socket_timeout=socket_timeout,
                empty_message=(
                    "AI_MEMORY_EMBED_CACHE_BACKEND=garnet but AI_MEMORY_GARNET_URL is empty; "
                    "using memory cache"
                ),
                down_message="garnet embed cache unavailable; using memory cache",
                ready_message="embed cache uses garnet prefix %s",
            ),
            async_put=True,
        )
    if chosen == "sqlite":
        return _tiered(
            memory,
            _open_sqlite_cache(
                memory,
                path=sqlite_path,
                prefix=prefix,
                maxsize=maxsize,
                ttl=ttl,
            ),
            async_put=False,
        )
    if chosen != "redis":
        logger.warning("unknown AI_MEMORY_EMBED_CACHE_BACKEND=%s; using memory cache", backend)
        return memory
    return _tiered(
        memory,
        _open_resp_cache(
            memory,
            url=redis_url.strip(),
            cache_cls=RedisEmbedCache,
            prefix=prefix,
            maxsize=maxsize,
            ttl=ttl,
            socket_connect_timeout=socket_connect_timeout,
            socket_timeout=socket_timeout,
            empty_message=(
                "AI_MEMORY_EMBED_CACHE_BACKEND=redis but AI_MEMORY_REDIS_URL is empty; "
                "using memory cache"
            ),
            down_message="redis embed cache unavailable; using memory cache",
            ready_message="embed cache uses redis prefix %s",
        ),
        async_put=True,
    )


def _open_sqlite_cache(
    memory: EmbedCache,
    *,
    path: str,
    prefix: str,
    maxsize: int,
    ttl: Callable[[], float],
) -> EmbedCache:
    file = path.strip()
    if not file:
        logger.warning(
            "AI_MEMORY_EMBED_CACHE_BACKEND=sqlite but AI_MEMORY_SQLITE_PATH is empty; "
            "using memory cache"
        )
        return memory
    try:
        from app import sqlite_store

        connection = sqlite_store.connect(file)
    except Exception:
        logger.warning("sqlite embed cache unavailable; using memory cache", exc_info=True)
        return memory
    logger.info("embed cache uses sqlite %s", file)
    return sqlite_store.SqliteEmbedCache(connection, maxsize=maxsize, ttl=ttl, prefix=prefix)
