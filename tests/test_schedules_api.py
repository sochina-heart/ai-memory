"""定时任务页接口：任务清单、参数校验、手动运行的未知任务。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, dedupe_backfill, schedule_state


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
        "dedupe_scan",
        "dedupe_review",
        "tag_suggest",
        "entity_align",
        "pii_suggest",
        "fact_audit",
        "tuning_suggest",
        "gap_questions",
        "cross_scope",
        "summary",
        "backup",
        "eval_recall",
        "eval_feedback",
        "eval_answer",
        "rewrite_eval",
        "injection_eval",
        "gap_cluster",
        "conflict_review",
        "ai_decision",
        "skill_draft",
    ]


def test_each_job_carries_its_own_knobs(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    triage = next(job for job in payload["jobs"] if job["key"] == "triage")
    names = [field["name"] for field in triage["fields"]]
    assert names == [
        "triage_interval",
        "triage_buckets",
        "triage_limit",
        "triage_suggest_confidence",
        "triage_llm_review",
        "triage_llm_limit",
        "triage_llm_batch",
        "triage_llm_timeout_ms",
    ]
    assert triage["values"]["triage_interval"] == 7200
    assert triage["values"]["triage_llm_review"] is rt.TRIAGE_LLM_REVIEW
    assert triage["values"]["triage_llm_limit"] == rt.TRIAGE_LLM_LIMIT
    assert triage["values"]["triage_llm_batch"] == rt.TRIAGE_LLM_BATCH
    assert triage["values"]["triage_llm_timeout_ms"] == rt.TRIAGE_LLM_TIMEOUT_MS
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


def test_dedupe_scan_config_refuses_an_unknown_field(db: Path) -> None:
    status, payload = dashboard._schedules_config(
        {
            "key": "dedupe_scan",
            "values": {"dedupe_scan_interval": 7200, "bogus": 1},
        }
    )
    assert status == 400
    assert payload["ok"] is False
    assert "bogus" in payload["error"]


def test_run_reports_the_result(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dashboard, "run_schedule_now", lambda key: {"ok": True, "text": f"跑了 {key}"}
    )
    status, payload = dashboard._schedules_run({"key": "cold"})
    assert status == 200
    assert payload["ran"] == {"key": "cold", "ok": True, "text": "跑了 cold"}
    assert payload["ok"] is True


def test_ai_decision_job_lists_interval_limit_and_confidence(db: Path) -> None:
    status, payload = dashboard._schedules_read()
    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "ai_decision")
    assert job["label"] == "AI 决策汇总"
    assert job["group"] == "审核"
    assert job["switch"] == "ai_decision"
    assert [field["name"] for field in job["fields"]] == [
        "ai_decision_interval",
        "ai_decision_limit",
        "ai_decision_confidence",
    ]
    assert job["values"] == {
        "ai_decision_interval": rt.AI_DECISION_INTERVAL,
        "ai_decision_limit": rt.AI_DECISION_LIMIT,
        "ai_decision_confidence": rt.AI_DECISION_CONFIDENCE,
    }
    assert "高影响项只进待复核清单" in job["cadence"]
    assert job["enabled"] is bool(rt.AI_DECISION)


def test_dedupe_scan_job_lists_switch_knobs_and_cadence(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_scan")
    assert job["label"] == "存量近重"
    assert job["group"] == "审核"
    assert job["switch"] == "dedupe_scan"
    assert job["enabled"] is True
    assert [field["name"] for field in job["fields"]] == [
        "dedupe_scan_interval",
        "dedupe_auto_merge",
    ]
    assert job["values"] == {
        "dedupe_scan_interval": rt.DEDUPE_SCAN_INTERVAL,
        "dedupe_auto_merge": rt.DEDUPE_AUTO_MERGE,
    }
    assert "写入候选" in job["cadence"]
    assert "不自动合并" in job["cadence"]
    assert job["next_at"]
    assert job["running"] is False


def test_dedupe_review_job_lists_switch_interval_and_cadence(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_review")
    assert job["label"] == "近重 AI 预审"
    assert job["group"] == "审核"
    assert job["switch"] == "dedupe_review"
    assert job["enabled"] is bool(rt.DEDUPE_REVIEW)
    assert [field["name"] for field in job["fields"]] == ["dedupe_review_interval"]
    assert job["values"] == {"dedupe_review_interval": rt.DEDUPE_REVIEW_INTERVAL}
    assert "只出建议不合并" in job["cadence"]
    assert job["running"] is False


def test_dedupe_scan_cadence_says_auto_merge_when_it_is_on(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "DEDUPE_AUTO_MERGE", True)
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_scan")
    assert "自动合并包含对" in job["cadence"]
    assert "不自动合并" not in job["cadence"]


def test_schedules_payload_marks_dedupe_scan_running_while_scanning(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dedupe_backfill, "scanning", lambda: True)

    _status, payload = dashboard._schedules_read()

    flags = {job["key"]: job["running"] for job in payload["jobs"]}
    assert flags["dedupe_scan"] is True
    assert [key for key, running in flags.items() if running] == ["dedupe_scan"]


def test_run_route_reports_the_started_scan_and_no_finished_row(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dedupe_backfill, "scanning", lambda: True)
    monkeypatch.setattr(
        dashboard,
        "run_schedule_now",
        lambda key: {"ok": True, "text": "扫描已开始"},
    )

    status, payload = dashboard._schedules_run({"key": "dedupe_scan"})

    assert status == 200
    assert payload["ran"] == {"key": "dedupe_scan", "ok": True, "text": "扫描已开始"}
    assert payload["ok"] is True
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_scan")
    assert job["running"] is True
    assert job["last"] is None
    assert schedule_state.snapshot(path=db)["dedupe_scan"] == []


def test_run_route_surfaces_a_refused_scan(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dashboard,
        "run_schedule_now",
        lambda key: {"ok": False, "text": "扫描进行中"},
    )

    status, payload = dashboard._schedules_run({"key": "dedupe_scan"})

    assert status == 200
    assert payload["ok"] is False
    assert payload["error"] == "扫描进行中"
    assert payload["ran"] == {"key": "dedupe_scan", "ok": False, "text": "扫描进行中"}


def test_logs_route_lists_newest_files(db: Path) -> None:
    schedule_state.record("purge", "清理 3 条", stats={"purged": 3})

    status, payload = dashboard._schedules_logs({"key": "purge"})

    assert status == 200
    assert payload["label"] == "自动清理"
    record = payload["records"][0]
    assert record["id"] == 1
    assert record["text"] == "清理 3 条"
    assert record["stats"] == {"purged": 3}
    assert record["path"].endswith("purge/1.json")


def test_log_route_reads_one_file(db: Path) -> None:
    schedule_state.record("purge", "清理 3 条")

    status, payload = dashboard._schedules_log({"key": "purge", "id": "1"})

    assert status == 200
    assert payload["record"]["text"] == "清理 3 条"
    assert payload["record"]["job"] == "purge"


def test_log_routes_refuse_bad_input(db: Path) -> None:
    status, payload = dashboard._schedules_logs({"key": "nope"})
    assert status == 400
    assert payload["ok"] is False

    status, _payload = dashboard._schedules_log({"key": "purge", "id": "x"})
    assert status == 400

    status, _payload = dashboard._schedules_log({"key": "purge", "id": "9"})
    assert status == 404


def test_review_job_shows_the_five_minute_sweep(db: Path) -> None:
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "review")
    assert job["next_at"]
    assert "T" in job["next_at"]


def test_review_job_has_no_next_run_when_ttl_is_off(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_TTL_HOURS", 0.0)

    _status, payload = dashboard._schedules_read()

    job = next(item for item in payload["jobs"] if item["key"] == "review")
    assert job["next_at"] == ""


def test_conflict_review_job_lists_archive_knobs_and_cadence(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", False)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.5)
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "conflict_review")
    assert [field["name"] for field in job["fields"]] == [
        "conflict_review_interval",
        "conflict_review_limit",
        "conflict_archive_low",
        "conflict_archive_low_score",
        "conflict_archive_low_layer_score",
    ]
    assert job["values"]["conflict_archive_low"] is False
    assert job["values"]["conflict_archive_low_score"] == pytest.approx(0.8)
    assert job["values"]["conflict_archive_low_layer_score"] == pytest.approx(0.5)
    assert "只出建议" in job["cadence"]
    assert "归档" not in job["cadence"]

    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.75)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.45)
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "conflict_review")
    assert "低分 < 0.75 归档" in job["cadence"]
    assert "跨层 < 0.45" in job["cadence"]
    assert "只出建议" not in job["cadence"]
