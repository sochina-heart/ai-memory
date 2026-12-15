"""定时任务运行记录：每类任务只留最近几条，老状态文件能补上第一次显示。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import schedule_state


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "ai-memory.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", path)
    return path


def test_record_keeps_only_the_newest_rows(db: Path) -> None:
    start = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
    for index in range(7):
        schedule_state.record("evolve", f"第 {index} 次", at=start + timedelta(minutes=index))
    rows = schedule_state.snapshot()["evolve"]
    assert len(rows) == schedule_state.RETENTION
    assert rows[0]["text"] == "第 6 次"
    assert rows[-1]["text"] == "第 2 次"


def test_unknown_job_is_ignored(db: Path) -> None:
    schedule_state.record("nope", "不该入表")
    assert schedule_state.snapshot()["evolve"] == []


def test_failed_run_is_recorded_as_failed(db: Path) -> None:
    schedule_state.record("backup", "失败", ok=False)
    last = schedule_state.latest(schedule_state.snapshot(), "backup")
    assert last is not None and last["ok"] is False


def test_triage_falls_back_to_its_own_state_file(db: Path, tmp_path: Path) -> None:
    (db.parent / "triage-state.json").write_text(
        json.dumps({"last_run": "2026-12-13", "pending": 38, "counts": {"suggest": 38}}),
        encoding="utf-8",
    )
    last = schedule_state.latest({}, "triage")
    assert last is not None
    assert last["at"] == "2026-12-13T04:30:00"
    assert "38 待审" in last["text"]


def test_records_win_over_the_old_state_file(db: Path) -> None:
    (db.parent / "triage-state.json").write_text(
        json.dumps({"last_run": "2026-12-01"}), encoding="utf-8"
    )
    schedule_state.record("triage", "1 待审 · 处置 0")
    last = schedule_state.latest(schedule_state.snapshot(), "triage")
    assert last is not None and last["text"] == "1 待审 · 处置 0"
