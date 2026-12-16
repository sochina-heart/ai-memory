"""定时任务调度：记录、按钮入口与维护心跳的到期判断。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app import scheduler
from app.scheduler import Job, Outcome


@pytest.fixture()
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Collect every schedule_state.record call instead of writing SQLite rows."""
    rows: list[dict[str, Any]] = []

    def record(
        job: str,
        text: str,
        *,
        ok: bool = True,
        stats: Any = None,
        at: Any = None,
        path: Any = None,
    ) -> None:
        rows.append({"job": job, "text": text, "ok": ok, "stats": stats})

    monkeypatch.setattr(scheduler.schedule_state, "record", record)
    return rows


def test_call_records_one_row_for_the_key(records: list[dict[str, Any]]) -> None:
    job = Job("fake", lambda manual: Outcome(text="补 3 条", stats={"picked": 3}))

    outcome = scheduler.call(job, manual=False)

    assert outcome.text == "补 3 条"
    assert records == [{"job": "fake", "text": "补 3 条", "ok": True, "stats": {"picked": 3}}]


def test_call_skips_the_record_when_the_outcome_says_so(records: list[dict[str, Any]]) -> None:
    job = Job("fake", lambda manual: Outcome(text="归档 2 条", record=False))

    scheduler.call(job, manual=True)

    assert records == []


def test_run_now_refuses_an_unknown_key(records: list[dict[str, Any]]) -> None:
    assert scheduler.run_now("no-such-job") == {"ok": False, "text": "未知任务"}
    assert records == []


def test_run_now_returns_the_outcome_and_records_the_pass(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manuals: list[bool] = []

    def run(manual: bool) -> Outcome:
        manuals.append(manual)
        return Outcome(text="补 4 条", stats={"picked": 4})

    monkeypatch.setitem(scheduler.JOBS, "backfill", Job("backfill", run))

    assert scheduler.run_now("backfill") == {"ok": True, "text": "补 4 条"}
    assert manuals == [True]
    assert records == [{"job": "backfill", "text": "补 4 条", "ok": True, "stats": {"picked": 4}}]


def test_run_now_reports_a_failed_outcome(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = Job("purge", lambda manual: Outcome(ok=False, text="清理失败"))
    monkeypatch.setitem(scheduler.JOBS, "purge", job)

    assert scheduler.run_now("purge") == {"ok": False, "text": "清理失败"}
    assert records == [{"job": "purge", "text": "清理失败", "ok": False, "stats": None}]


def test_run_now_catches_a_raising_job(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(manual: bool) -> Outcome:
        raise RuntimeError("boom")

    monkeypatch.setitem(scheduler.JOBS, "backfill", Job("backfill", run))

    assert scheduler.run_now("backfill") == {"ok": False, "text": "运行失败，详见日志"}
    assert records == [{"job": "backfill", "text": "手动运行失败", "ok": False, "stats": None}]


def test_tick_skips_a_disabled_job() -> None:
    calls: list[bool] = []
    pulls: list[float] = []
    deadlines = {"fake": 0.0}

    def run(manual: bool) -> Outcome:
        calls.append(manual)
        return Outcome(ran=True)

    job = Job(
        "fake",
        run,
        enabled=lambda: False,
        stamp="fake",
        pull=pulls.append,
    )

    same, ran = scheduler.tick([job], deadlines, now=100.0, namespace=object())

    assert same is deadlines
    assert calls == []
    assert pulls == []
    assert deadlines == {"fake": 0.0}
    assert ran is False


def test_tick_pulls_before_the_due_check() -> None:
    calls: list[bool] = []
    pulls: list[float] = []
    deadlines = {"fake": 500.0}

    def run(manual: bool) -> Outcome:
        calls.append(manual)
        return Outcome()

    job = Job("fake", run, stamp="fake", pull=pulls.append)

    scheduler.tick([job], deadlines, now=400.0, namespace=object())

    assert pulls == [400.0]
    assert calls == []
    assert deadlines == {"fake": 500.0}


def test_tick_skips_a_job_whose_deadline_is_ahead() -> None:
    calls: list[bool] = []
    deadlines = {"fake": 401.0}

    def run(manual: bool) -> Outcome:
        calls.append(manual)
        return Outcome(ran=True, wait=1.0)

    job = Job("fake", run, stamp="fake")

    _, ran = scheduler.tick([job], deadlines, now=400.0, namespace=object())

    assert calls == []
    assert deadlines == {"fake": 401.0}
    assert ran is False


def test_tick_runs_a_job_whose_deadline_is_now() -> None:
    calls: list[bool] = []
    deadlines = {"fake": 400.0}

    def run(manual: bool) -> Outcome:
        calls.append(manual)
        return Outcome()

    job = Job("fake", run, stamp="fake")

    scheduler.tick([job], deadlines, now=400.0, namespace=object())

    assert calls == [False]


def test_tick_reads_and_writes_a_namespace_deadline() -> None:
    calls: list[bool] = []
    namespace = SimpleNamespace(_fake_next=500.0)

    def run(manual: bool) -> Outcome:
        calls.append(manual)
        return Outcome(wait=25.0)

    job = scheduler.Job("fake", run, namespace_attr="_fake_next")

    scheduler.tick([job], {}, now=400.0, namespace=namespace)
    assert calls == []
    assert namespace._fake_next == 500.0

    scheduler.tick([job], {}, now=500.0, namespace=namespace)
    assert calls == [False]
    assert namespace._fake_next == 525.0


def test_tick_arms_before_the_run_and_keeps_the_interval_on_success() -> None:
    deadlines = {"fake": 0.0}
    armed: list[float] = []

    def run(manual: bool) -> Outcome:
        armed.append(deadlines["fake"])
        return Outcome(text="补 1 条", ran=True, wait=5.0)

    job = Job("fake", run, stamp="fake", arm_before=True, interval=lambda: 60.0)

    scheduler.tick([job], deadlines, now=100.0, namespace=object())
    assert armed == [160.0]
    assert deadlines == {"fake": 160.0}

    scheduler.tick([job], deadlines, now=110.0, namespace=object())
    assert armed == [160.0]


def test_tick_replaces_the_armed_deadline_when_the_pass_fails() -> None:
    deadlines = {"fake": 0.0}

    job = Job(
        "fake",
        lambda manual: Outcome(ok=False, text="补蒸馏失败", wait=30.0),
        stamp="fake",
        arm_before=True,
        interval=lambda: 60.0,
    )

    scheduler.tick([job], deadlines, now=100.0, namespace=object())

    assert deadlines == {"fake": 130.0}


def test_tick_sets_the_deadline_from_the_outcome_wait() -> None:
    deadlines = {"fake": 10.0}
    job = Job("fake", lambda manual: Outcome(wait=45.0), stamp="fake")

    scheduler.tick([job], deadlines, now=100.0, namespace=object())

    assert deadlines == {"fake": 145.0}


def test_tick_leaves_the_deadline_when_wait_is_none() -> None:
    deadlines = {"fake": 10.0}
    job = Job("fake", lambda manual: Outcome(text="巡检 7 条", wait=None), stamp="fake")

    scheduler.tick([job], deadlines, now=100.0, namespace=object())

    assert deadlines == {"fake": 10.0}


def test_tick_passes_manual_false() -> None:
    manuals: list[bool] = []

    def run(manual: bool) -> Outcome:
        manuals.append(manual)
        return Outcome()

    scheduler.tick([Job("fake", run)], {}, now=100.0, namespace=object())

    assert manuals == [False]


def test_tick_reports_ran_when_a_pass_did_work() -> None:
    quiet = Job("quiet", lambda manual: Outcome(ran=False))
    busy = Job("busy", lambda manual: Outcome(ran=True))

    _, ran = scheduler.tick([quiet], {}, now=100.0, namespace=object())
    assert ran is False

    _, ran = scheduler.tick([quiet, busy], {}, now=100.0, namespace=object())
    assert ran is True


def test_tick_propagates_a_raising_job() -> None:
    def run(manual: bool) -> Outcome:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        scheduler.tick([Job("fake", run)], {}, now=100.0, namespace=object())
