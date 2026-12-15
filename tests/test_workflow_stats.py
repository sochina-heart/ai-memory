"""Workflow counters, feedback, task-slot promotion, and the dashboard view.

Only `category=workflow` carries used_count / success_count / fail_count. The
public tools and the dashboard route are exercised; no real Qdrant, embedder, or
model is touched.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.activity import ActivityLog
from app.ai_memory_reflect import memory_feedback, memory_reflect
from app.ai_memory_search import memory_brief, memory_get, memory_search
from app.ai_memory_write import memory_core_get, memory_core_set
from app.dashboard import handle, methods_for
from tests.fakes import World, _patch_hub

DEPLOY = "Deploy:\n1. rsync the tree\n2. systemctl restart ai-memory"


def _request(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    tmp_path: Any,
) -> tuple[int, dict[str, Any]]:
    journal = ActivityLog(tmp_path, enabled=False)
    return handle(method, path, query or {}, None, journal=journal)


# --- reflect ---------------------------------------------------------------


def test_reflect_counts_one_use_per_reflect_not_per_lesson(world: World) -> None:
    world.add("wf1", DEPLOY, category="workflow", score=0.9)
    world.add("note1", "probe the port before the restart", score=0.8)
    world.memory.llm.responses = [
        "EVAL fail 0.2 the deploy needed two attempts",
        "LESSON gotcha Probe the port before restart\n"
        "LESSON workflow Restart only after the probe\n"
        "CITE wf1\nCITE note1",
    ]

    result = memory_reflect(
        trajectory="deployed twice",
        outcome="restart failed",
        success=False,
        cited_ids="wf1,note1",
    )

    assert result["ok"] is True
    assert result["count"] == 2
    workflow = world.points["wf1"]
    assert workflow["used_count"] == 1
    assert workflow["cite_count"] == 1
    assert workflow["success_count"] == 0
    assert workflow["fail_count"] == 0
    plain = world.points["note1"]
    assert plain["cite_count"] == 1
    for key in ("used_count", "success_count", "fail_count"):
        assert key not in plain


# --- feedback --------------------------------------------------------------


def test_feedback_counts_success_and_failure_separately(world: World) -> None:
    world.add("wf1", DEPLOY, category="workflow", score=0.9)

    useful = memory_feedback("wf1", verdict="useful")
    assert useful["ok"] is True
    assert useful["success_count"] == 1
    assert useful["used_count"] == 0
    assert useful["fail_count"] == 0
    assert world.points["wf1"]["cite_count"] == 1
    # One useful is not enough to fill the task slot.
    assert not any(payload.get("core") for payload in world.points.values())

    wrong = memory_feedback("wf1", verdict="wrong")
    assert wrong["fail_count"] == 1
    assert world.points["wf1"]["fail_count"] == 1
    assert world.points["wf1"]["success_count"] == 1
    assert world.points["wf1"]["reject_count"] == 1


def test_two_wrongs_mark_recheck_but_keep_the_text(world: World) -> None:
    world.add("wf1", DEPLOY, category="workflow", score=0.9)

    memory_feedback("wf1", verdict="wrong")
    second = memory_feedback("wf1", verdict="wrong")

    assert second["ok"] is True
    assert second["workflow_review"] == "recheck"
    assert world.points["wf1"]["workflow_review"] == "recheck"
    assert "staging" not in world.points["wf1"]
    assert "staging" not in second

    brief = memory_brief()
    assert "wf1" not in [item["id"] for item in brief["memories"]]

    got = memory_get("wf1")
    assert got["ok"] is True
    assert got["memory"]["memory"] == DEPLOY

    hits = memory_search("rsync", mode="keyword")
    assert "wf1" in [item["id"] for item in hits["results"]]
    row = next(item for item in hits["results"] if item["id"] == "wf1")
    assert row["workflow_review"] == "recheck"


# --- task slot -------------------------------------------------------------


def test_three_uses_with_successes_fill_an_empty_task_slot(world: World) -> None:
    world.add("wf1", DEPLOY, category="workflow", used_count=2, score=0.9)
    world.memory.llm.responses = [
        "EVAL fail 0.2 the deploy needed two attempts",
        "LESSON workflow Retry the deploy after the probe",
    ]

    reflected = memory_reflect(
        trajectory="deployed twice",
        outcome="restart failed",
        success=False,
        cited_ids="wf1",
    )
    assert reflected["ok"] is True
    assert world.points["wf1"]["used_count"] == 3

    for _ in range(3):
        assert memory_feedback("wf1", verdict="useful")["ok"] is True

    workflow = world.points["wf1"]
    assert workflow["used_count"] == 3
    assert workflow["success_count"] == 3
    assert workflow["fail_count"] == 0
    assert workflow["data"] == DEPLOY

    promoted = [
        payload
        for payload in world.points.values()
        if payload.get("core") and payload.get("core_slot") == "task"
    ]
    assert len(promoted) == 1
    assert promoted[0]["data"] == DEPLOY
    assert promoted[0]["source"] == "core"
    assert promoted[0]["category"] == "workflow"
    assert memory_core_get()["slots"]["task"]["memory"] == DEPLOY


def test_occupied_task_slot_marks_promote_pending(world: World) -> None:
    world.add(
        "wf1",
        DEPLOY,
        category="workflow",
        used_count=3,
        success_count=2,
        score=0.9,
    )
    pinned = memory_core_set("正在写测试", slot="task")
    assert pinned["ok"] is True

    result = memory_feedback("wf1", verdict="useful")

    assert result["ok"] is True
    assert result["workflow_review"] == "promote_pending"
    assert world.points["wf1"]["workflow_review"] == "promote_pending"
    assert world.points["wf1"]["data"] == DEPLOY
    assert memory_core_get()["slots"]["task"]["memory"] == "正在写测试"


# --- dashboard -------------------------------------------------------------


def test_workflow_rows_carry_only_counters_and_sort_by_failures(world: World, tmp_path) -> None:
    assert methods_for("/dashboard/workflows") == "GET, OPTIONS"
    world.add(
        "a",
        "SECRET_STEP_A\n1. rsync\n2. restart",
        category="workflow",
        user_id="alice",
        fail_count=2,
        used_count=5,
        success_count=0,
        score=0.5,
    )
    world.add(
        "b",
        "SECRET_STEP_B\n1. rsync\n2. restart",
        category="workflow",
        user_id="",
        fail_count=2,
        used_count=5,
        success_count=0,
        score=0.5,
    )
    world.add(
        "c",
        "SECRET_STEP_C\n1. rsync\n2. restart",
        category="workflow",
        fail_count=0,
        used_count=9,
        success_count=9,
        workflow_review="recheck",
        score=0.5,
    )
    world.add("d", "SECRET_STEP_D\n1. rsync\n2. restart", category="workflow", score=0.5)
    world.add("fact1", "SECRET_FACT\nplain fact", category="fact", score=0.5)
    world.add(
        "e",
        "SECRET_STEP_E\n1. rsync\n2. restart",
        category="workflow",
        superseded_by="z",
        score=0.5,
    )

    status, payload = _request("GET", "/dashboard/workflows", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    rows = payload["workflows"]
    assert [row["id"] for row in rows] == ["a", "b", "c", "d"]
    for row in rows:
        assert set(row) == {
            "id",
            "scope",
            "used_count",
            "success_count",
            "fail_count",
            "workflow_review",
        }
    by_id = {row["id"]: row for row in rows}
    assert by_id["a"]["scope"] == "alice"
    assert by_id["b"]["scope"] == "global"
    assert by_id["a"]["workflow_review"] is None
    assert by_id["c"]["workflow_review"] == "recheck"
    assert (by_id["d"]["used_count"], by_id["d"]["success_count"]) == (0, 0)
    assert (by_id["c"]["used_count"], by_id["c"]["success_count"]) == (9, 9)
    assert "SECRET_STEP" not in str(payload)
    assert "e" not in by_id
    assert "fact1" not in by_id


def test_workflow_scan_failure_is_503(world: World, tmp_path) -> None:
    world.add("wf1", DEPLOY, category="workflow", score=0.5)
    world.qdrant.fail_scroll = True

    status, payload = _request("GET", "/dashboard/workflows", tmp_path=tmp_path)

    assert status == 503
    assert payload["ok"] is False
    assert payload["error"] == "workflow scan failed"


def test_workflow_rows_without_qdrant_are_empty(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    world.add("wf1", DEPLOY, category="workflow", score=0.5)
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)

    status, payload = _request("GET", "/dashboard/workflows", tmp_path=tmp_path)

    assert status == 200
    assert payload == {"ok": True, "workflows": []}
