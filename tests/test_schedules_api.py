"""定时任务页接口：任务清单、参数校验、手动运行的未知任务。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import dashboard


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ai-memory.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", path)
    return path


def test_all_eight_jobs_are_listed(db: Path) -> None:
    status, payload = dashboard._schedules_read()
    assert status == 200
    keys = [job["key"] for job in payload["jobs"]]
    assert keys == [
        "backfill",
        "evolve",
        "cold",
        "purge",
        "workflow_review",
        "tally",
        "health_report",
        "health_check",
        "review",
        "triage",
        "summary",
        "backup",
        "eval_recall",
        "eval_feedback",
    ]


def test_each_job_carries_its_own_knobs(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    triage = next(job for job in payload["jobs"] if job["key"] == "triage")
    names = [field["name"] for field in triage["fields"]]
    assert names == ["triage_interval", "triage_buckets", "triage_limit"]
    assert triage["values"]["triage_interval"] == 7200
    assert triage["enabled"] is True
    assert "2 小时" in triage["cadence"]
    for bucket in rt.TRIAGE_BUCKETS:
        assert bucket in triage["cadence"]
    assert "04:30" not in triage["cadence"]
    assert triage["next_at"]
    assert "T" in triage["next_at"]


def test_health_check_job_lists_interval_and_schedule_page_fields(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "health_check")
    assert job["label"] == "服务健康检查"
    assert job["group"] == "维护"
    assert job["switch"] is None
    assert job["enabled"] is True
    assert [field["name"] for field in job["fields"]] == ["health_check_interval"]
    assert job["values"] == {"health_check_interval": rt.HEALTH_CHECK_INTERVAL}
    assert "memory_health" in job["cadence"]
    assert job["next_at"]


def test_backfill_has_no_switch(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    backfill = next(job for job in payload["jobs"] if job["key"] == "backfill")
    assert backfill["switch"] is None
    assert backfill["enabled"] is True
    assert backfill["next_at"] == "" or "+" in backfill["next_at"]


def test_unknown_job_is_refused(db: Path) -> None:
    assert dashboard._schedules_run({"key": "nope"})[0] == 400
    assert dashboard._schedules_config({"key": "nope", "values": {"x": 1}})[0] == 400


def test_values_must_belong_to_the_job(db: Path) -> None:
    status, payload = dashboard._schedules_config(
        {"key": "evolve", "values": {"cold_interval": 60}}
    )
    assert status == 400
    assert "cold_interval" in payload["error"]


def test_run_reports_the_result(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dashboard, "run_schedule_now", lambda key: {"ok": True, "text": f"跑了 {key}"}
    )
    status, payload = dashboard._schedules_run({"key": "cold"})
    assert status == 200
    assert payload["ran"] == {"key": "cold", "ok": True, "text": "跑了 cold"}
    assert payload["ok"] is True
