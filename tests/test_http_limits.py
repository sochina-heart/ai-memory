import asyncio
from collections.abc import Sequence
from typing import Any

from app.http_limits import (
    BearerAuthMiddleware,
    BodySizeLimitMiddleware,
    IPFilterMiddleware,
    TokenBucketRateLimitMiddleware,
    parse_ip_networks,
)

Scope = dict[str, Any]
Message = dict[str, Any]


class EchoApp:
    """Minimal ASGI app that consumes the request body and records calls."""

    def __init__(self) -> None:
        self.called = False
        self.body = b""

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        self.called = True
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            self.body += message.get("body") or b""
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def run(app: Any, scope: Scope, chunks: Sequence[bytes]) -> list[Message]:
    pending = list(chunks)
    sent: list[Message] = []

    async def receive() -> Message:
        if pending:
            chunk = pending.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def status_of(messages: Sequence[Message]) -> int:
    return next(
        message["status"] for message in messages if message["type"] == "http.response.start"
    )


def test_auth_rejects_missing_token_without_calling_app() -> None:
    inner = EchoApp()
    messages = run(BearerAuthMiddleware(inner, "s3cret"), http_scope(), [b"{}"])

    assert status_of(messages) == 401
    assert not inner.called
    headers = dict(messages[0]["headers"])
    assert headers[b"www-authenticate"] == b'Bearer realm="ai-memory"'
    assert headers[b"connection"] == b"close"


def test_auth_rejects_wrong_scheme_or_token() -> None:
    inner = EchoApp()
    app = BearerAuthMiddleware(inner, "s3cret")

    assert status_of(run(app, http_scope([(b"authorization", b"Basic s3cret")]), [b"{}"])) == 401
    assert status_of(run(app, http_scope([(b"authorization", b"Bearer nope")]), [b"{}"])) == 401
    assert not inner.called


def test_auth_accepts_case_insensitive_scheme_and_forwards_body() -> None:
    inner = EchoApp()
    app = BearerAuthMiddleware(inner, "s3cret")

    messages = run(app, http_scope([(b"authorization", b"bearer s3cret")]), [b'{"a":1}'])

    assert status_of(messages) == 200
    assert inner.called
    assert inner.body == b'{"a":1}'


def test_body_limit_rejects_declared_oversize_before_app_runs() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(inner, 1024)
    scope = http_scope([(b"content-length", b"2048")])

    messages = run(app, scope, [b"x" * 2048])

    assert status_of(messages) == 413
    assert not inner.called


def test_body_limit_rejects_invalid_content_length() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(inner, 1024)
    scope = http_scope([(b"content-length", b"not-a-number")])

    messages = run(app, scope, [])

    assert status_of(messages) == 400
    assert not inner.called


def test_body_limit_counts_streamed_bodies_without_content_length() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(inner, 1000)
    chunks = [b"a" * 600, b"b" * 600]

    messages = run(app, http_scope(), chunks)

    assert status_of(messages) == 413
    assert not inner.called


def test_body_limit_ignores_a_lying_content_length() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(inner, 1000)
    scope = http_scope([(b"content-length", b"10")])

    messages = run(app, scope, [b"a" * 600, b"b" * 600])

    assert status_of(messages) == 413
    assert not inner.called


def test_body_limit_allows_bodies_at_or_under_the_cap() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(inner, 1000)

    messages = run(app, http_scope(), [b"a" * 400, b"b" * 600])

    assert status_of(messages) == 200
    assert inner.body == b"a" * 400 + b"b" * 600


def test_auth_wraps_body_limit_so_unauthenticated_requests_get_401_first() -> None:
    inner = EchoApp()
    app = BearerAuthMiddleware(BodySizeLimitMiddleware(inner, 1000), "s3cret")
    scope = http_scope([(b"content-length", b"5000")])

    assert status_of(run(app, scope, [b"x" * 5000])) == 401
    assert not inner.called


def test_body_limit_forwards_receive_after_buffered_body() -> None:
    calls = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": b"{}", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    class DoubleReadApp:
        async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
            await receive()
            second = await receive()
            assert second["type"] == "http.disconnect"
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    asyncio.run(BodySizeLimitMiddleware(DoubleReadApp(), 1024)(http_scope(), receive, send))

    assert calls == 2
    assert status_of(sent) == 200


def test_non_http_scopes_pass_through() -> None:
    inner = EchoApp()
    app = BodySizeLimitMiddleware(BearerAuthMiddleware(inner, "s3cret"), 1000)
    messages = run(app, {"type": "lifespan"}, [])

    assert status_of(messages) == 200
    assert inner.called


def test_rate_limit_rejects_after_burst() -> None:
    inner = EchoApp()
    app = TokenBucketRateLimitMiddleware(inner, rate=1.0, capacity=2.0)
    scope = http_scope([(b"authorization", b"Bearer tok")], client=("10.0.0.1", 1234))

    assert status_of(run(app, scope, [b"{}"])) == 200
    assert status_of(run(app, scope, [b"{}"])) == 200
    assert status_of(run(app, scope, [b"{}"])) == 429
    assert inner.called


def test_rate_limit_random_tokens_share_ip_bucket_not_mint_keys() -> None:
    inner = EchoApp()
    app = TokenBucketRateLimitMiddleware(
        inner, rate=100.0, capacity=50.0, auth_token="s3cret", max_keys=64
    )
    for index in range(20):
        scope = http_scope(
            [(b"authorization", f"Bearer forged-{index}".encode())],
            client=("203.0.113.9", 443),
        )
        assert status_of(run(app, scope, [b"{}"])) == 200
    assert list(app._buckets) == ["ip:203.0.113.9"]

    ok_scope = http_scope(
        [(b"authorization", b"Bearer s3cret")],
        client=("203.0.113.9", 443),
    )
    assert status_of(run(app, ok_scope, [b"{}"])) == 200
    assert "bearer:authenticated" in app._buckets


def test_bucket_hard_cap_survives_many_distinct_keys() -> None:
    """Eviction is amortised, but the cap still holds on every call."""
    app = TokenBucketRateLimitMiddleware(EchoApp(), rate=1000.0, capacity=1000.0, max_keys=32)
    for index in range(500):
        scope = http_scope([], client=(f"10.0.{index // 250}.{index % 250}", 443))
        assert status_of(run(app, scope, [b"{}"])) == 200
    assert len(app._buckets) <= 32


def test_auth_then_rate_limit_rejects_forged_tokens_before_inner_limit() -> None:
    inner = EchoApp()
    limited = TokenBucketRateLimitMiddleware(inner, rate=1.0, capacity=2.0, auth_token="s3cret")
    app = BearerAuthMiddleware(limited, "s3cret", fail_rate=100.0, fail_burst=50.0)
    for index in range(5):
        scope = http_scope(
            [(b"authorization", f"Bearer nope-{index}".encode())],
            client=("198.51.100.7", 80),
        )
        assert status_of(run(app, scope, [b"{}"])) == 401
    assert limited._buckets == {}
    assert not inner.called


def http_scope(
    headers: Sequence[tuple[bytes, bytes]] = (),
    *,
    client: tuple[str, int] | None = None,
) -> Scope:
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(key.lower(), value) for key, value in headers],
    }
    if client is not None:
        scope["client"] = client
    return scope


def test_ip_filter_allows_listed_networks_and_blocks_others() -> None:
    inner = EchoApp()
    app = IPFilterMiddleware(inner, allow="10.0.0.0/8, 192.168.1.5")

    allowed = run(app, http_scope(client=("10.1.2.3", 1234)), [b"{}"])
    assert status_of(allowed) == 200
    assert inner.called

    inner.called = False
    blocked = run(app, http_scope(client=("203.0.113.9", 1234)), [b"{}"])
    assert status_of(blocked) == 403
    assert not inner.called
    headers = dict(blocked[0]["headers"])
    assert headers[b"content-type"] == b"application/json"
    assert headers[b"connection"] == b"close"


def test_ip_filter_deny_wins_over_allow_and_deny_only_allows_the_rest() -> None:
    inner = EchoApp()
    app = IPFilterMiddleware(inner, allow="10.0.0.0/8", deny="10.0.0.7/32")

    assert status_of(run(app, http_scope(client=("10.0.0.7", 1)), [b"{}"])) == 403
    assert status_of(run(app, http_scope(client=("10.0.0.8", 1)), [b"{}"])) == 200

    deny_only = IPFilterMiddleware(EchoApp(), deny="192.0.2.0/24")
    assert status_of(run(deny_only, http_scope(client=("192.0.2.5", 1)), [b"{}"])) == 403
    assert status_of(run(deny_only, http_scope(client=("198.51.100.5", 1)), [b"{}"])) == 200


def test_ip_filter_handles_ipv6_and_mapped_ipv4_and_unknown_peers() -> None:
    inner = EchoApp()
    v6 = IPFilterMiddleware(inner, allow="2001:db8::/32")
    assert status_of(run(v6, http_scope(client=("2001:db8::1", 1)), [b"{}"])) == 200
    assert status_of(run(v6, http_scope(client=("2001:db9::1", 1)), [b"{}"])) == 403

    v4 = IPFilterMiddleware(EchoApp(), allow="10.0.0.0/8")
    assert status_of(run(v4, http_scope(client=("::ffff:10.0.0.5", 1)), [b"{}"])) == 200
    assert status_of(run(v4, http_scope(client=("unknown", 1)), [b"{}"])) == 403
    # Without an allow list an unknown peer is still not matched by a deny list.
    deny = IPFilterMiddleware(EchoApp(), deny="10.0.0.0/8")
    assert status_of(run(deny, http_scope(client=("unknown", 1)), [b"{}"])) == 200


def test_ip_filter_non_http_scope_passes_and_bad_cidr_raises() -> None:
    inner = EchoApp()
    app = IPFilterMiddleware(inner, allow="10.0.0.0/8")
    assert status_of(run(app, {"type": "lifespan"}, [])) == 200
    assert inner.called

    try:
        parse_ip_networks("10.0.0.0/8, not-an-ip", setting="AI_MEMORY_IP_ALLOWLIST")
    except ValueError as error:
        assert "AI_MEMORY_IP_ALLOWLIST" in str(error)
    else:  # pragma: no cover
        raise AssertionError("bad CIDR must fail startup validation")


def test_auth_accepts_previous_token_until_deadline_then_rejects() -> None:
    clock = [1000.0]
    inner = EchoApp()
    app = BearerAuthMiddleware(
        inner,
        "new",
        previous_token="old",
        previous_until=2000.0,
        clock=lambda: clock[0],
    )

    old_scope = http_scope([(b"authorization", b"Bearer old")])
    assert status_of(run(app, old_scope, [b"{}"])) == 200
    assert status_of(run(app, http_scope([(b"authorization", b"Bearer new")]), [b"{}"])) == 200
    clock[0] = 2000.0
    assert status_of(run(app, old_scope, [b"{}"])) == 401
    assert status_of(run(app, http_scope([(b"authorization", b"Bearer bad")]), [b"{}"])) == 401


def test_auth_previous_token_rejected_when_no_deadline_is_none() -> None:
    inner = EchoApp()
    app = BearerAuthMiddleware(inner, "new", previous_token="old", previous_until=None)
    assert status_of(run(app, http_scope([(b"authorization", b"Bearer old")]), [b"{}"])) == 200


def test_rate_limit_treats_active_previous_token_as_authenticated() -> None:
    clock = [1000.0]
    app = TokenBucketRateLimitMiddleware(
        EchoApp(),
        rate=100.0,
        capacity=50.0,
        auth_token="new",
        previous_token="old",
        previous_until=2000.0,
        clock=lambda: clock[0],
    )
    old_scope = http_scope([(b"authorization", b"Bearer old")], client=("203.0.113.9", 443))
    run(app, old_scope, [b"{}"])
    assert "bearer:authenticated" in app._buckets
    assert "ip:203.0.113.9" not in app._buckets

    clock[0] = 2000.0
    run(app, old_scope, [b"{}"])
    assert "ip:203.0.113.9" in app._buckets
