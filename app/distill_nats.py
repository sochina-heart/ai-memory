"""JetStream backing for the distill queue.

The public queue stays synchronous. This module owns one asyncio loop on a
daemon thread and talks to a work-queue stream. A taken message is acknowledged
immediately, the same moment a Redis BLPOP removes the id.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import nats.errors
from nats.js import api
from nats.js.errors import FetchDisconnectedError, NotFoundError, ServiceUnavailableError

logger = logging.getLogger("ai-memory-mcp")

_NOWAIT_S = 0.05


class JetStreamQueue:
    """Sync face of one durable pull consumer. Lives for the process."""

    def __init__(
        self,
        url: str,
        *,
        stream: str,
        subject: str,
        durable: str,
        max_msgs: int,
        connect_timeout: float,
        request_timeout: float,
    ) -> None:
        self._url, self._user, self._password = client_auth(url)
        self._stream = stream
        self._subject = subject
        self._durable = durable
        self._max_msgs = max(1, max_msgs)
        self._connect_timeout = max(1.0, float(connect_timeout))
        self._request_timeout = max(1.0, float(request_timeout))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._nc: Any = None
        self._js: Any = None
        self._sub: Any = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._thread_main, name="ai-memory-nats", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(self._connect_timeout + 5):
            self.close()
            raise TimeoutError("nats distill queue did not connect in time")
        if self._error is not None:
            error = self._error
            self.close()
            raise error

    def close(self) -> None:
        loop = self._loop
        thread = self._thread
        if loop is not None and loop.is_running():
            if self._nc is not None:
                try:
                    self._call(self._nc.close(), 2)
                except Exception:
                    logger.debug("nats close failed", exc_info=True)
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=2)

    def publish(self, payload: bytes) -> bool:
        """False when the stream refuses the message. Other failures raise."""
        return bool(self._call(self._publish(payload), self._request_timeout))

    def fetch(self, timeout: float) -> bytes | None:
        """None when the wait expires with no message. Disconnects raise."""
        wait = max(_NOWAIT_S, float(timeout))
        return self._call(self._fetch(wait), wait + 2)

    def depth(self) -> int:
        return int(self._call(self._depth(), self._request_timeout))

    def _call(self, coro: Any, timeout: float) -> Any:
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("nats distill queue is not connected")
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._setup())
        except Exception as exc:
            self._error = exc
            self._ready.set()
            loop.close()
            self._loop = None
            return
        self._ready.set()
        loop.run_forever()
        loop.close()

    async def _setup(self) -> None:
        import nats

        self._nc = await nats.connect(
            self._url,
            name="ai-memory-distill",
            connect_timeout=int(self._connect_timeout),
            allow_reconnect=True,
            user=self._user,
            password=self._password,
        )
        self._js = self._nc.jetstream()
        await ensure_stream(
            self._js,
            name=self._stream,
            subject=self._subject,
            max_msgs=self._max_msgs,
        )
        self._sub = await self._js.pull_subscribe(
            self._subject,
            durable=self._durable,
            stream=self._stream,
        )

    async def _publish(self, payload: bytes) -> bool:
        try:
            await self._js.publish(
                self._subject,
                payload,
                timeout=self._request_timeout,
                stream=self._stream,
            )
        except ServiceUnavailableError:
            return False
        return True

    async def _fetch(self, timeout: float) -> bytes | None:
        try:
            msgs = await self._sub.fetch(1, timeout=timeout)
        except FetchDisconnectedError:
            raise
        except nats.errors.TimeoutError:
            return None
        if not msgs:
            return None
        message = msgs[0]
        await message.ack()
        data = message.data
        return data if isinstance(data, bytes) else None

    async def _depth(self) -> int:
        info = await self._js.stream_info(self._stream)
        return int(info.state.messages)


def client_auth(url: str) -> tuple[str, str | None, str | None]:
    """Split `nats://user:password@host:4222` into a URL with no userinfo.

    This Python leaves userinfo percent-encoded, so the user and password are
    decoded once here. A URL with no password is left unchanged, so a token in
    the user position still works.
    """
    raw = url.strip()
    parts = urlsplit(raw)
    if not parts.username or parts.password is None or not parts.hostname:
        return raw, None, None
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    clean = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return clean, unquote(parts.username), unquote(parts.password)


async def ensure_stream(js: Any, *, name: str, subject: str, max_msgs: int) -> None:
    """Create the work queue, or update limits when it is already there."""
    config = api.StreamConfig(
        name=name,
        subjects=[subject],
        retention=api.RetentionPolicy.WORK_QUEUE,
        max_msgs=max(1, max_msgs),
        discard=api.DiscardPolicy.NEW,
        storage=api.StorageType.FILE,
    )
    try:
        await js.stream_info(name)
    except NotFoundError:
        await js.add_stream(config=config)
        return
    await js.update_stream(config=config)


def connect(
    url: str,
    *,
    stream: str,
    subject: str,
    durable: str,
    max_msgs: int,
    connect_timeout: float,
    request_timeout: float,
) -> JetStreamQueue:
    queue = JetStreamQueue(
        url,
        stream=stream,
        subject=subject,
        durable=durable,
        max_msgs=max_msgs,
        connect_timeout=connect_timeout,
        request_timeout=request_timeout,
    )
    queue.start()
    return queue
