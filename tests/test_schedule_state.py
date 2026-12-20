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


def test_record_writes_numbered_log_files(db: Path) -> None:
    start = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
    schedule_state.record("purge", "第一次", stats={"purged": 2}, at=start)
    schedule_state.record("purge", "第二次", ok=False, at=start + timedelta(minutes=5))

    directory = db.parent / "purge"
    assert sorted(path.name for path in directory.glob("*.json")) == [
        "1.json",
        "2.json",
    ]
    first = json.loads((directory / "1.json").read_text(encoding="utf-8"))
    assert first == {
        "id": 1,
        "job": "purge",
        "label": "自动清理",
        "at": "2026-12-20T08:00:00+00:00",
        "ok": True,
        "text": "第一次",
        "stats": {"purged": 2},
    }
    rows = schedule_state.logs("purge")
    assert [row["id"] for row in rows] == [2, 1]
    assert rows[0]["ok"] is False
    assert rows[0]["path"].endswith("purge/2.json")
    assert schedule_state.log("purge", 1)["text"] == "第一次"
    assert schedule_state.log("purge", 9) is None


def test_unknown_job_writes_no_log_directory(db: Path) -> None:
    schedule_state.record("nope", "不该落盘")
    assert not (db.parent / "nope").exists()
    assert schedule_state.logs("nope") == []
    assert schedule_state.log("nope", 1) is None


def test_record_keeps_only_the_json_file(db: Path) -> None:
    schedule_state.record("evolve", "只留文件")
    assert not db.exists()
    assert schedule_state.snapshot()["evolve"][0]["text"] == "只留文件"


def test_logs_keep_the_newest_files(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule_state, "LOG_RETENTION", 3)
    for index in range(5):
        schedule_state.record("cold", f"第 {index} 次")
    assert [row["id"] for row in schedule_state.logs("cold")] == [5, 4, 3]
    assert sorted(path.name for path in (db.parent / "cold").glob("*.json")) == [
        "3.json",
        "4.json",
        "5.json",
    ]
