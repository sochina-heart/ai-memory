"""客户端节点上报与管理员只读清单。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import access_tokens, client_nodes, dashboard
from app.activity import ActivityLog, ActivitySite

NODE_ID = "linux-11111111-2222-3333-4444-555555555555"
NODE_ID_2 = "win-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_UNSET = object()


@pytest.fixture(autouse=True)
def clear_grants() -> Iterator[None]:
    access_tokens.clear_grant()
    yield
    access_tokens.clear_grant()


class _EchoApp:
    def __init__(self) -> None:
        self.called = False
        self.scope: dict[str, Any] | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        del receive
        self.called = True
        self.scope = scope
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})


def _run_middleware(
    app: client_nodes.NodeReportMiddleware,
    *,
    method: str = "POST",
    path: str = "/mcp",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "client": ("127.0.0.1", 1),
    }
    asyncio.run(app(scope, receive, send))
    return sent


def _listing(
    query: dict[str, str] | None = None,
    *,
    now: datetime | None = None,
    latest: Any = _UNSET,
) -> tuple[int, dict[str, Any]]:
    if latest is _UNSET:
        return client_nodes.handle_listing(query or {}, now=now)
    return client_nodes.handle_listing(query or {}, now=now, latest_version_value=latest)


def test_report_creates_node_and_repeat_updates_same_row() -> None:
    first = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    second = datetime(2026, 12, 1, 8, 5, tzinfo=UTC)
    assert client_nodes.report(NODE_ID, "2026.12.01.1", now=first) is True
    assert client_nodes.report(NODE_ID, "2027.01.01.1", now=second) is True

    status, payload = _listing(latest="2027.01.01.1", now=second)

    assert status == 200
    assert payload["latest_version"] == "2027.01.01.1"
    assert payload["expire_days"] == client_nodes.EXPIRE_DAYS
    assert len(payload["nodes"]) == 1
    node = payload["nodes"][0]
    assert node["node_id"] == NODE_ID
    assert node["cli_version"] == "2027.01.01.1"
    assert node["latest_version"] == "2027.01.01.1"
    assert node["outdated"] is False
    assert node["last_seen_at"] == audit_stamp(second)
    assert node["expired"] is False
    assert node["online"] is True


def audit_stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


@pytest.mark.parametrize(
    ("node", "version"),
    [
        (None, "2027.01.01.1"),
        ("", "2027.01.01.1"),
        ("bad node", "2027.01.01.1"),
        ("a" * 65, "2027.01.01.1"),
        (NODE_ID, None),
        (NODE_ID, ""),
        (NODE_ID, "2027.1.1"),
        (NODE_ID, "2027.01.01.1x"),
        (NODE_ID, "2027/01/01/1"),
        (NODE_ID, "2027.01.01.123456789012345678901234567890"),
    ],
)
def test_invalid_node_or_version_is_dropped(node: Any, version: Any) -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    assert client_nodes.report(NODE_ID_2, "2027.01.01.1", now=now) is True
    assert client_nodes.report(node, version, now=now + timedelta(minutes=1)) is False

    status, payload = _listing(latest="2027.01.01.1", now=now)

    assert status == 200
    assert [item["node_id"] for item in payload["nodes"]] == [NODE_ID_2]


def test_outdated_compares_client_version_with_latest() -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    client_nodes.report("node-old", "2026.12.31.1", now=now)
    client_nodes.report("node-same", "2027.01.01.2", now=now)
    client_nodes.report("node-new", "2027.01.01.10", now=now)

    status, payload = _listing(latest="2027.01.01.2", now=now)

    assert status == 200
    by_id = {item["node_id"]: item for item in payload["nodes"]}
    assert by_id["node-old"]["outdated"] is True
    assert by_id["node-same"]["outdated"] is False
    assert by_id["node-new"]["outdated"] is False


def test_missing_latest_version_keeps_fields_and_marks_unknown() -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    client_nodes.report(NODE_ID, "2027.01.01.1", now=now)

    status, payload = _listing(latest=None, now=now)

    assert status == 200
    assert payload["latest_version"] is None
    node = payload["nodes"][0]
    assert node["node_id"] == NODE_ID
    assert node["cli_version"] == "2027.01.01.1"
    assert node["last_seen_at"] == audit_stamp(now)
    assert node["latest_version"] is None
    assert node["outdated"] is None


def test_latest_version_comes_from_bootstrap_and_failure_is_unknown(monkeypatch) -> None:
    from app import cli_bootstrap

    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    client_nodes.report(NODE_ID, "2027.01.01.1", now=now)
    monkeypatch.setattr(
        cli_bootstrap,
        "memory_cli_bootstrap",
        lambda include_body=False: {"ok": True, "version": "2027.01.02.1"},
    )
    status, payload = _listing(now=now)
    assert status == 200
    assert payload["latest_version"] == "2027.01.02.1"
    assert payload["nodes"][0]["outdated"] is True

    monkeypatch.setattr(
        cli_bootstrap,
        "memory_cli_bootstrap",
        lambda include_body=False: {"ok": False, "error": "missing"},
    )
    status, payload = _listing(now=now)
    assert status == 200
    assert payload["latest_version"] is None
    assert payload["nodes"][0]["outdated"] is None


def test_node_expires_after_seven_days_but_stays_in_list() -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    client_nodes.report("node-old", "2027.01.01.1", now=now - timedelta(days=8))
    client_nodes.report("node-online", "2027.01.01.1", now=now - timedelta(days=1))

    status, payload = _listing(latest="2027.01.01.1", now=now)
    assert status == 200
    by_id = {item["node_id"]: item for item in payload["nodes"]}
    assert set(by_id) == {"node-old", "node-online"}
    assert by_id["node-old"]["expired"] is True
    assert by_id["node-old"]["online"] is False
    assert by_id["node-online"]["expired"] is False
    assert by_id["node-online"]["online"] is True

    _, expired = _listing({"expired": "yes"}, latest="2027.01.01.1", now=now)
    assert [item["node_id"] for item in expired["nodes"]] == ["node-old"]
    _, online = _listing({"expired": "no"}, latest="2027.01.01.1", now=now)
    assert [item["node_id"] for item in online["nodes"]] == ["node-online"]


def test_filters_paging_and_query_validation() -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    for index in range(12):
        version = "2026.12.01.1" if index % 2 == 0 else "2027.01.01.1"
        client_nodes.report(f"node-{index:02d}", version, now=now - timedelta(minutes=index))

    status, payload = _listing(latest="2027.01.01.1", now=now)
    assert status == 200
    assert payload["pagination"] == {
        "page": 1,
        "page_size": 10,
        "total": 12,
        "total_pages": 2,
        "has_prev": False,
        "has_next": True,
    }
    assert len(payload["nodes"]) == 10
    assert payload["nodes"][0]["node_id"] == "node-00"

    status, second = _listing({"page": "2"}, latest="2027.01.01.1", now=now)
    assert status == 200
    assert [item["node_id"] for item in second["nodes"]] == ["node-10", "node-11"]

    status, filtered = _listing(
        {"node": "NODE-0", "outdated": "yes", "page_size": "20"},
        latest="2027.01.01.1",
        now=now,
    )
    assert status == 200
    assert {item["node_id"] for item in filtered["nodes"]} == {
        "node-00",
        "node-02",
        "node-04",
        "node-06",
        "node-08",
    }
    assert filtered["pagination"]["total"] == 5

    status, newest = _listing(
        {"outdated": "no", "page_size": "20"},
        latest="2027.01.01.1",
        now=now,
    )
    assert status == 200
    assert {item["node_id"] for item in newest["nodes"]} == {
        "node-01",
        "node-03",
        "node-05",
        "node-07",
        "node-09",
        "node-11",
    }

    for query in (
        {"page": "0"},
        {"page": "x"},
        {"page_size": "201"},
        {"outdated": "maybe"},
        {"expired": "1"},
        {"node": "a" * 65},
    ):
        status, bad = _listing(query, latest="2027.01.01.1", now=now)
        assert status == 400, query
        assert bad == {"ok": False, "error": bad["error"]}


def test_dashboard_route_is_admin_only_and_http_rejects_other_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    client_nodes.report(NODE_ID, "2027.01.01.1", now=now)
    read = access_tokens.memory_token_create(role="read", scope="all")
    write = access_tokens.memory_token_create(role="write", scope="all")
    assert read["ok"] is True and write["ok"] is True
    access_tokens.clear_grant()
    monkeypatch.setattr(client_nodes, "latest_version", lambda: "2027.01.01.1")

    journal = ActivityLog(tmp_path, enabled=False)
    assert dashboard.methods_for("/dashboard/client-nodes") == "GET, OPTIONS"
    for role, created in (("read", read), ("write", write)):
        assert access_tokens.accept_credential(created["token"].encode("utf-8")) is True
        status, payload = dashboard.handle(
            "GET", "/dashboard/client-nodes", {}, None, journal=journal
        )
        assert status == 403 and payload["error"] == "forbidden", role
        access_tokens.clear_grant()

    access_tokens.adopt_admin()
    status, payload = dashboard.handle("GET", "/dashboard/client-nodes", {}, None, journal=journal)
    assert status == 200 and payload["ok"] is True
    assert payload["nodes"][0]["node_id"] == NODE_ID
    access_tokens.clear_grant()

    app = ActivitySite(
        _EchoApp(),
        journal,
        token="admin-token",
        resolver=access_tokens.accept_credential,
        on_admin=access_tokens.adopt_admin,
        on_clear=access_tokens.clear_grant,
    )
    assert _http_status(app, "/dashboard/client-nodes", None) == 401
    assert _http_status(app, "/dashboard/client-nodes", read["token"]) == 403
    assert _http_status(app, "/dashboard/client-nodes", write["token"]) == 403
    status, body = _http_get(app, "/dashboard/client-nodes", "admin-token")
    assert status == 200
    payload = json.loads(body)
    assert payload["ok"] is True
    assert payload["nodes"][0]["node_id"] == NODE_ID
    assert payload["latest_version"] == "2027.01.01.1"


def _http_status(app: ActivitySite, path: str, bearer: str | None) -> int:
    status, _ = _http_get(app, path, bearer)
    return status


def _http_get(app: ActivitySite, path: str, bearer: str | None) -> tuple[int, bytes]:
    sent: list[dict[str, Any]] = []
    headers = []
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode()))

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(
        app(
            {
                "type": "http",
                "path": path,
                "method": "GET",
                "headers": headers,
                "query_string": b"",
                "client": ("127.0.0.1", 1),
            },
            receive,
            send,
        )
    )
    status = int(next(item["status"] for item in sent if item["type"] == "http.response.start"))
    body = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
    return status, body


def test_response_has_no_credentials_or_client_config_fields() -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    client_nodes.report(NODE_ID, "2027.01.01.1", now=now)

    status, payload = _listing(latest="2027.01.01.2", now=now)

    assert status == 200
    assert set(payload) == {"ok", "nodes", "pagination", "latest_version", "expire_days"}
    assert set(payload["nodes"][0]) == {
        "node_id",
        "cli_version",
        "latest_version",
        "outdated",
        "last_seen_at",
        "expired",
        "online",
    }
    raw = json.dumps(payload, ensure_ascii=False).lower()
    for forbidden in ("token", "secret", "cert", "config"):
        assert forbidden not in raw


def test_middleware_records_report_and_ignores_other_requests() -> None:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    inner = _EchoApp()
    app = client_nodes.NodeReportMiddleware(inner)
    headers = [
        (b"x-ai-memory-node", NODE_ID.encode()),
        (b"x-ai-memory-cli-version", b"2027.01.01.1"),
    ]

    sent = _run_middleware(app, headers=headers)
    assert sent[0]["status"] == 200 and inner.called
    _, payload = _listing(latest="2027.01.01.1", now=now)
    assert [item["node_id"] for item in payload["nodes"]] == [NODE_ID]

    inner2 = _EchoApp()
    app2 = client_nodes.NodeReportMiddleware(inner2)
    legacy = _run_middleware(app2)
    assert legacy[0]["status"] == 200 and legacy[1]["body"] == b"mcp"
    _run_middleware(app2, method="GET", headers=headers)
    _run_middleware(app2, headers=[(b"x-ai-memory-node", b"bad node")])
    _, again = _listing(latest="2027.01.01.1", now=now)
    assert [item["node_id"] for item in again["nodes"]] == [NODE_ID]


def test_middleware_report_failure_does_not_change_response(monkeypatch) -> None:
    inner = _EchoApp()
    app = client_nodes.NodeReportMiddleware(inner)

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("store down")

    monkeypatch.setattr(client_nodes, "report", boom)
    sent = _run_middleware(
        app,
        headers=[
            (b"x-ai-memory-node", NODE_ID.encode()),
            (b"x-ai-memory-cli-version", b"2027.01.01.1"),
        ],
    )

    assert inner.called
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"mcp"
