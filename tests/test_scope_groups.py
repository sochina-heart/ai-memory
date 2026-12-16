"""组范围：绑定与解绑、读取顺序、只读组、组范围写入和仪表盘列表。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_mcp, dashboard, policy, scope_groups
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests.fakes import World


def test_bind_canonical_key_overwrites_and_unbind_keeps_memories(world: World) -> None:
    added = ai_memory_mcp.memory_add("shared group rule", group="platform")
    assert added["ok"] is True
    group_id = policy.group_user_id("platform")
    point_id = added["ids"][0]
    assert world.points[point_id]["user_id"] == group_id

    first = ai_memory_mcp.memory_group_bind("ai-memory", "platform")
    assert first["ok"] is True
    assert first["project"] == "ai-memory"
    assert first["group"] == "platform"
    assert scope_groups.bound_group("ai-memory") == "platform"

    windows = ai_memory_mcp.memory_group_bind("C:/Work/Repo", "win-group")
    assert windows["ok"] is True
    assert scope_groups.bound_group("c:/work/repo") == "win-group"
    assert scope_groups.bound_group("C:/Work/Repo") is None

    overwritten = ai_memory_mcp.memory_group_bind("ai-memory", "other-group")
    assert overwritten["ok"] is True
    assert scope_groups.bound_group("ai-memory") == "other-group"

    listed = ai_memory_mcp.memory_group_list()
    assert listed["ok"] is True
    assert listed["count"] == 2
    assert {row["project"]: row["group"] for row in listed["groups"]} == {
        "ai-memory": "other-group",
        "c:/work/repo": "win-group",
    }

    unbound = ai_memory_mcp.memory_group_unbind("ai-memory")
    assert unbound["ok"] is True
    assert unbound["group"] is None
    assert scope_groups.bound_group("ai-memory") is None
    assert point_id in world.points


@pytest.mark.parametrize("slug", ["bad slug", "a/b", ""])
def test_bind_rejects_bad_group_slugs(world: World, slug: str) -> None:
    result = ai_memory_mcp.memory_group_bind("ai-memory", slug)
    assert result["ok"] is False
    assert result["error"]
    assert scope_groups.bound_group("ai-memory") is None


def test_bind_rejects_unparseable_project(world: World) -> None:
    result = ai_memory_mcp.memory_group_bind("not a valid project", "platform")
    assert result["ok"] is False
    assert "project" in result["error"]
    assert scope_groups.bound_group("ai-memory") is None


def test_memory_add_rejects_a_bad_group_slug(world: World) -> None:
    result = ai_memory_mcp.memory_add("bad group", group="bad slug")
    assert result["ok"] is False
    assert "group" in result["error"]
    assert world.memory.add_calls == []


def test_unbound_read_scopes_match_previous_behavior() -> None:
    assert rt._read_scopes(None, include_global=True) == ([("global", "global")], None, None)
    users, ref, error = rt._read_scopes("ai-memory", include_global=True)
    assert error is None
    assert ref is not None
    assert users == [
        ("global", "global"),
        (policy.project_user_id("ai-memory"), "project"),
    ]
    users, _ref, error = rt._read_scopes("Work/Repo", include_global=True)
    assert error is None
    assert users == [
        ("global", "global"),
        (policy.project_user_id("Work/Repo"), "project"),
        (policy.project_user_id("work/repo"), "project"),
    ]
    _users, _ref, error = rt._read_scopes(None, include_global=False)
    assert error == "project is required when include_global is false"


def test_bound_group_is_read_after_project_and_legacy() -> None:
    bound = ai_memory_mcp.memory_group_bind("Work/Repo", "platform")
    assert bound["ok"] is True

    users, ref, error = rt._read_scopes("Work/Repo", include_global=True)

    assert error is None
    assert ref is not None
    assert users == [
        ("global", "global"),
        (policy.project_user_id("Work/Repo"), "project"),
        (policy.project_user_id("work/repo"), "project"),
        (policy.group_user_id("platform"), "group"),
    ]


def test_bound_group_appears_in_search_brief_and_list(world: World) -> None:
    bound = ai_memory_mcp.memory_group_bind("ai-memory", "platform")
    assert bound["ok"] is True
    project_id = policy.project_user_id("ai-memory")
    group_id = policy.group_user_id("platform")
    world.add("g", "shared rule alpha", score=0.9)
    world.add("p", "project rule alpha", user_id=project_id, score=0.8)
    world.add(
        "grp",
        "group rule alpha",
        user_id=group_id,
        score=0.7,
        category="decision",
        updated_at="2026-12-10T00:00:00+00:00",
    )

    searched = ai_memory_mcp.memory_search("alpha", project="ai-memory", mode="semantic")
    assert searched["ok"] is True
    assert {"g", "p", "grp"} <= {item["id"] for item in searched["results"]}
    group_hit = next(item for item in searched["results"] if item["id"] == "grp")
    assert group_hit["scope"] == "group"

    brief = ai_memory_mcp.memory_brief(project="ai-memory")
    assert brief["ok"] is True
    assert "grp" in {item["id"] for item in brief["memories"]}

    listed = ai_memory_mcp.memory_list(project="ai-memory")
    assert listed["ok"] is True
    assert "grp" in {item["id"] for item in listed["results"]}


def test_group_only_without_global_is_not_project_required(world: World) -> None:
    group_id = policy.group_user_id("platform")
    world.add("grp", "group only rule", user_id=group_id, score=0.9)
    world.add("g", "global rule", score=0.8)

    users, ref, error = rt._read_scopes(None, include_global=False, group="platform")
    assert error is None
    assert ref is None
    assert users == [(group_id, "group")]

    searched = ai_memory_mcp.memory_search(
        "rule", include_global=False, group="platform", mode="semantic"
    )
    assert searched["ok"] is True
    assert "project is required" not in searched.get("error", "")
    assert [item["id"] for item in searched["results"]] == ["grp"]

    listed = ai_memory_mcp.memory_list(include_global=False, group="platform")
    assert listed["ok"] is True
    assert [item["id"] for item in listed["results"]] == ["grp"]


def test_memory_add_with_project_and_group_writes_project(world: World) -> None:
    result = ai_memory_mcp.memory_add("project wins", project="ai-memory", group="platform")

    assert result["ok"] is True
    assert result["scope"] == "project"
    assert result["project"] == "ai-memory"
    assert result["group"] is None
    payload = world.points[result["ids"][0]]
    assert payload["user_id"] == policy.project_user_id("ai-memory")
    assert payload["project"] == "ai-memory"
    assert "group" not in payload


def test_memory_add_with_only_group_writes_group_scope(world: World) -> None:
    result = ai_memory_mcp.memory_add("group only", group="platform")

    assert result["ok"] is True
    assert result["scope"] == "group"
    assert result["project"] is None
    assert result["group"] == "platform"
    payload = world.points[result["ids"][0]]
    assert payload["user_id"].startswith("group:")
    assert payload["user_id"] == policy.group_user_id("platform")
    assert payload.get("project") is None
    assert payload["group"] == "platform"
    assert world.memory.add_calls[0]["user_id"] == payload["user_id"]


def test_group_scope_rejects_private_sensitivity(world: World) -> None:
    result = ai_memory_mcp.memory_add(
        "group private", group="platform", sensitivity="private"
    )
    assert result["ok"] is False
    assert "private" in result["error"]
    assert world.memory.add_calls == []


def test_dashboard_groups_returns_bindings(tmp_path: Path) -> None:
    bound = ai_memory_mcp.memory_group_bind("ai-memory", "platform")
    assert bound["ok"] is True
    journal = ActivityLog(tmp_path, enabled=False)

    status, payload = dashboard.handle(
        "GET", "/dashboard/groups", {}, None, journal=journal
    )

    assert status == 200
    assert payload["ok"] is True
    assert payload["count"] == 1
    assert payload["groups"][0]["project"] == "ai-memory"
    assert payload["groups"][0]["group"] == "platform"
    assert payload["groups"][0]["updated_at"]
    assert dashboard.methods_for("/dashboard/groups") == "GET, OPTIONS"
