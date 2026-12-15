"""Background distill queue with interchangeable stores.

`DistillQueue` is the interface. `MemoryDistillQueue` keeps at most 256 ids in
this process. `RedisDistillQueue` keeps the same cap in a Redis list.
`NatsDistillQueue` keeps it in a JetStream work queue. `SqliteDistillQueue`
keeps it in a local SQLite file. A restart does not drop ids that were already
queued on Redis, NATS, or SQLite. `open_distill_queue` picks one at startup.
If the chosen server is down or unconfigured, the memory queue is used.
"""

from __future__ import annotations

import logging
import queue
import threading
from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import Any

logger = logging.getLogger("ai-memory-mcp")


def pack(user_id: str, memory_id: str) -> str:
    return f"{user_id}\n{memory_id}"


def unpack(raw: str | bytes | None) -> tuple[str, str] | None:
    if raw is None:
        return None
    text = raw.decode() if isinstance(raw, bytes) else raw
    user_id, sep, memory_id = text.partition("\n")
    if not sep or not user_id or not memory_id:
        return None
    return user_id, memory_id


class DistillQueue(ABC):
    """Hold episode ids until the background distill loop takes them."""

    name: str

    @abstractmethod
    def put(self, user_id: str, memory_id: str) -> bool: ...

    @abstractmethod
    def get(self, timeout: float) -> tuple[str, str] | None: ...

    @abstractmethod
    def get_nowait(self) -> tuple[str, str] | None: ...

    @abstractmethod
    def depth(self) -> int | None: ...

    def close(self) -> None:  # noqa: B027 - the in-process store holds nothing
        """Release a server connection. The default stores keep nothing open."""

    def discard(self, memory_ids: Collection[str]) -> int:
        """Drop queued ids. External queues keep their messages; the consumer skips them."""
        del memory_ids
        return 0


class MemoryDistillQueue(DistillQueue):
    """Bounded queue in this process. A restart drops ids that were still queued."""

    name = "memory"

    def __init__(self, maxsize: int = 256) -> None:
        self._items: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=max(1, maxsize))

    def put(self, user_id: str, memory_id: str) -> bool:
        try:
            self._items.put_nowait((user_id, memory_id))
        except queue.Full:
            return False
        return True

    def get(self, timeout: float) -> tuple[str, str] | None:
        try:
            return self._items.get(timeout=timeout)
        except queue.Empty:
            return None

    def get_nowait(self) -> tuple[str, str] | None:
        try:
            return self._items.get_nowait()
        except queue.Empty:
            return None

    def depth(self) -> int | None:
        return self._items.qsize()

    def discard(self, memory_ids: Collection[str]) -> int:
        """Remove these ids from the in-process queue and put the rest back."""
        wanted = {memory_id for memory_id in memory_ids if memory_id}
        if not wanted:
            return 0
        kept: list[tuple[str, str]] = []
        removed = 0
        while True:
            try:
                user_id, memory_id = self._items.get_nowait()
            except queue.Empty:
                break
            if memory_id in wanted:
                removed += 1
                continue
            kept.append((user_id, memory_id))
        for user_id, memory_id in kept:
            try:
                self._items.put_nowait((user_id, memory_id))
            except queue.Full:
                logger.warning("distill queue lost an id while discarding a deleted scope")
        return removed


class RedisDistillQueue(DistillQueue):
    """Same cap as the memory queue, stored in one Redis list."""

    name = "redis"

    def __init__(self, client: Any, key: str = "ai-memory:distill", maxsize: int = 256) -> None:
        self._client = client
        self._key = key or "ai-memory:distill"
        self._maxsize = max(1, maxsize)

    def put(self, user_id: str, memory_id: str) -> bool:
        try:
            if int(self._client.llen(self._key)) >= self._maxsize:
                return False
            self._client.rpush(self._key, pack(user_id, memory_id))
        except Exception:
            # Caller treats False as soft failure; never raise into memory_add.
            return False
        return True

    def get(self, timeout: float) -> tuple[str, str] | None:
        found = self._client.blpop(self._key, timeout=max(1, int(timeout)))
        if not found:
            return None
        _key, raw = found
        return unpack(raw)

    def get_nowait(self) -> tuple[str, str] | None:
        return unpack(self._client.lpop(self._key))

    def depth(self) -> int | None:
        try:
            return int(self._client.llen(self._key))
        except Exception:
            return None

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            logger.warning("redis distill queue close failed", exc_info=True)


class NatsDistillQueue(DistillQueue):
    """JetStream work queue. `get` acknowledges the message as it takes it."""

    name = "nats"
    _NOWAIT_S = 0.05

    def __init__(self, client: Any) -> None:
        self._client = client

    def put(self, user_id: str, memory_id: str) -> bool:
        try:
            return bool(self._client.publish(pack(user_id, memory_id).encode()))
        except Exception:
            # Caller treats False as soft failure; never raise into memory_add.
            return False

    def get(self, timeout: float) -> tuple[str, str] | None:
        raw = self._client.fetch(timeout)
        if raw is None:
            return None
        item = unpack(raw)
        if item is None:
            logger.warning("distill nats message dropped; payload was not an episode id")
        return item

    def get_nowait(self) -> tuple[str, str] | None:
        return self.get(self._NOWAIT_S)

    def depth(self) -> int | None:
        try:
            return int(self._client.depth())
        except Exception:
            return None

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            logger.warning("nats distill queue close failed", exc_info=True)


class SwitchableDistillQueue(DistillQueue):
    """One active queue plus an optional replacement that waits for the drain.

    A saved replacement takes new ids at once so the old queue can empty. The
    consumer keeps reading the old queue and switches only after it reports
    empty, then closes the old connection. No queued id is dropped.
    """

    _POLL_S = 1.0

    def __init__(self, active: DistillQueue, label: str = "distill") -> None:
        self._active = active
        self._label = label
        self._pending: DistillQueue | None = None
        self._lock = threading.Lock()
        # Serializes producers with a swap so no id is written into a queue
        # that has just been closed. Reads never take it.
        self._put_lock = threading.Lock()

    @property
    def name(self) -> str:
        with self._lock:
            return self._active.name

    @property
    def pending_name(self) -> str | None:
        with self._lock:
            return None if self._pending is None else self._pending.name

    def put(self, user_id: str, memory_id: str) -> bool:
        with self._put_lock:
            with self._lock:
                target = self._pending or self._active
            return target.put(user_id, memory_id)

    def get(self, timeout: float) -> tuple[str, str] | None:
        with self._lock:
            active = self._active
            pending = self._pending
        # Poll faster while a replacement waits so the switch is not delayed
        # by the consumer's idle timeout.
        item = active.get(min(timeout, self._POLL_S) if pending is not None else timeout)
        if item is not None:
            return item
        self._swap_if_drained(active)
        return None

    def get_nowait(self) -> tuple[str, str] | None:
        with self._lock:
            active = self._active
        item = active.get_nowait()
        if item is not None:
            return item
        self._swap_if_drained(active)
        return None

    def depth(self) -> int | None:
        with self._lock:
            active = self._active
            pending = self._pending
        depth = active.depth()
        if pending is None or depth is None:
            return depth
        return depth if depth > 0 else pending.depth()

    def request(self, replacement: DistillQueue) -> bool:
        """Send new ids to `replacement`; consume the old queue before switching."""
        with self._put_lock:
            with self._lock:
                if replacement is self._active:
                    return False
                previous = self._pending
                self._pending = replacement
                active = self._active
            if previous is not None:
                previous.close()
        self._swap_if_drained(active)
        return True

    def _swap_if_drained(self, active: DistillQueue) -> None:
        with self._lock:
            if self._active is not active or self._pending is None:
                return
            pending = self._pending
        try:
            depth = active.depth()
        except Exception:
            logger.warning("distill queue drain check failed", exc_info=True)
            return
        if depth != 0:
            return
        with self._lock:
            if self._active is not active or self._pending is not pending:
                return
            self._active = pending
            self._pending = None
        logger.info("%s queue switched %s -> %s", self._label, active.name, pending.name)
        active.close()


def open_distill_queue(
    backend: str,
    *,
    maxsize: int = 256,
    redis_url: str = "",
    key: str = "ai-memory:distill",
    nats_url: str = "",
    nats_stream: str = "ai-memory-distill",
    nats_subject: str = "ai-memory.distill",
    nats_durable: str = "ai-memory-distill",
    sqlite_path: str = "",
    socket_connect_timeout: float = 2,
    socket_timeout: float = 30,
) -> DistillQueue:
    """Pick memory, Redis, NATS, or SQLite. A failure returns the memory queue."""
    chosen = (backend or "memory").strip().lower()
    memory = MemoryDistillQueue(maxsize)
    if chosen in {"", "memory"}:
        return memory
    if chosen == "nats":
        return _open_nats(
            memory,
            nats_url=nats_url,
            nats_stream=nats_stream,
            nats_subject=nats_subject,
            nats_durable=nats_durable,
            maxsize=maxsize,
            socket_connect_timeout=socket_connect_timeout,
            socket_timeout=socket_timeout,
        )
    if chosen == "sqlite":
        return _open_sqlite(memory, path=sqlite_path, maxsize=maxsize, key=key)
    if chosen != "redis":
        logger.warning("unknown AI_MEMORY_DISTILL_BACKEND=%s; using memory queue", backend)
        return memory
    url = redis_url.strip()
    if not url:
        logger.warning(
            "AI_MEMORY_DISTILL_BACKEND=redis but AI_MEMORY_REDIS_URL is empty; using memory queue"
        )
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
        logger.warning("redis distill queue unavailable; using memory queue", exc_info=True)
        return memory
    logger.info("distill queue uses redis key %s", key)
    return RedisDistillQueue(client, key, maxsize)


def _open_nats(
    memory: MemoryDistillQueue,
    *,
    nats_url: str,
    nats_stream: str,
    nats_subject: str,
    nats_durable: str,
    maxsize: int,
    socket_connect_timeout: float,
    socket_timeout: float,
) -> DistillQueue:
    url = nats_url.strip()
    if not url:
        logger.warning(
            "AI_MEMORY_DISTILL_BACKEND=nats but AI_MEMORY_NATS_URL is empty; using memory queue"
        )
        return memory
    stream = (nats_stream or "ai-memory-distill").strip()
    subject = (nats_subject or "ai-memory.distill").strip()
    durable = (nats_durable or "ai-memory-distill").strip()
    try:
        from app import distill_nats

        client = distill_nats.connect(
            url,
            stream=stream,
            subject=subject,
            durable=durable,
            max_msgs=max(1, maxsize),
            connect_timeout=socket_connect_timeout,
            request_timeout=socket_timeout,
        )
    except Exception:
        logger.warning("nats distill queue unavailable; using memory queue", exc_info=True)
        return memory
    logger.info("distill queue uses nats stream %s subject %s", stream, subject)
    return NatsDistillQueue(client)


def _open_sqlite(memory: MemoryDistillQueue, *, path: str, maxsize: int, key: str) -> DistillQueue:
    file = path.strip()
    if not file:
        logger.warning(
            "AI_MEMORY_DISTILL_BACKEND=sqlite but AI_MEMORY_SQLITE_PATH is empty; "
            "using memory queue"
        )
        return memory
    try:
        from app import sqlite_store

        connection = sqlite_store.connect(file)
    except Exception:
        logger.warning("sqlite distill queue unavailable; using memory queue", exc_info=True)
        return memory
    logger.info("distill queue uses sqlite %s slot %s", file, key or "ai-memory:distill")
    return sqlite_store.SqliteDistillQueue(
        connection, maxsize=maxsize, key=key or "ai-memory:distill"
    )
