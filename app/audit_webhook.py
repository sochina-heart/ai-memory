"""Outbound webhook for the activity audit journal.

Every recorded activity event is POSTed as a JSON envelope to an operator URL.
Delivery runs on a bounded background queue so a slow or dead receiver never
blocks a tool call or grows without limit; events that cannot be queued are
dropped and counted. The payload is the same scrubbed snapshot written to the
local JSONL journal: no memory text, queries, or secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from app.url_display import display_url

logger = logging.getLogger("ai-memory-mcp")

Sender = Callable[[urllib.request.Request, float], int]

_USER_AGENT = "ai-memory-audit-webhook/1"


def _urllib_send(request: urllib.request.Request, timeout: float) -> int:
    # nosemgrep
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read(1024)
        return int(response.status or 0)


class AuditWebhook:
    """Best-effort JSON webhook delivery from a single worker thread."""

    def __init__(
        self,
        url: str,
        *,
        secret: str = "",
        queue_size: int = 256,
        timeout: float = 5.0,
        max_attempts: int = 3,
        backoff: float = 1.0,
        sender: Sender | None = None,
    ) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"AI_MEMORY_AUDIT_WEBHOOK_URL must be an http(s) URL: {url!r}")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            logger.warning("audit webhook uses plain HTTP; use HTTPS off-host")
        self.url = url
        # Receiver URLs often carry a secret path, query, or userinfo; logs keep only scheme/host.
        self.display_url = display_url(url)
        self._secret = secret.encode("utf-8")
        self._timeout = max(0.1, float(timeout))
        self._max_attempts = max(1, int(max_attempts))
        self._backoff = max(0.0, float(backoff))
        self._sender = sender or _urllib_send
        self._queue: queue.Queue[tuple[bytes, dict[str, str]] | None] = queue.Queue(
            maxsize=max(1, int(queue_size))
        )
        self._lock = threading.Lock()
        self._dropped = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="ai-memory-audit-webhook", daemon=True
        )
        self._thread.start()

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def submit(self, event: Mapping[str, Any]) -> bool:
        """Queue one event. Never blocks; returns False when the queue stayed full."""
        envelope = {
            "type": "activity",
            "sent_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "event": dict(event),
        }
        body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": _USER_AGENT}
        if self._secret:
            signature = hmac.new(self._secret, body, hashlib.sha256).hexdigest()
            headers["X-AI-Memory-Signature"] = f"sha256={signature}"
        item = (body, headers)
        try:
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            pass
        # Drop the oldest queued event so the newest audit record still leaves.
        with self._lock:
            self._dropped += 1
        try:
            self._queue.get_nowait()
            self._queue.task_done()
        except queue.Empty:
            pass
        try:
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            with self._lock:
                self._dropped += 1
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until queued events are delivered or the timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return self._queue.unfinished_tasks == 0

    def close(self, timeout: float = 2.0) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._deliver(*item)
            finally:
                self._queue.task_done()

    def _deliver(self, body: bytes, headers: dict[str, str]) -> None:
        for attempt in range(1, self._max_attempts + 1):
            request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
            detail = ""
            try:
                status = int(self._sender(request, self._timeout))
            except urllib.error.HTTPError as error:
                status = int(error.code)
            except Exception as error:  # noqa: BLE001 - the receiver is an external system
                status = 0
                detail = f" error={type(error).__name__}"
            if 200 <= status < 300:
                return
            if 400 <= status < 500 and status not in {408, 429}:
                logger.warning(
                    "audit webhook rejected event status=%s url=%s", status, self.display_url
                )
                return
            if attempt >= self._max_attempts:
                logger.warning(
                    "audit webhook delivery failed status=%s attempts=%s url=%s%s",
                    status,
                    attempt,
                    self.display_url,
                    detail,
                )
                return
            delay = self._backoff * (2 ** (attempt - 1))
            if delay > 0 and self._stop.wait(delay):
                return


def open_webhook(url: str, *, secret: str = "") -> AuditWebhook | None:
    """Build the webhook from configuration; an empty URL leaves the feature off."""
    text = url.strip()
    if not text:
        return None
    return AuditWebhook(text, secret=secret.strip())
