"""ASGI guards for the public MCP endpoint.

Kept separate from the ai-memory service so authentication and request-size limits
can be unit-tested without provider credentials or a vector database.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

logger = logging.getLogger("ai-memory-mcp")

Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _headers(scope: Scope) -> dict[bytes, bytes]:
    return {key.lower(): value for key, value in scope.get("headers", [])}


def _client_ip(scope: Scope) -> str:
    client = scope.get("client")
    if isinstance(client, (list, tuple)) and client:
        return str(client[0])
    return "unknown"


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_ip_networks(value: str | Sequence[str], *, setting: str) -> tuple[IPNetwork, ...]:
    """Parse a comma-separated allow/deny list. Bad entries raise; silent gaps are worse."""
    raw_items = value.split(",") if isinstance(value, str) else list(value)
    networks: list[IPNetwork] = []
    for item in raw_items:
        text = str(item).strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            raise ValueError(f"{setting}: invalid IP or CIDR {text!r}") from None
    return tuple(networks)


class IPFilterMiddleware:
    """Allow/deny HTTP clients by peer address. The deny list wins over the allow list.

    The peer address is the TCP connection address. X-Forwarded-For is deliberately
    ignored: behind a reverse proxy every request arrives from the proxy, so address
    filtering belongs in the proxy access rules instead.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow: str | Sequence[str] = "",
        deny: str | Sequence[str] = "",
    ) -> None:
        self.app = app
        self.allow = parse_ip_networks(allow, setting="AI_MEMORY_IP_ALLOWLIST")
        self.deny = parse_ip_networks(deny, setting="AI_MEMORY_IP_DENYLIST")

    def replace(self, allow: str | Sequence[str] = "", deny: str | Sequence[str] = "") -> None:
        """Swap the lists in place. A bad entry leaves the previous lists unchanged."""
        allow_nets = parse_ip_networks(allow, setting="AI_MEMORY_IP_ALLOWLIST")
        deny_nets = parse_ip_networks(deny, setting="AI_MEMORY_IP_DENYLIST")
        self.allow = allow_nets
        self.deny = deny_nets

    def blocked_reason(self, ip: str) -> str | None:
        address = _parse_ip(ip)
        if address is None:
            # An unknown peer can never satisfy an allow list; a deny list cannot match it.
            return "ip_not_allowed" if self.allow else None
        if any(address in network for network in self.deny):
            return "ip_denied"
        # Loopback stays reachable so a bad allow list can still be fixed on this machine.
        # An explicit deny entry still blocks it.
        if address.is_loopback:
            return None
        if self.allow and not any(address in network for network in self.allow):
            return "ip_not_allowed"
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        ip = _client_ip(scope)
        reason = self.blocked_reason(ip)
        if reason is not None:
            log_reject(403, ip, _path(scope), reason)
            await _json_response(send, 403, b'{"error":"forbidden"}')
            return
        await self.app(scope, receive, send)


def _path(scope: Scope) -> str:
    """Request path for log lines. Query strings are dropped."""
    return str(scope.get("path") or "/")[:200]


# A rejected request is one line, but at most one line per second: a token spray
# must not turn into a log flood. `suppressed` carries the count that was skipped.
_REJECT_LOG_WINDOW_S = 1.0
_reject_log: dict[str, Any] = {"at": 0.0, "muted": 0}


def log_reject(status: int, ip: str, path: str, reason: str) -> None:
    """Record a rejected request, rate-limited to one line per second."""
    now = time.monotonic()
    if now - _reject_log["at"] < _REJECT_LOG_WINDOW_S:
        _reject_log["muted"] = int(_reject_log["muted"]) + 1
        return
    muted = int(_reject_log["muted"])
    _reject_log["at"] = now
    _reject_log["muted"] = 0
    logger.warning(
        "auth rejected code=%s ip=%s path=%s reason=%s suppressed=%s",
        status,
        ip,
        path,
        reason,
        muted,
    )


async def _json_response(
    send: Send,
    status: int,
    body: bytes,
    extra_headers: tuple[tuple[bytes, bytes], ...] = (),
) -> None:
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        # Error paths may leave part of the request body unread; do not reuse
        # the connection for another request.
        (b"connection", b"close"),
        *extra_headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class _TokenBucket:
    """In-memory token bucket with a hard size cap and idle eviction.

    Eviction walks the whole table, so it is amortised: one sweep every
    `SWEEP_EVERY` calls, and immediately whenever the cap is exceeded. Scanning on
    every request cost ~240µs at the 4096-key cap, which is real CPU on the hot path.
    """

    SWEEP_EVERY = 64

    def __init__(self, *, rate: float, capacity: float, max_keys: int = 4096) -> None:
        self.rate = max(0.1, float(rate))
        self.capacity = max(1.0, float(capacity))
        self.max_keys = max(16, int(max_keys))
        self._buckets: dict[str, tuple[float, float]] = {}
        self._since_sweep = 0

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        tokens, touched = self._buckets.get(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - touched) * self.rate)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            self._sweep(now)
            return False
        tokens -= 1.0
        if tokens >= self.capacity - 1e-9:
            self._buckets.pop(key, None)
        else:
            self._buckets[key] = (tokens, now)
        self._sweep(now)
        return True

    def _sweep(self, now: float) -> None:
        self._since_sweep += 1
        if self._since_sweep < self.SWEEP_EVERY and len(self._buckets) <= self.max_keys:
            return
        self._since_sweep = 0
        # Drop buckets that have fully refilled and been idle for one capacity window.
        idle_after = self.capacity / self.rate
        for key, (tokens, touched) in list(self._buckets.items()):
            if tokens >= self.capacity - 1e-9 and (now - touched) >= idle_after:
                self._buckets.pop(key, None)
        # Still over the cap (many live keys): drop the oldest insertions, O(1) each.
        while len(self._buckets) > self.max_keys:
            self._buckets.pop(next(iter(self._buckets)), None)


def _bearer_credential(scope: Scope) -> tuple[bytes, bytes]:
    supplied = _headers(scope).get(b"authorization", b"")
    scheme, _, credential = supplied.partition(b" ")
    return scheme.lower(), credential.strip()


class BearerTokens:
    """Current bearer token plus an optional previous token for rotation.

    The previous token is accepted until `previous_until` (epoch seconds). Passing
    None leaves it open; callers that configure rotation should always set a deadline.
    """

    def __init__(
        self,
        token: str,
        previous: str = "",
        previous_until: float | None = None,
        *,
        clock: Callable[[], float] = time.time,
        resolver: Callable[[bytes], bool] | None = None,
        on_admin: Callable[[], None] | None = None,
        on_clear: Callable[[], None] | None = None,
    ) -> None:
        self._current = token.encode("utf-8")
        self._previous = previous.encode("utf-8") if previous else b""
        self._until = previous_until
        self._clock = clock
        self._resolver = resolver
        self._on_admin = on_admin
        self._on_clear = on_clear
        self._lock = threading.Lock()

    def replace(
        self,
        token: str,
        previous: str = "",
        previous_until: float | None = None,
    ) -> None:
        """Point every gate that shares this object at the tokens just saved."""
        current = token.encode("utf-8")
        previous_bytes = previous.encode("utf-8") if previous else b""
        with self._lock:
            self._current = current
            self._previous = previous_bytes
            self._until = previous_until

    def _snapshot(self) -> tuple[bytes, bytes, float | None]:
        with self._lock:
            return self._current, self._previous, self._until

    @property
    def enabled(self) -> bool:
        current, _, _ = self._snapshot()
        return bool(current)

    def classify(self, credential: bytes) -> str:
        """Return `current`, `previous`, `expired`, or `bad` for a bearer credential."""
        current, previous, until = self._snapshot()
        if credential and hmac.compare_digest(credential, current):
            return "current"
        if credential and previous and hmac.compare_digest(credential, previous):
            if until is None or self._clock() < until:
                return "previous"
            return "expired"
        return "bad"

    def check(self, scope: Scope) -> str:
        """Auth outcome for a request: `ok`, `ok_previous`, `missing_bearer`, or a 401 reason."""
        if not self._current:
            self._grant_admin()
            return "ok"
        scheme, credential = _bearer_credential(scope)
        if scheme != b"bearer" or not credential:
            self._grant_clear()
            return "missing_bearer" if scheme != b"bearer" else "bad_token"
        result = self.classify(credential)
        if result == "current":
            self._grant_admin()
            return "ok"
        if result == "previous":
            self._grant_admin()
            return "ok_previous"
        if result == "expired":
            self._grant_clear()
            return "previous_token_expired"
        if credential and self._resolver is not None and self._resolver(credential):
            return "ok_scoped"
        self._grant_clear()
        return "bad_token"

    def _grant_admin(self) -> None:
        if self._on_admin is not None:
            self._on_admin()

    def _grant_clear(self) -> None:
        if self._on_clear is not None:
            self._on_clear()

    def accepted(self, scope: Scope) -> bool:
        return self.check(scope) in {"ok", "ok_previous", "ok_scoped"}


class BearerAuthMiddleware:
    """Shared bearer-token gate for the HTTP MCP endpoint.

    Failed authentications are rate-limited by client IP so a spray of random
    tokens cannot cheaply hammer the service. During token rotation the previous
    token is accepted until its grace deadline and rejected afterwards.
    """

    def __init__(
        self,
        app: ASGIApp,
        token: str,
        *,
        previous_token: str = "",
        previous_until: float | None = None,
        fail_rate: float = 5.0,
        fail_burst: float = 20.0,
        clock: Callable[[], float] = time.time,
        resolver: Callable[[bytes], bool] | None = None,
        on_admin: Callable[[], None] | None = None,
        on_clear: Callable[[], None] | None = None,
    ) -> None:
        if not token:
            raise ValueError("BearerAuthMiddleware requires a non-empty token")
        self.app = app
        self._tokens = BearerTokens(
            token,
            previous_token,
            previous_until,
            clock=clock,
            resolver=resolver,
            on_admin=on_admin,
            on_clear=on_clear,
        )
        self._fail_bucket = _TokenBucket(rate=fail_rate, capacity=fail_burst)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        outcome = self._tokens.check(scope)
        if outcome not in {"ok", "ok_previous", "ok_scoped"}:
            ip = _client_ip(scope)
            if not self._fail_bucket.allow(f"ip:{ip}"):
                log_reject(429, ip, _path(scope), "rate_limited")
                await _json_response(
                    send,
                    429,
                    b'{"error":"rate limit exceeded"}',
                    ((b"retry-after", b"1"),),
                )
                return
            log_reject(401, ip, _path(scope), outcome)
            await _json_response(
                send,
                401,
                b'{"error":"unauthorized"}',
                ((b"www-authenticate", b'Bearer realm="ai-memory"'),),
            )
            return
        await self.app(scope, receive, send)


class TokenBucketRateLimitMiddleware:
    """Rate-limit authenticated traffic (or all traffic when auth is disabled).

    When `auth_token` is set, only the real bearer shares one bucket; forged
    Authorization headers are keyed by IP so random tokens cannot mint buckets.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate: float,
        capacity: float,
        auth_token: str | None = None,
        previous_token: str | None = None,
        previous_until: float | None = None,
        max_keys: int = 4096,
        clock: Callable[[], float] = time.time,
        resolver: Callable[[bytes], bool] | None = None,
        on_admin: Callable[[], None] | None = None,
        on_clear: Callable[[], None] | None = None,
    ) -> None:
        self.app = app
        self._tokens = (
            BearerTokens(
                auth_token,
                previous_token or "",
                previous_until,
                clock=clock,
                resolver=resolver,
                on_admin=on_admin,
                on_clear=on_clear,
            )
            if auth_token
            else None
        )
        self._bucket = _TokenBucket(rate=rate, capacity=capacity, max_keys=max_keys)

    @property
    def _buckets(self) -> dict[str, tuple[float, float]]:
        return self._bucket._buckets

    def permit(self, scope: Scope) -> bool:
        """Same bucket as the middleware, for routes served outside this wrapper."""
        return self._bucket.allow(self._key(scope))

    def _key(self, scope: Scope) -> str:
        if self._tokens is not None and self._tokens.accepted(scope):
            return "bearer:authenticated"
        return f"ip:{_client_ip(scope)}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if not self._bucket.allow(self._key(scope)):
            log_reject(429, _client_ip(scope), _path(scope), "rate_limited")
            await _json_response(
                send,
                429,
                b'{"error":"rate limit exceeded"}',
                ((b"retry-after", b"1"),),
            )
            return
        await self.app(scope, receive, send)


class BodySizeLimitMiddleware:
    """Reject oversized bodies before the framework buffers them.

    The declared Content-Length is checked up front, then the body is drained
    into a bounded buffer. This catches chunked requests that omit the header
    and returns a deterministic 413 without relying on exception propagation
    through the wrapped app. MCP JSON-RPC bodies are small, so buffering at most
    `max_bytes` is cheaper than letting an unbounded body reach the framework.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        declared = _headers(scope).get(b"content-length")
        if declared is not None:
            try:
                declared_size = int(declared)
            except ValueError:
                await _json_response(send, 400, b'{"error":"invalid content-length"}')
                return
            if declared_size > self.max_bytes:
                await _json_response(send, 413, b'{"error":"request body too large"}')
                return

        buffered = bytearray()
        disconnected = False
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
                break
            buffered.extend(message.get("body") or b"")
            if len(buffered) > self.max_bytes:
                await _json_response(send, 413, b'{"error":"request body too large"}')
                return
            if not message.get("more_body"):
                break

        payload = bytes(buffered)
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if disconnected:
                return {"type": "http.disconnect"}
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": payload, "more_body": False}
            # Do not fabricate a disconnect: streamable HTTP transports keep a
            # receive task open to detect real client disconnects. Forward to
            # the real channel and let the ASGI server block until the client leaves.
            return await receive()

        await self.app(scope, replay, send)
