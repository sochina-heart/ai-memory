import asyncio
from types import SimpleNamespace
from typing import Any

import nats.errors
import pytest
from nats.js.api import DiscardPolicy, RetentionPolicy, StorageType
from nats.js.errors import (
    FetchDisconnectedError,
    NotFoundError,
    ServiceUnavailableError,
)

from app.distill_nats import JetStreamQueue, client_auth, ensure_stream


class _JS:
    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.added = 0
        self.updated = 0
        self.config = None

    async def stream_info(self, name: str):
        del name
        if not self.exists:
            raise NotFoundError
        return None

    async def add_stream(self, config):
        self.added += 1
        self.config = config

    async def update_stream(self, config):
        self.updated += 1
        self.config = config


def test_client_auth_leaves_a_url_without_credentials_unchanged() -> None:
    assert client_auth("nats://127.0.0.1:4222") == ("nats://127.0.0.1:4222", None, None)
    assert client_auth(" nats://127.0.0.1:4222 ") == ("nats://127.0.0.1:4222", None, None)


def test_client_auth_strips_userinfo_and_decodes_the_password() -> None:
    url, user, password = client_auth("nats://ai-memory:p%40ss%3Aword@127.0.0.1:4222")

    assert url == "nats://127.0.0.1:4222"
    assert user == "ai-memory"
    assert password == "p@ss:word"


def test_client_auth_decodes_a_password_only_once() -> None:
    _, _, password = client_auth("nats://ai-memory:p%2540ss@127.0.0.1:4222")
    assert password == "p%40ss"


def test_client_auth_keeps_a_token_url_intact() -> None:
    raw = "nats://s3cret@127.0.0.1:4222"
    assert client_auth(raw) == (raw, None, None)


def test_queue_construction_strips_credentials_without_dialing() -> None:
    queue = JetStreamQueue(
        "nats://ai-memory:p%40ss%3Aword@127.0.0.1:4222",
        stream="ai-memory-distill",
        subject="ai-memory.distill",
        durable="ai-memory-distill",
        max_msgs=256,
        connect_timeout=2,
        request_timeout=30,
    )

    assert queue._url == "nats://127.0.0.1:4222"
    assert queue._user == "ai-memory"
    assert queue._password == "p@ss:word"
    assert queue._loop is None
    assert queue._thread is None


def test_queue_construction_normalizes_ipv6_and_clamps_the_limits() -> None:
    queue = JetStreamQueue(
        "nats://ai-memory:secret@[::1]:4222",
        stream="ai-memory-distill",
        subject="ai-memory.distill",
        durable="ai-memory-distill",
        max_msgs=0,
        connect_timeout=0,
        request_timeout=30,
    )

    assert queue._url == "nats://[::1]:4222"
    assert queue._max_msgs == 1
    assert queue._connect_timeout == 1


def _queue(**overrides: Any) -> JetStreamQueue:
    options: dict[str, Any] = {
        "stream": "ai-memory-distill",
        "subject": "ai-memory.distill",
        "durable": "ai-memory-distill",
        "max_msgs": 256,
        "connect_timeout": 2,
        "request_timeout": 30,
    }
    options.update(overrides)
    return JetStreamQueue("nats://127.0.0.1:4222", **options)


class _JS:
    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.added = 0
        self.updated = 0
        self.config = None
        self.published: list[tuple[str, bytes, dict[str, Any]]] = []
        self.publish_error: BaseException | None = None
        self.messages = 3

    async def stream_info(self, name: str):
        del name
        if not self.exists:
            raise NotFoundError
        return SimpleNamespace(state=SimpleNamespace(messages=self.messages))

    async def add_stream(self, config):
        self.added += 1
        self.config = config

    async def update_stream(self, config):
        self.updated += 1
        self.config = config

    async def publish(self, subject: str, payload: bytes, **kwargs: Any) -> None:
        self.published.append((subject, payload, kwargs))
        if self.publish_error is not None:
            raise self.publish_error


class _Message:
    def __init__(self, data: Any) -> None:
        self.data = data
        self.acked = 0

    async def ack(self) -> None:
        self.acked += 1


class _Sub:
    def __init__(self, batches: list[list[_Message]] | None = None) -> None:
        self.batches = batches or []
        self.timeouts: list[float] = []
        self.error: BaseException | None = None

    async def fetch(self, batch: int, timeout: float) -> list[_Message]:
        del batch
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        if not self.batches:
            return []
        return self.batches.pop(0)


def test_publish_passes_the_constructed_subject_and_stream() -> None:
    js = _JS(exists=True)
    queue = _queue()
    queue._js = js

    assert asyncio.run(queue._publish(b"global\nmem-1")) is True
    assert js.published == [
        (
            "ai-memory.distill",
            b"global\nmem-1",
            {"timeout": 30, "stream": "ai-memory-distill"},
        )
    ]


def test_publish_returns_false_only_on_service_unavailable() -> None:
    js = _JS(exists=True)
    queue = _queue()
    queue._js = js

    js.publish_error = ServiceUnavailableError()
    assert asyncio.run(queue._publish(b"global\nmem-1")) is False

    js.publish_error = RuntimeError("nats down")
    with pytest.raises(RuntimeError, match="nats down"):
        asyncio.run(queue._publish(b"global\nmem-2"))


def test_fetch_raises_on_disconnect_and_returns_none_on_timeout() -> None:
    sub = _Sub()
    queue = _queue()
    queue._sub = sub

    sub.error = FetchDisconnectedError()
    with pytest.raises(FetchDisconnectedError):
        asyncio.run(queue._fetch(1))

    sub.error = nats.errors.TimeoutError()
    assert asyncio.run(queue._fetch(1)) is None

    sub.error = None
    assert asyncio.run(queue._fetch(1)) is None


def test_fetch_acks_the_message_and_returns_its_bytes() -> None:
    message = _Message(b"global\nmem-1")
    queue = _queue()
    queue._sub = _Sub([[message]])

    assert asyncio.run(queue._fetch(1)) == b"global\nmem-1"
    assert message.acked == 1


def test_fetch_acks_but_drops_a_non_bytes_payload() -> None:
    message = _Message("not-bytes")
    queue = _queue()
    queue._sub = _Sub([[message]])

    assert asyncio.run(queue._fetch(1)) is None
    assert message.acked == 1


def test_depth_reads_the_stream_state() -> None:
    js = _JS(exists=True)
    js.messages = 3
    queue = _queue()
    queue._js = js

    assert asyncio.run(queue._depth()) == 3


def test_call_refuses_without_a_running_loop() -> None:
    queue = _queue()

    coro = queue._depth()
    try:
        with pytest.raises(RuntimeError, match="not connected"):
            queue._call(coro, 1)
    finally:
        coro.close()

    loop = asyncio.new_event_loop()
    try:
        coro = queue._depth()
        try:
            with pytest.raises(RuntimeError, match="not connected"):
                queue._call(coro, 1)
        finally:
            coro.close()
    finally:
        loop.close()


def test_fetch_caps_the_wait_at_nowait_plus_two_seconds() -> None:
    queue = _queue()
    caps: list[float] = []

    def record(coro: Any, timeout: float) -> None:
        caps.append(timeout)
        coro.close()

    queue._call = record  # type: ignore[method-assign]

    assert queue.fetch(0) is None
    assert queue.fetch(3) is None
    assert caps == [2.05, 5]


def test_ensure_stream_creates_a_missing_work_queue() -> None:
    js = _JS(exists=False)
    asyncio.run(
        ensure_stream(js, name="ai-memory-distill", subject="ai-memory.distill", max_msgs=256)
    )

    assert js.added == 1
    assert js.updated == 0
    assert js.config is not None
    assert js.config.retention == RetentionPolicy.WORK_QUEUE
    assert js.config.discard == DiscardPolicy.NEW
    assert js.config.max_msgs == 256
    assert js.config.subjects == ["ai-memory.distill"]
    assert js.config.storage == StorageType.FILE


def test_ensure_stream_updates_an_existing_stream() -> None:
    js = _JS(exists=True)
    asyncio.run(
        ensure_stream(js, name="ai-memory-distill", subject="ai-memory.distill", max_msgs=8)
    )

    assert js.added == 0
    assert js.updated == 1
    assert js.config is not None
    assert js.config.max_msgs == 8


def test_ensure_stream_rejects_a_non_positive_cap() -> None:
    js = _JS(exists=False)
    asyncio.run(
        ensure_stream(js, name="ai-memory-distill", subject="ai-memory.distill", max_msgs=0)
    )
    assert js.config is not None
    assert js.config.max_msgs == 1
