"""Tests for the outbound activity audit webhook."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import urllib.request
from datetime import UTC, datetime

import pytest

from app import ai_memory_runtime
from app.audit_webhook import AuditWebhook, open_webhook


class Recorder:
    def __init__(self, statuses: tuple[int, ...] = (200,)) -> None:
        self.calls: list[tuple[urllib.request.Request, float]] = []
        self.statuses = statuses
        self._lock = threading.Lock()

    def __call__(self, request: urllib.request.Request, timeout: float) -> int:
        with self._lock:
            self.calls.append((request, timeout))
            index = min(len(self.calls) - 1, len(self.statuses) - 1)
            return self.statuses[index]


def test_webhook_posts_envelope_and_hmac_signature() -> None:
    recorder = Recorder()
    hook = AuditWebhook(
        "https://hooks.example.test/audit",
        secret="s3cret",
        sender=recorder,
        backoff=0,
    )
    try:
        assert hook.submit({"tool": "memory_add", "ok": True, "detail": "已写入"}) is True
        assert hook.flush(2.0)
    finally:
        hook.close()

    assert len(recorder.calls) == 1
    request, timeout = recorder.calls[0]
    assert request.full_url == "https://hooks.example.test/audit"
    assert request.get_method() == "POST"
    assert timeout == 5.0
    headers = {key.lower(): value for key, value in request.header_items()}
    assert headers["content-type"] == "application/json"
    envelope = json.loads(request.data or b"{}")
    assert envelope["type"] == "activity"
    assert envelope["event"] == {"tool": "memory_add", "ok": True, "detail": "已写入"}
    expected = hmac.new(b"s3cret", request.data or b"", hashlib.sha256).hexdigest()
    assert headers["x-ai-memory-signature"] == f"sha256={expected}"


def test_webhook_retries_server_errors_and_stops_on_4xx() -> None:
    recorder = Recorder((503, 200))
    hook = AuditWebhook("http://127.0.0.1:9/hook", sender=recorder, backoff=0)
    try:
        hook.submit({"tool": "memory_search", "ok": True})
        assert hook.flush(2.0)
    finally:
        hook.close()
    assert len(recorder.calls) == 2

    rejected = Recorder((400,))
    hook = AuditWebhook(
        "https://hooks.example.test/audit",
        sender=rejected,
        backoff=0,
        max_attempts=3,
    )
    try:
        hook.submit({"tool": "memory_search", "ok": True})
        assert hook.flush(2.0)
    finally:
        hook.close()
    assert len(rejected.calls) == 1


def test_webhook_queue_cap_drops_oldest_and_counts_drops() -> None:
    started = threading.Event()
    release = threading.Event()
    seen: list[dict[str, object]] = []

    def blocking_sender(request: urllib.request.Request, timeout: float) -> int:
        del timeout
        seen.append(json.loads(request.data or b"{}"))
        if len(seen) == 1:
            started.set()
            release.wait(2.0)
        return 200

    hook = AuditWebhook(
        "https://hooks.example.test/audit",
        queue_size=1,
        sender=blocking_sender,
        backoff=0,
    )
    try:
        hook.submit({"tool": "first", "ok": True})
        assert started.wait(2.0)
        hook.submit({"tool": "second", "ok": True})
        hook.submit({"tool": "third", "ok": True})
        release.set()
        assert hook.flush(2.0)
    finally:
        hook.close()

    tools = [item["event"]["tool"] for item in seen]  # type: ignore[index]
    assert tools == ["first", "third"]
    assert hook.dropped == 1


def test_open_webhook_validates_url_and_disables_when_empty() -> None:
    assert open_webhook("") is None
    assert open_webhook("   ") is None
    with pytest.raises(ValueError, match="http"):
        open_webhook("ftp://hooks.example.test/audit")


def test_webhook_display_url_drops_userinfo_path_and_query() -> None:
    hook = AuditWebhook(
        "https://user:secret@hooks.example.test:8443/audit?token=hidden",
        sender=Recorder(),
    )
    try:
        assert hook.display_url == "https://hooks.example.test:8443"
    finally:
        hook.close()


def test_previous_token_deadline_default_iso_and_invalid() -> None:
    now = 1000.0
    assert ai_memory_runtime._previous_token_deadline("", now=now) == now + 24 * 3600
    moment = datetime(2026, 12, 20, tzinfo=UTC)
    assert ai_memory_runtime._previous_token_deadline("2026-12-20T00:00:00Z", now=now) == (
        moment.timestamp()
    )
    assert ai_memory_runtime._previous_token_deadline("2026-12-20T00:00:00", now=now) == (
        moment.timestamp()
    )
    assert ai_memory_runtime._previous_token_deadline("not-a-date", now=now) == 0.0
