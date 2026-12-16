"""记忆操作审计：写入、更新、删除、客户端来源、失败隔离、裁剪和查询。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_mcp,
    ai_memory_write,
    audit_log,
    dashboard,
    memory_audit,
    policy,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests.fakes import World


def _all_rows() -> list[dict[str, Any]]:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        rows = connection.execute(
            """
            SELECT id, at, action, memory_id, machine, client, tool, scope, project
            FROM memory_audit ORDER BY id
            """
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def _columns() -> list[str]:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        rows = connection.execute("PRAGMA table_info(memory_audit)").fetchall()
    finally:
        connection.close()
    return [str(row["name"]) for row in rows]


def test_add_writes_add_supersede_and_dedupe_hit_writes_no_add(world: World) -> None:
    first = ai_memory_mcp.memory_add("keep the queue on redis", project="ai-memory")
    assert first["ok"] is True
    assert first["count"] == 1
    first_id = first["ids"][0]
    rows = _all_rows()
    assert len(rows) == 1
    assert rows[0]["action"] == "add"
    assert rows[0]["memory_id"] == first_id
    assert rows[0]["client"] == "mcp"
    assert rows[0]["tool"] == "memory_add"
    assert rows[0]["scope"] == "project"
    assert rows[0]["project"] == "ai-memory"
    assert rows[0]["at"]

    duplicate = ai_memory_mcp.memory_add("KEEP THE QUEUE ON redis.", project="ai-memory")
    assert duplicate["ok"] is True
    assert duplicate["count"] == 0
    assert duplicate["deduped"]
    add_rows = [
        row
        for row in _all_rows()
        if row["action"] == "add" and row["memory_id"] == first_id
    ]
    assert len(add_rows) == 1

    world.add("p-old", "old decision", user_id=policy.project_user_id("ai-memory"))
    replaced = ai_memory_mcp.memory_add(
        "new decision", project="ai-memory", supersedes="p-old", dedupe=False
    )
    assert replaced["ok"] is True
    assert replaced["superseded"] is True
    actions = {(row["action"], row["memory_id"]) for row in _all_rows()}
    assert ("add", replaced["ids"][0]) in actions
    assert ("supersede", "p-old") in actions


def test_update_delete_and_delete_scope_write_actions_without_bodies(world: World) -> None:
    project_id = policy.project_user_id("proj")
    world.add("m1", "alpha body", user_id=project_id)
    world.add("m2", "password: hunter2hunter2", user_id=project_id)
    world.add("other", "other body", user_id=policy.project_user_id("other"))

    updated = ai_memory_write.memory_update("m1", text="alpha updated")
    assert updated["ok"] is True
    deleted = ai_memory_write.memory_delete("m2")
    assert deleted["ok"] is True
    scoped = ai_memory_write.memory_delete_scope("proj")
    assert scoped["ok"] is True
    assert scoped["count"] == 1

    m1_records = memory_audit.listing("m1")["records"]
    assert [row["action"] for row in m1_records] == ["delete", "update"]
    assert set(m1_records[0]) == {
        "at",
        "action",
        "memory_id",
        "machine",
        "client",
        "tool",
        "scope",
        "project",
    }
    assert m1_records[0]["tool"] == "memory_delete_scope"
    assert m1_records[0]["scope"] == "project"
    assert m1_records[0]["project"] == "proj"
    assert m1_records[1]["tool"] == "memory_update"

    m2_records = memory_audit.listing("m2")["records"]
    assert [row["action"] for row in m2_records] == ["delete"]
    assert m2_records[0]["tool"] == "memory_delete"
    assert memory_audit.listing("other")["records"] == []

    rows = _all_rows()
    encoded = json.dumps(rows, ensure_ascii=False)
    assert "alpha body" not in encoded
    assert "alpha updated" not in encoded
    assert "hunter2" not in encoded
    assert "other body" not in encoded
    assert set(_columns()) == {
        "id",
        "at",
        "action",
        "memory_id",
        "machine",
        "client",
        "tool",
        "scope",
        "project",
    }


def test_client_is_mcp_dashboard_or_local(world: World) -> None:
    via_mcp = ai_memory_mcp.memory_add("from mcp")
    assert via_mcp["ok"] is True
    mcp_id = via_mcp["ids"][0]
    assert memory_audit.listing(mcp_id)["records"][0]["client"] == "mcp"

    status, body = dashboard._write("memory_add", {"text": "from dashboard"})
    assert status == 200
    assert body["ok"] is True
    dashboard_id = body["ids"][0]
    assert memory_audit.listing(dashboard_id)["records"][0]["client"] == "dashboard"

    local = ai_memory_write.memory_add("from local")
    assert local["ok"] is True
    local_id = local["ids"][0]
    assert memory_audit.listing(local_id)["records"][0]["client"] == "local"


def test_audit_database_failure_does_not_fail_the_memory_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenAuditLog:
        stamp = staticmethod(audit_log.stamp)

        @staticmethod
        def connect(path: Any) -> Any:
            del path
            raise RuntimeError("audit database is down")

    monkeypatch.setattr(memory_audit, "audit_log", BrokenAuditLog)

    result = ai_memory_write.memory_add("still stored")

    assert result["ok"] is True
    assert result["count"] == 1
    assert result["ids"][0] in world.points


def test_one_call_records_at_most_500_ids() -> None:
    memory_audit.remember(
        "add", [f"one-{index}" for index in range(600)], tool="memory_add"
    )

    rows = _all_rows()

    assert len(rows) == 500
    assert rows[0]["memory_id"] == "one-0"
    assert rows[-1]["memory_id"] == "one-499"
    assert "one-599" not in {row["memory_id"] for row in rows}


def test_table_keeps_only_the_latest_5000_rows() -> None:
    for batch in range(11):
        memory_audit.remember(
            "add",
            [f"batch-{batch}-{index}" for index in range(500)],
            tool="memory_add",
        )

    rows = _all_rows()
    ids = {row["memory_id"] for row in rows}

    assert len(rows) == 5000
    assert "batch-0-0" not in ids
    assert "batch-1-0" in ids
    assert "batch-10-499" in ids


def test_audit_list_and_dashboard_return_newest_first_for_one_id(
    tmp_path: Path,
) -> None:
    memory_audit.remember("add", ["m1"], tool="memory_add")
    memory_audit.remember("update", ["m1"], tool="memory_update")
    memory_audit.remember("delete", ["m1"], tool="memory_delete")
    memory_audit.remember("add", ["m2"], tool="memory_add")

    listed = memory_audit.memory_audit_list("m1")

    assert listed["ok"] is True
    assert listed["memory_id"] == "m1"
    assert listed["count"] == 3
    assert [row["action"] for row in listed["records"]] == ["delete", "update", "add"]
    assert all(row["memory_id"] == "m1" for row in listed["records"])

    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle(
        "GET",
        "/dashboard/audit",
        {"memory_id": "m1"},
        None,
        journal=journal,
    )
    assert status == 200
    assert payload["ok"] is True
    assert [row["action"] for row in payload["records"]] == [
        "delete",
        "update",
        "add",
    ]

    missing = memory_audit.memory_audit_list("")
    assert missing["ok"] is False
    assert missing["error"] == "memory_id is required"

    status, payload = dashboard.handle(
        "GET", "/dashboard/audit", {}, None, journal=journal
    )
    assert status == 400
    assert payload["ok"] is False
    assert dashboard.methods_for("/dashboard/audit") == "GET, OPTIONS"


@pytest.mark.parametrize("host", ["ghp_" + "A" * 30, "host\nname"])
def test_machine_name_that_looks_like_secret_or_has_newline_is_unknown(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setattr(
        memory_audit, "socket", SimpleNamespace(gethostname=lambda: host)
    )

    memory_audit.remember("add", ["m1"], tool="memory_add")

    records = memory_audit.listing("m1")["records"]
    assert records[0]["machine"] == "unknown"
