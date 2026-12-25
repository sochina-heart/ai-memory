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


# --- 存量近重：按钮只负责开始，扫描线程自己记录 ------------------------------


def test_dedupe_scan_button_starts_the_scan_without_writing_a_run(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    starts: list[bool] = []
    passes: list[bool] = []

    def start_scheduled() -> dict[str, Any]:
        starts.append(True)
        return {"ok": True, "text": "扫描已开始"}

    def scheduled_pass() -> dict[str, Any]:
        passes.append(True)
        return {"ok": True, "examined": 3, "failures": 0, "pairs": 1, "stored": 1}

    monkeypatch.setattr(dedupe_backfill, "start_scheduled", start_scheduled)
    monkeypatch.setattr(dedupe_backfill, "scheduled_pass", scheduled_pass)

    assert scheduler.run_now("dedupe_scan") == {"ok": True, "text": "扫描已开始"}
    assert starts == [True]
    assert passes == []
    # 扫描线程还没结束，这一刻不该有 schedule_run 行。
    assert records == []


def test_dedupe_scan_button_records_an_immediate_failure(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    monkeypatch.setattr(
        dedupe_backfill,
        "start_scheduled",
        lambda: {"ok": False, "error": "扫描进行中"},
    )

    assert scheduler.run_now("dedupe_scan") == {"ok": False, "text": "扫描进行中"}
    assert records == [{"job": "dedupe_scan", "text": "扫描进行中", "ok": False, "stats": None}]


def test_dedupe_scan_button_falls_back_to_a_generic_failure_text(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    monkeypatch.setattr(dedupe_backfill, "start_scheduled", lambda: {"ok": False})

    assert scheduler.run_now("dedupe_scan") == {"ok": False, "text": "存量近重扫描失败"}
    assert records == [
        {"job": "dedupe_scan", "text": "存量近重扫描失败", "ok": False, "stats": None}
    ]


def test_dedupe_scan_clock_waits_for_the_pass_and_records_the_sentence(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    result = {
        "ok": True,
        "examined": 7,
        "failures": 0,
        "pairs": 2,
        "stored": 2,
        "merged": 0,
        "skipped": 0,
        "failed": 0,
        "truncated": False,
        "auto_merge": False,
    }
    calls: list[str] = []

    def scheduled_pass() -> dict[str, Any]:
        calls.append("pass")
        return result

    monkeypatch.setattr(dedupe_backfill, "scheduled_pass", scheduled_pass)
    monkeypatch.setattr(
        dedupe_backfill,
        "start_scheduled",
        lambda: pytest.fail("定时一轮不该走按钮入口"),
    )

    outcome = scheduler.invoke("dedupe_scan", manual=False)

    assert calls == ["pass"]
    assert outcome.ok is True
    assert "扫描 7 条" in outcome.text
    assert "候选 2 对" in outcome.text
    assert "写入 2" in outcome.text
    assert outcome.wait == float(scheduler.rt.DEDUPE_SCAN_INTERVAL)
    assert records == [
        {"job": "dedupe_scan", "text": outcome.text, "ok": True, "stats": outcome.stats}
    ]


def test_dedupe_scan_clock_records_a_failed_pass(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    monkeypatch.setattr(
        dedupe_backfill,
        "scheduled_pass",
        lambda: {"ok": False, "error": "扫描进行中"},
    )

    outcome = scheduler.invoke("dedupe_scan", manual=False)

    assert outcome.ok is False
    assert outcome.text == "扫描进行中"
    assert records == [{"job": "dedupe_scan", "text": "扫描进行中", "ok": False, "stats": None}]


def test_dedupe_scan_job_follows_the_runtime_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    job = scheduler.JOBS["dedupe_scan"]

    monkeypatch.setattr(scheduler.rt, "DEDUPE_SCAN", True)
    assert job.enabled() is True

    monkeypatch.setattr(scheduler.rt, "DEDUPE_SCAN", False)
    assert job.enabled() is False


def test_dedupe_scan_run_now_lets_the_worker_write_the_finished_row(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from app import dedupe_backfill, schedule_state

    db = scheduler.rt.BACKUP_HISTORY_DB
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(dedupe_backfill, "_BUSY", False)
    monkeypatch.setattr(dedupe_backfill, "_THREAD", None)

    def slow_scan(**_kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台扫描"
        return {
            "ok": True,
            "examined": 3,
            "failures": 0,
            "pairs": [],
            "truncated": False,
        }

    monkeypatch.setattr(dedupe_backfill, "scan", slow_scan)

    assert scheduler.run_now("dedupe_scan") == {"ok": True, "text": "扫描已开始"}
    assert entered.wait(5.0)
    # 线程还没扫完，这一刻没有 schedule_run 行。
    assert schedule_state.snapshot(path=db)["dedupe_scan"] == []

    release.set()
    thread = dedupe_backfill._THREAD
    assert thread is not None
    thread.join(10.0)
    assert not thread.is_alive(), "后台扫描线程没有在超时前结束"

    rows = schedule_state.snapshot(path=db)["dedupe_scan"]
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert "扫描 3 条" in rows[0]["text"]
    assert "候选 0 对" in rows[0]["text"]
    assert "写入 0" in rows[0]["text"]
    assert dedupe_backfill.scanning() is False


def test_dedupe_scan_run_now_records_a_missing_qdrant_immediately(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import dedupe_backfill

    monkeypatch.setattr(scheduler.rt, "QDRANT_CLIENT", None)
    monkeypatch.setattr(dedupe_backfill, "_BUSY", False)
    monkeypatch.setattr(dedupe_backfill, "_THREAD", None)

    assert scheduler.run_now("dedupe_scan") == {
        "ok": False,
        "text": "dedupe scan requires Qdrant",
    }
    assert records == [
        {
            "job": "dedupe_scan",
            "text": "dedupe scan requires Qdrant",
            "ok": False,
            "stats": None,
        }
    ]
    assert dedupe_backfill._THREAD is None


# --- 技能草稿：时钟只问到期，按钮只负责开始，记录由草稿线程自己写 ------------


def test_skill_draft_clock_asks_the_module_whether_it_is_due(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import skill_drafts

    due: list[bool] = []
    monkeypatch.setattr(skill_drafts, "maybe_due", lambda: due.append(True))
    monkeypatch.setattr(
        skill_drafts,
        "start",
        lambda: pytest.fail("定时一轮不该走按钮入口"),
    )

    outcome = scheduler.invoke("skill_draft", manual=False)

    assert due == [True]
    assert outcome.ok is True
    assert outcome.record is False
    assert records == []


def test_skill_draft_button_starts_the_pass_and_records_nothing(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import skill_drafts

    monkeypatch.setattr(
        skill_drafts,
        "start",
        lambda: {"ok": True, "text": "技能草稿已开始"},
    )

    assert scheduler.run_now("skill_draft") == {"ok": True, "text": "技能草稿已开始"}
    assert records == []


def test_skill_draft_button_surfaces_a_refused_start(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import skill_drafts

    monkeypatch.setattr(skill_drafts, "start", lambda: {"ok": False, "error": "技能草稿进行中"})

    assert scheduler.run_now("skill_draft") == {"ok": False, "text": "技能草稿进行中"}
    # 拒绝启动不留运行记录：这一轮根本没跑。
    assert records == []


def test_skill_draft_button_falls_back_to_a_generic_failure_text(
    records: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import skill_drafts

    monkeypatch.setattr(skill_drafts, "start", lambda: {"ok": False})

    assert scheduler.run_now("skill_draft") == {"ok": False, "text": "技能草稿失败"}
    assert records == []


def test_skill_draft_job_follows_the_runtime_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    job = scheduler.JOBS["skill_draft"]

    monkeypatch.setattr(scheduler.rt, "SKILL_DRAFT", True)
    assert job.enabled() is True

    monkeypatch.setattr(scheduler.rt, "SKILL_DRAFT", False)
    assert job.enabled() is False
