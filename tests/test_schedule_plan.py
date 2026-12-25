"""Priority stagger plan: offsets are unique, ordered, and used by clocks/display."""

from __future__ import annotations

from datetime import datetime

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, schedule_plan, scheduler
from app.scheduler import Job, Outcome


def test_priority_offsets_are_unique_ordered_and_higher_priority_first() -> None:
    assert schedule_plan.slot_minutes() == schedule_plan.DEFAULT_STAGGER_MINUTES == 10
    offsets = [schedule_plan.stagger_seconds(key) for key in schedule_plan.PRIORITY]
    assert offsets == sorted(offsets)
    assert len(offsets) == len(set(offsets))
    assert offsets[0] == 0.0
    assert all(offset >= 0.0 for offset in offsets)
    assert all(
        offset - prev == 600.0
        for prev, offset in zip(offsets, offsets[1:], strict=False)
    )
    assert schedule_plan.stagger_seconds("unknown-job") == 0.0
    expected_wait = 3600 + schedule_plan.stagger_seconds("eval_answer")
    assert schedule_plan.wait_seconds("eval_answer", 3600) == expected_wait
    assert schedule_plan.wait_seconds("unknown-job", 30) == 30.0


def test_priority_places_skill_draft_right_after_ai_decision() -> None:
    order = list(schedule_plan.PRIORITY)

    assert order.index("skill_draft") == order.index("ai_decision") + 1
    assert order.index("ai_decision") == order.index("cross_scope") + 1
    assert order.index("ai_decision") > order.index("conflict_review")
    assert order.index("skill_draft") < order.index("workflow_review")
    assert schedule_plan.priority_index("skill_draft") > schedule_plan.priority_index(
        "ai_decision"
    )
    assert (
        schedule_plan.stagger_seconds("skill_draft")
        - schedule_plan.stagger_seconds("ai_decision")
        == 600.0
    )


def test_stagger_spacing_is_read_from_runtime_config_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "STAGGER_MINUTES", 4)
    assert schedule_plan.slot_minutes() == 4
    assert schedule_plan.stagger_seconds("backfill") == 240.0
    assert schedule_plan.stagger_seconds("health_check") == 480.0
    monkeypatch.setattr(rt, "STAGGER_MINUTES", 0)
    assert schedule_plan.stagger_seconds("purge") == 0.0
    assert schedule_plan.slot_step_minutes() == 1

    monkeypatch.setenv("AI_MEMORY_STAGGER_MINUTES", "5")
    try:
        rt.reload_operator_switches()
        assert rt.STAGGER_MINUTES == 5
        assert schedule_plan.slot_minutes() == 5
        assert schedule_plan.stagger_seconds("backfill") == 300.0
    finally:
        monkeypatch.delenv("AI_MEMORY_STAGGER_MINUTES", raising=False)
        rt.reload_operator_switches()
    assert rt.STAGGER_MINUTES == 10
    assert schedule_plan.slot_minutes() == 10


def test_schedules_payload_reads_stagger_from_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "STAGGER_MINUTES", 5)
    status, payload = dashboard._schedules_read()
    assert status == 200
    assert payload["stagger"]["value"] == 5
    assert payload["stagger"]["field"]["name"] == "stagger_minutes"
    backfill = next(item for item in payload["jobs"] if item["key"] == "backfill")
    assert "错峰 +5 分钟" in backfill["cadence"]


def test_schedule_next_uses_stagger_offsets_to_avoid_shared_next_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "EVAL_ANSWER", True)
    monkeypatch.setattr(rt, "GAP_CLUSTER", True)
    monkeypatch.setattr(rt, "CONFLICT_REVIEW", True)
    for key in ("eval_answer", "gap_cluster", "conflict_review"):
        setattr(rt, key.upper() + "_INTERVAL", 86400)
    last = "2026-12-20T12:00:00+08:00"
    now = datetime.fromisoformat("2026-12-21T12:00:00+08:00")
    nexts = [
        dashboard._schedule_next(key, last, now)
        for key in ("eval_answer", "gap_cluster", "conflict_review")
    ]
    assert len(set(nexts)) == 3
    for key, value in zip(("eval_answer", "gap_cluster", "conflict_review"), nexts, strict=True):
        wait = dashboard.timedelta(seconds=schedule_plan.stagger_seconds(key))
        expected = (now + wait).isoformat(timespec="minutes")
        assert value == expected

    status, payload = dashboard._schedules_read()
    assert status == 200
    for key in ("eval_answer", "gap_cluster", "conflict_review"):
        job = next(item for item in payload["jobs"] if item["key"] == key)
        assert f"错峰 +{dashboard._duration(schedule_plan.stagger_seconds(key))}" in job["cadence"]


def test_tick_adds_stagger_to_success_waits_and_arms_but_not_failures_or_continuations() -> None:
    deadlines = {"fake": 0.0}
    wait = 3600.0
    job = Job("eval_answer", lambda manual: Outcome(wait=wait), stamp="fake")
    scheduler.tick([job], deadlines, now=100.0, namespace=object())
    assert deadlines["fake"] == 100.0 + wait + schedule_plan.stagger_seconds("eval_answer")

    deadlines = {"fake": 0.0}
    job = Job("eval_answer", lambda manual: Outcome(ok=False, wait=300.0), stamp="fake")
    scheduler.tick([job], deadlines, now=100.0, namespace=object())
    assert deadlines["fake"] == 400.0

    deadlines = {"fake": 0.0}
    job = Job("tally", lambda manual: Outcome(wait=2.0), stamp="fake")
    scheduler.tick([job], deadlines, now=100.0, namespace=object())
    assert deadlines["fake"] == 102.0

    deadlines = {"fake": 0.0}
    job = Job(
        "backfill",
        lambda manual: Outcome(ok=True, wait=600.0),
        stamp="fake",
        arm_before=True,
        interval=lambda: 600.0,
    )
    scheduler.tick([job], deadlines, now=100.0, namespace=object())
    assert deadlines["fake"] == 100.0 + 600.0 + schedule_plan.stagger_seconds("backfill")
def test_schedule_rows_keep_fixed_clocks_and_shift_lower_priority_minutes() -> None:
    jobs = [
        {"key": "backup", "next_at": "2026-12-21T01:00+08:00"},
        {"key": "eval_feedback", "next_at": "2026-12-21T01:00+08:00"},
        {"key": "eval_answer", "next_at": "2026-12-22T00:05+08:00"},
        {"key": "health_report", "next_at": "2026-12-22T00:05+08:00"},
        {"key": "summary", "next_at": ""},
    ]
    dashboard._dedupe_next_times(jobs)
    by_key = {job["key"]: job["next_at"] for job in jobs}
    assert by_key["backup"] == "2026-12-21T01:00+08:00"
    assert by_key["eval_feedback"] == "2026-12-21T01:10+08:00"
    assert by_key["health_report"] == "2026-12-22T00:05+08:00"
    assert by_key["eval_answer"] == "2026-12-22T00:15+08:00"
    assert by_key["summary"] == ""
