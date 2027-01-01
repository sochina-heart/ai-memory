"""记忆健康巡检：分类计数、条目上限、落库读取、间隔开关和页面入口。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_mcp,
    dashboard,
    graphiti_memory,
    health_report,
    policy,
    schedule_plan,
    secret_store,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests import marks
from tests.fakes import World

_PROJECT = policy.project_user_id("proj")


@pytest.fixture(autouse=True)
def no_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graphiti_memory, "enabled", lambda: False)


def test_build_counts_kinds_and_allows_overlap(world: World) -> None:
    world.add("cold", "UNIQUE_BODY cold", user_id=_PROJECT, storage_tier="cold")
    world.add(
        "expired",
        "UNIQUE_BODY expired",
        user_id=_PROJECT,
        expiration_date="2000-01-01",
    )
    world.add("global", "UNIQUE_BODY global")
    world.add("pointer", "UNIQUE_BODY pointer", user_id=_PROJECT, pointer_missing=True)
    world.add(
        "secret",
        "api_key: UNIQUE_SECRET_VALUE_123456",
        user_id=_PROJECT,
    )
    world.add(
        "orphan",
        "UNIQUE_BODY orphan",
        user_id=_PROJECT,
        source="distilled_fact",
        kind="fact",
    )
    world.add(
        "ok",
        "UNIQUE_BODY ok",
        user_id=_PROJECT,
        source="distilled_fact",
        kind="fact",
        episode_id="episode-1",
    )
    world.add(
        "multi",
        "UNIQUE_BODY multi",
        user_id="global",
        storage_tier="cold",
        expiration_date="2000-01-01",
        pointer_missing=True,
        source="distilled_fact",
        kind="fact",
    )

    report = health_report.build()

    assert report["ok"] is True
    assert report["advice_only"] is True
    assert report["counts"] == {
        "cold": 2,
        "expired": 2,
        "global_without_project": 2,
        "secret_without_ref": 3,
        "orphan_fact": 2,
    }
    by_kind: dict[str, set[str]] = {}
    for item in report["items"]:
        by_kind.setdefault(item["kind"], set()).add(item["id"])
        assert set(item) == {"id", "kind", "reason", "scope", "project", "category"}
    assert by_kind["cold"] == {"cold", "multi"}
    assert by_kind["expired"] == {"expired", "multi"}
    assert by_kind["global_without_project"] == {"global", "multi"}
    assert by_kind["secret_without_ref"] == {"pointer", "secret", "multi"}
    assert by_kind["orphan_fact"] == {"orphan", "multi"}
    assert "ok" not in {item["id"] for item in report["items"]}
    encoded = json.dumps(report, ensure_ascii=False)
    assert "UNIQUE_BODY" not in encoded
    assert "UNIQUE_SECRET_VALUE" not in encoded


def test_items_cap_at_forty_per_kind_while_counts_are_full(world: World) -> None:
    for index in range(45):
        world.add(
            f"cold-{index:02d}",
            f"cold body {index}",
            user_id=_PROJECT,
            storage_tier="cold",
        )

    report = health_report.build()

    assert report["counts"]["cold"] == 45
    cold_items = [item for item in report["items"] if item["kind"] == "cold"]
    assert len(cold_items) == 40
    assert len({item["id"] for item in cold_items}) == 40


def test_refresh_false_returns_the_stored_report_without_scanning(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "plain text", user_id=_PROJECT, storage_tier="cold")
    first = health_report.memory_health_report(refresh=True)
    assert first["ok"] is True

    def fail_scan() -> list[Any]:
        raise AssertionError("refresh=false must not scroll the collection")

    monkeypatch.setattr(rt, "_scroll_collection", fail_scan)
    second = health_report.memory_health_report(refresh=False)

    assert second["ok"] is True
    assert second["generated_at"] == first["generated_at"]
    assert second["counts"] == first["counts"]
    assert second["items"] == first["items"]


def test_scan_does_not_delete_rewrite_or_reorder(world: World) -> None:
    world.add("p1", "first", user_id=_PROJECT, storage_tier="cold")
    world.add("p2", "second", user_id=_PROJECT, pointer_missing=True)
    before = json.dumps(world.points, sort_keys=True, ensure_ascii=False)
    order = list(world.points)

    report = health_report.memory_health_report(refresh=True)

    assert report["ok"] is True
    assert json.dumps(world.points, sort_keys=True, ensure_ascii=False) == before
    assert list(world.points) == order
    assert world.memory.delete_calls == []
    assert world.qdrant.upserts == 0
    assert world.waits == []


def test_interval_is_a_bounded_runtime_switch() -> None:
    fields = {field.name: field for field in secret_store.KINDS["runtime"].public}
    field = fields["health_report_interval"]
    assert field.env == "AI_MEMORY_HEALTH_REPORT_INTERVAL"
    assert (field.low, field.high) == (3600, 31622400)
    assert field.input == "int"


def test_schedule_page_lists_health_report_job() -> None:
    status, payload = dashboard._schedules_read()
    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "health_report")
    assert job["label"] == "记忆巡检"
    assert job["switch"] is None
    assert [field["name"] for field in job["fields"]] == ["health_report_interval"]
    assert job["values"] == {"health_report_interval": rt.HEALTH_REPORT_INTERVAL}


def test_maybe_refresh_waits_first_then_scans_and_respects_shorter_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    monkeypatch.setattr(
        health_report,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], perf_counter=time.perf_counter),
    )
    monkeypatch.setattr(health_report, "_next", 0.0)
    monkeypatch.setattr(rt, "HEALTH_REPORT_INTERVAL", 86400)
    scans = {"count": 0}

    def scan() -> dict[str, Any]:
        scans["count"] += 1
        return {"counts": {"cold": 1}}

    monkeypatch.setattr(health_report, "refresh_now", scan)
    stagger = schedule_plan.stagger_seconds("health_report")

    health_report.maybe_refresh()
    assert scans["count"] == 0
    clock["now"] = 100.0
    health_report.maybe_refresh()
    assert scans["count"] == 0
    clock["now"] = 86400.0
    health_report.maybe_refresh()
    assert scans["count"] == 0
    clock["now"] = 86400.0 + stagger
    health_report.maybe_refresh()
    assert scans["count"] == 1

    # A shorter saved interval pulls the already-armed deadline forward.
    health_report._next = 0.0
    clock["now"] = 0.0
    monkeypatch.setattr(rt, "HEALTH_REPORT_INTERVAL", 86400)
    health_report.maybe_refresh()
    monkeypatch.setattr(rt, "HEALTH_REPORT_INTERVAL", 7200)
    clock["now"] = 50000.0
    health_report.maybe_refresh()
    assert scans["count"] == 1
    clock["now"] = 50000.0 + 7200.0 + stagger
    health_report.maybe_refresh()
    assert scans["count"] == 2


def test_maybe_refresh_longer_interval_does_not_postpone_the_armed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    monkeypatch.setattr(
        health_report,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], perf_counter=time.perf_counter),
    )
    monkeypatch.setattr(health_report, "_next", 0.0)
    monkeypatch.setattr(rt, "HEALTH_REPORT_INTERVAL", 86400)
    scans = {"count": 0}

    def scan() -> dict[str, Any]:
        scans["count"] += 1
        return {"counts": {"cold": 0}}

    monkeypatch.setattr(health_report, "refresh_now", scan)

    health_report.maybe_refresh()
    monkeypatch.setattr(rt, "HEALTH_REPORT_INTERVAL", 172800)
    stagger = schedule_plan.stagger_seconds("health_report")
    clock["now"] = 1000.0
    health_report.maybe_refresh()
    assert scans["count"] == 0
    clock["now"] = 86400.0
    health_report.maybe_refresh()
    assert scans["count"] == 0
    clock["now"] = 86400.0 + stagger
    health_report.maybe_refresh()
    assert scans["count"] == 1


def test_missing_qdrant_still_returns_zero_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    result = health_report.memory_health_report(refresh=True)

    assert result["ok"] is True
    assert result["items"] == []
    assert set(result["counts"].values()) == {0}
    assert len(result["counts"]) == 5


def test_dashboard_routes_return_item_lists(world: World, tmp_path: Any) -> None:
    world.add(
        "leak",
        "UNIQUE_BODY_FOR_ROUTE",
        user_id=marks.test_user("alice"),
        pointer_missing=True,
    )
    journal = ActivityLog(tmp_path, enabled=False)

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/health-report",
        {"refresh": "1"},
        None,
        journal=journal,
    )

    assert status == 200
    assert payload["ok"] is True
    assert isinstance(payload["items"], list)
    assert [item["id"] for item in payload["items"]] == ["leak"]
    assert payload["items"][0]["kind"] == "secret_without_ref"
    assert "UNIQUE_BODY_FOR_ROUTE" not in json.dumps(payload, ensure_ascii=False)

    status, payload = dashboard.handle(
        "POST",
        "/dashboard/tools/memory_health_report",
        {},
        {"refresh": True},
        journal=journal,
    )
    assert status == 200
    assert payload["ok"] is True
    assert isinstance(payload["items"], list)
    assert payload["items"][0]["id"] == "leak"


def test_mcp_tool_and_run_schedule_now_record_counts(world: World) -> None:
    from app import ai_memory_background

    world.add("cold-point", "plain", user_id=_PROJECT, storage_tier="cold")
    result = ai_memory_mcp.memory_health_report(refresh=True)
    assert result["ok"] is True
    assert result["counts"]["cold"] == 1

    ran = ai_memory_background.run_schedule_now("health_report")
    assert ran["ok"] is True
    assert ran["text"].startswith("巡检 ")


def test_health_report_splits_active_and_history_counts(world: World) -> None:
    from app.ai_memory_search import memory_list

    world.add("active-global", "UNIQUE_BODY active global")
    world.add("cold-global", "UNIQUE_BODY cold global", storage_tier="cold")
    world.add("expired-global", "UNIQUE_BODY expired global", expiration_date="2000-01-01")
    world.add("hidden-global", "UNIQUE_BODY hidden global", superseded_by="active-global")
    world.add("private-global", "UNIQUE_BODY private global", sensitivity="private")
    world.add("staged-global", "UNIQUE_BODY staged global", staging=True)
    world.add("project-row", "UNIQUE_BODY project", user_id=_PROJECT, project="proj")

    report = health_report.build()
    listed = memory_list()

    assert report["ok"] is True
    assert "counts" in report and "items" in report and "eval_guard" in report
    assert set(report["active_counts"]) == set(report["counts"])
    assert set(report["history_counts"]) == set(report["counts"])
    assert report["counts"]["cold"] == 1
    assert report["counts"]["expired"] == 1
    assert report["counts"]["global_without_project"] >= 1
    assert report["active_counts"]["cold"] == 0
    assert report["active_counts"]["expired"] == 0
    listed_ids = {item["id"] for item in listed["results"]}
    assert listed["total"] == report["active_counts"]["global_without_project"]
    assert "active-global" in listed_ids
    assert "cold-global" not in listed_ids
    assert report["history_counts"]["global_without_project"] >= 4
    assert report["active_counts"]["global_without_project"] == 1
