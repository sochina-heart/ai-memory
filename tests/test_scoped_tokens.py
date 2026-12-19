"""分权限令牌：签发、校验、范围限制、轮换与仪表盘路由。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import access_tokens, ai_memory_mcp, ai_memory_runtime as rt, ai_memory_write, dashboard
from app import policy, review_queue
from app.activity import ActivityLog
from tests.fakes import World


@pytest.fixture()
def token_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    access_tokens.clear_grant()
    yield database
    access_tokens.clear_grant()


def _create(**kwargs: Any) -> dict[str, Any]:
    return access_tokens.memory_token_create(**kwargs)


def _grant(token: str) -> None:
    access_tokens.clear_grant()
    assert access_tokens.accept_credential(token.encode("utf-8")) is True


def _rows(database: Path) -> list[sqlite3.Row]:
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute("SELECT * FROM access_token ORDER BY rowid").fetchall()
    finally:
        connection.close()


def _update(database: Path, token_id: str, **fields: Any) -> None:
    connection = sqlite3.connect(database)
    try:
        assignments = ", ".join(f"{name} = ?" for name in fields)
        connection.execute(
            f"UPDATE access_token SET {assignments} WHERE id = ?",
            [*fields.values(), token_id],
        )
        connection.commit()
    finally:
        connection.close()


class _EchoApp:
    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        del scope, receive
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"api"})


def _site(tmp_path: Path, token: str = "") -> Any:
    return ActivityLog and __import__("app.activity", fromlist=["ActivitySite"]).ActivitySite(
        _EchoApp(),
        ActivityLog(tmp_path, enabled=False),
        token=token,
        resolver=access_tokens.accept_credential,
        on_admin=access_tokens.adopt_admin,
        on_clear=access_tokens.clear_grant,
    )


def _http_get(
    app: Any, path: str, *, bearer: str | None = None
) -> tuple[int, dict[str, str], bytes]:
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
    out_headers = {key.decode(): value.decode() for key, value in sent[0].get("headers", [])}
    return int(sent[0]["status"]), out_headers, b"".join(item.get("body", b"") for item in sent[1:])


def test_token_create_validation_returns_plaintext_once_and_stores_only_hash(
    token_db: Path,
) -> None:
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    invalid_cases = [
        {"role": "admin"},
        {"role": ""},
        {"role": "read", "scope": "weird"},
        {"role": "read", "scope": "project"},
        {"role": "read", "scope": "project", "project": "not a valid project"},
        {"role": "read", "scope": "all", "project": "ai-memory"},
        {"role": "read", "scope": "global", "project": "ai-memory"},
        {"role": "read", "expires_at": "not-a-date"},
        {"role": "read", "expires_at": "2000-01-01T00:00:00Z"},
    ]
    for kwargs in invalid_cases:
        result = _create(**kwargs)
        assert result["ok"] is False, kwargs
        assert result["error"]

    created = _create(role="read", scope="all", expires_at=future, label=" 只读  ")
    assert created["ok"] is True
    token = created["token"]
    assert token.startswith("aim.") and len(token.split(".")) == 3
    assert len(token.split(".")[1]) == 16
    secret = token.split(".")[2]
    token_id = created["id"]

    listed = access_tokens.memory_token_list()
    assert listed["ok"] is True and listed["count"] == 1
    assert token not in json.dumps(listed, ensure_ascii=False)
    assert secret not in json.dumps(listed, ensure_ascii=False)
    row = _rows(token_db)[0]
    assert row["id"] == token_id
    assert row["secret_hash"] == hashlib.sha256(secret.encode("utf-8")).hexdigest()
    assert row["secret_hash"] != secret
    assert row["role"] == "read" and row["scope_kind"] == "all"


def test_bad_hash_missing_id_and_expired_tokens_are_401(
    token_db: Path, tmp_path: Path
) -> None:
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    created = _create(role="read", scope="all", expires_at=future)
    token = created["token"]
    token_id = created["id"]
    assert access_tokens.accept_credential(token.encode()) is True

    # 哈希对不上
    _update(token_db, token_id, secret_hash="0" * 64)
    assert access_tokens.accept_credential(token.encode()) is False

    # id 不存在
    assert access_tokens.accept_credential(b"aim.0000000000000000.foo") is False

    # 过期的令牌
    access_tokens.clear_grant()
    created2 = _create(role="read", scope="all", expires_at=future)
    _update(token_db, created2["id"], expires_at="2000-01-01T00:00:00+00:00")
    assert access_tokens.accept_credential(created2["token"].encode()) is False

    site = _site(tmp_path, token="admin-token")
    for bearer in (token, created2["token"], "aim.0000000000000000.foo"):
        status, _, _ = _http_get(site, "/metrics", bearer=bearer)
        assert status == 401


def test_http_without_configured_access_token_requires_no_scoped_token(tmp_path: Path) -> None:
    status, _, body = _http_get(_site(tmp_path, token=""), "/metrics")
    assert status == 200
    assert b"ai_memory_search_requests_total" in body


def test_non_admin_tokens_cannot_manage_tokens(token_db: Path) -> None:
    admin_created = _create(role="write", scope="all")
    token_id = admin_created["id"]
    _grant(admin_created["token"])

    assert access_tokens.memory_token_list()["error"] == "forbidden"
    assert access_tokens.memory_token_create(role="read")["error"] == "forbidden"
    assert access_tokens.memory_token_rotate(token_id)["error"] == "forbidden"
    assert access_tokens.memory_token_revoke(token_id)["error"] == "forbidden"


def test_read_token_allows_read_tools_and_forbids_writes(
    token_db: Path, world: World
) -> None:
    from app import ai_memory_search as search

    world.add("m1", "alpha memory", score=0.9)
    created = _create(role="read", scope="all")
    _grant(created["token"])

    assert ai_memory_mcp.memory_search("alpha", mode="semantic")["ok"] is True
    assert ai_memory_mcp.memory_get("m1")["ok"] is True
    assert ai_memory_mcp.memory_list()["ok"] is True
    assert ai_memory_mcp.memory_brief()["ok"] is True
    assert ai_memory_mcp.memory_history("m1")["ok"] is True
    assert ai_memory_mcp.memory_health()["ok"] is True
    assert ai_memory_mcp.memory_review_list()["ok"] is True

    for result in (
        ai_memory_mcp.memory_add("should not write"),
        ai_memory_mcp.memory_update("m1", "should not update"),
        ai_memory_mcp.memory_delete("m1"),
        ai_memory_mcp.memory_review_decide("accept", memory_id="m1"),
    ):
        assert result["ok"] is False and result["error"] == "forbidden"
    assert "should not write" not in json.dumps(world.points, default=str)


def test_project_token_narrows_calls_and_denies_other_project_or_group(
    token_db: Path, world: World
) -> None:
    project_id = policy.project_user_id("ai-memory")
    other_id = policy.project_user_id("other/repo")
    world.add("p1", "project alpha", user_id=project_id, score=0.9)
    world.add("p2", "global alpha", user_id="global", score=0.8)
    world.add("p3", "other alpha", user_id=other_id, score=0.7)
    created = _create(role="write", scope="project", project="ai-memory")
    _grant(created["token"])

    # 不带 project 时被收成令牌绑定的项目。
    listed = ai_memory_mcp.memory_list()
    assert listed["ok"] is True
    assert [item["id"] for item in listed["results"]] == ["p1"]

    # 即使显式传 include_global=true 也会被改掉。
    with_global = ai_memory_mcp.memory_list(include_global=True)
    assert [item["id"] for item in with_global["results"]] == ["p1"]

    # 带别的项目和 group 直接拒绝。
    assert (
        ai_memory_mcp.memory_search("alpha", project="other/repo")["error"] == "forbidden"
    )
    assert ai_memory_mcp.memory_list(group="platform")["error"] == "forbidden"
    # 按 id 读别项目的点也被拒绝。
    assert ai_memory_mcp.memory_get("p3")["error"] == "forbidden"
    assert ai_memory_mcp.memory_get("p1")["ok"] is True

    # 写操作被收进令牌绑定的项目。
    added = ai_memory_mcp.memory_add("narrowed add")
    assert added["ok"] is True
    point_id = added["ids"][0]
    assert world.points[point_id]["user_id"] == project_id


def test_all_projects_requires_unscoped_token(
    token_db: Path, world: World, tmp_path: Path
) -> None:
    from app import policy

    project_id = policy.project_user_id("ai-memory")
    world.add("p1", "project alpha", user_id=project_id, project="ai-memory")
    world.add("g1", "global alpha")
    project_token = _create(role="read", scope="project", project="ai-memory")
    global_token = _create(role="read", scope="global")
    all_token = _create(role="read", scope="all")

    _grant(project_token["token"])
    assert ai_memory_mcp.memory_list(all_projects=True)["error"] == "forbidden"
    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle(
        "GET", "/dashboard/memories", {"all_projects": "true"}, None, journal=journal
    )
    assert status == 403 and payload["error"] == "forbidden"

    _grant(global_token["token"])
    assert ai_memory_mcp.memory_list(all_projects=True)["error"] == "forbidden"

    _grant(all_token["token"])
    listed = ai_memory_mcp.memory_list(all_projects=True)
    assert listed["ok"] is True
    assert {item["id"] for item in listed["results"]} == {"p1", "g1"}


def test_global_token_refuses_nonempty_project_and_cannot_write_into_project(
    token_db: Path, world: World
) -> None:
    created = _create(role="write", scope="global")
    _grant(created["token"])

    denied = ai_memory_mcp.memory_add("into project", project="ai-memory")
    assert denied["ok"] is False and denied["error"] == "forbidden"
    denied_search = ai_memory_mcp.memory_search("x", project="ai-memory")
    assert denied_search["ok"] is False and denied_search["error"] == "forbidden"

    global_add = ai_memory_mcp.memory_add("global only", project="global")
    assert global_add["ok"] is True
    point_id = global_add["ids"][0]
    assert world.points[point_id]["user_id"] == "global"
    no_project = ai_memory_mcp.memory_add("global by default")
    assert no_project["ok"] is True
    assert world.points[no_project["ids"][0]]["user_id"] == "global"


def test_all_write_token_updates_memory_but_admin_only_tools_stay_forbidden(
    token_db: Path, world: World
) -> None:
    added = ai_memory_write.memory_add("original text", provenance_writer="user")
    memory_id = added["added"][0]["id"]
    created = _create(role="write", scope="all")
    _grant(created["token"])

    assert ai_memory_mcp.memory_update(memory_id, "updated text")["ok"] is True
    assert world.points[memory_id]["data"] == "updated text"
    for result in (
        ai_memory_mcp.memory_token_create(role="read"),
        ai_memory_mcp.memory_token_list(),
        ai_memory_mcp.memory_backup(),
        ai_memory_mcp.memory_import("x.json"),
        ai_memory_mcp.memory_export(),
        ai_memory_mcp.memory_delete_scope("ai-memory"),
    ):
        assert result["ok"] is False and result["error"] == "forbidden"


def test_token_rotate_issues_new_plaintext_keeps_grace_and_inherits_fields(
    token_db: Path,
) -> None:
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    created = _create(role="read", scope="all", expires_at=future)
    old_id = created["id"]
    old_token = created["token"]

    rotated = access_tokens.memory_token_rotate(old_id)
    assert rotated["ok"] is True
    assert rotated["previous_id"] == old_id
    assert rotated["token"] != old_token and rotated["token"].startswith("aim.")
    assert rotated["role"] == "read" and rotated["scope"] == "all"
    assert rotated["expires_at"] == created["expires_at"]
    assert rotated["grace_until"]

    grace = datetime.fromisoformat(rotated["grace_until"].replace("Z", "+00:00"))
    delta = grace - datetime.now(UTC)
    assert timedelta(hours=23) < delta <= timedelta(hours=24)

    rows = _rows(token_db)
    old_row = next(row for row in rows if row["id"] == old_id)
    new_row = next(row for row in rows if row["id"] == rotated["id"])
    assert old_row["revoked_at"] and old_row["rotated_to"] == rotated["id"]
    assert old_row["grace_until"] == rotated["grace_until"]
    assert new_row["expires_at"] == created["expires_at"]
    assert new_row["role"] == "read" and new_row["scope_kind"] == "all"

    # 新明文可校验，旧令牌在宽限期内仍可校验。
    assert access_tokens.accept_credential(rotated["token"].encode()) is True
    assert access_tokens.accept_credential(old_token.encode()) is True

    # 宽限期过了旧令牌失效。
    _update(token_db, old_id, grace_until="2000-01-01T00:00:00+00:00")
    assert access_tokens.accept_credential(old_token.encode()) is False


def test_token_rotate_validates_grace_and_rejects_revoked(token_db: Path) -> None:
    created = _create(role="read", scope="all")
    token_id = created["id"]
    for bad in (0, 169, 1.5, "5", True):
        result = access_tokens.memory_token_rotate(token_id, grace_hours=bad)  # type: ignore[arg-type]
        assert result["ok"] is False and "grace_hours" in result["error"]

    assert access_tokens.memory_token_revoke(token_id)["ok"] is True
    again = access_tokens.memory_token_rotate(token_id)
    assert again["ok"] is False and "already revoked" in again["error"]


def test_token_revoke_invalidates_immediately_even_in_grace(
    token_db: Path, tmp_path: Path
) -> None:
    created = _create(role="read", scope="all")
    old_id = created["id"]
    old_token = created["token"]
    rotated = access_tokens.memory_token_rotate(old_id)
    assert access_tokens.accept_credential(old_token.encode()) is True

    access_tokens.clear_grant()
    assert access_tokens.memory_token_revoke(old_id)["ok"] is True
    assert access_tokens.accept_credential(old_token.encode()) is False
    assert access_tokens.memory_token_revoke("missing-id") == {
        "ok": False,
        "error": "token not found",
    }

    site = _site(tmp_path, token="admin-token")
    status, _, _ = _http_get(site, "/metrics", bearer=old_token)
    assert status == 401
    status, _, _ = _http_get(site, "/metrics", bearer=rotated["token"])
    assert status == 200


def test_dashboard_token_routes_match_tools(token_db: Path, tmp_path: Path) -> None:
    access_tokens.clear_grant()
    journal = ActivityLog(tmp_path, enabled=False)
    assert dashboard.methods_for("/dashboard/tokens") == "GET, POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/tokens/rotate") == "POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/tokens/revoke") == "POST, OPTIONS"

    status, created = dashboard.handle(
        "POST",
        "/dashboard/tokens",
        {},
        {"role": "read", "scope": "all"},
        journal=journal,
    )
    assert status == 200 and created["ok"] is True and created["token"].startswith("aim.")

    status, listed = dashboard.handle("GET", "/dashboard/tokens", {}, None, journal=journal)
    assert status == 200 and listed["count"] == 1
    assert created["token"] not in json.dumps(listed, ensure_ascii=False)

    status, rotated = dashboard.handle(
        "POST",
        "/dashboard/tokens/rotate",
        {},
        {"token_id": created["id"], "grace_hours": 2},
        journal=journal,
    )
    assert status == 200 and rotated["ok"] is True and rotated["token"] != created["token"]

    status, revoked = dashboard.handle(
        "POST",
        "/dashboard/tokens/revoke",
        {},
        {"token_id": rotated["id"]},
        journal=journal,
    )
    assert status == 200 and revoked["revoked"] is True


def test_project_token_forbidden_on_admin_dashboard_metrics_and_activity(
    token_db: Path, tmp_path: Path
) -> None:
    project_token = _create(role="read", scope="project", project="ai-memory")
    all_token = _create(role="read", scope="all")
    site = _site(tmp_path, token="admin-token")

    # HTTP /metrics
    status, _, _ = _http_get(site, "/metrics", bearer=project_token["token"])
    assert status == 403
    status, headers, _ = _http_get(site, "/metrics", bearer=all_token["token"])
    assert status == 200 and "text/plain" in headers["content-type"]

    # HTTP /activity/api
    status, _, _ = _http_get(site, "/activity/api", bearer=project_token["token"])
    assert status == 403
    status, _, _ = _http_get(site, "/activity/api", bearer=all_token["token"])
    assert status == 200

    # 仪表盘配置路由
    _grant(project_token["token"])
    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle("GET", "/dashboard/config", {}, None, journal=journal)
    assert status == 403 and payload["error"] == "forbidden"


def test_direct_in_process_calls_without_grant_keep_old_behavior(
    token_db: Path, world: World
) -> None:
    access_tokens.clear_grant()
    assert access_tokens.current() is None
    world.add("m1", "visible memory", score=0.8)
    assert ai_memory_mcp.memory_list()["ok"] is True
    assert ai_memory_mcp.memory_add("direct add")["ok"] is True
    created = _create(role="read", scope="all")
    assert created["ok"] is True
