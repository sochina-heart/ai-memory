"""统一 04:00 备份调度：四类开关、同周期重试与跨日状态重置。"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app.backup import BackupError
from tests.fakes import _patch_hub

KINDS = ("memory", "qdrant", "state", "graphiti")


def _runner(
    kind: str, calls: list[str], *, fail: bool = False, day: str = "20270101"
):
    def run(reason: str) -> dict[str, Any]:
        del reason
        calls.append(kind)
        if fail:
            raise BackupError(f"test {kind} upload failed")
        return {
            "name": f"dev-{kind}-{day}T040000Z.tar.gz",
            "bytes": 16,
            "remote": "",
            "target": "local",
        }

    return run


def _patch_suite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runners: dict[str, Any],
) -> Path:
    _patch_hub(monkeypatch, "BACKUP_AT", (4, 0))
    for name in ("BACKUP_MEMORY", "BACKUP_QDRANT", "BACKUP_STATE_ARCHIVE", "BACKUP_GRAPHITI"):
        _patch_hub(monkeypatch, name, True)
    state = tmp_path / "backup-suite-state.json"
    monkeypatch.setattr(bg, "_backup_suite_state_path", lambda: state)
    monkeypatch.setattr(bg, "_BACKUP_RUNNERS", runners)
    monkeypatch.setattr(bg.schedule_state, "record", lambda *args, **kwargs: None)
    return state


class _Clock(datetime):
    current = datetime(2027, 1, 1, 4, 0)

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        aware = cls.current.replace(tzinfo=tz) if tz is not None else cls.current
        return aware


def test_default_daily_backup_time_is_04_00_and_all_four_kinds_enabled() -> None:
    env = dict(os.environ)
    env.pop("AI_MEMORY_BACKUP_AT", None)
    for name in list(env):
        if name.startswith("AI_MEMORY_BACKUP_") and name not in {"AI_MEMORY_BACKUP_CA_FILE"}:
            env.pop(name)
    env["AI_MEMORY_SECRETS_OVERLAY"] = "0"
    env["AI_MEMORY_ORIGIN"] = "test"
    code = (
        "from app import ai_memory_runtime as rt; "
        "print(rt.BACKUP_AT, rt.BACKUP_MEMORY, rt.BACKUP_QDRANT, "
        "rt.BACKUP_STATE_ARCHIVE, rt.BACKUP_GRAPHITI, rt.BACKUP.keep)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.strip() == "(4, 0) True True True True 5"


def test_switches_skip_disabled_kinds_in_unified_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    runners = {kind: _runner(kind, calls) for kind in KINDS}
    _patch_suite(monkeypatch, tmp_path, runners)
    _patch_hub(monkeypatch, "BACKUP_MEMORY", False)
    _patch_hub(monkeypatch, "BACKUP_QDRANT", False)
    _patch_hub(monkeypatch, "BACKUP_GRAPHITI", False)

    assert bg._scheduled_backup("scheduled") is True

    assert calls == ["state"]
    state = bg._load_backup_suite_state(tmp_path / "backup-suite-state.json")
    assert state["key"].endswith(":04:00")
    assert list(state["kinds"]) == ["state"]
    assert state["kinds"]["state"]["name"] == "dev-state-20270101T040000Z.tar.gz"


def test_same_slot_retries_only_failed_kinds_and_keeps_successful_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    runners = {kind: _runner(kind, calls, fail=kind == "qdrant") for kind in KINDS}
    state = _patch_suite(monkeypatch, tmp_path, runners)

    assert bg._scheduled_backup("scheduled") is False
    assert calls == list(KINDS)
    first = bg._load_backup_suite_state(state)
    assert first["kinds"]["qdrant"]["ok"] is False
    assert all(first["kinds"][kind]["ok"] is True for kind in KINDS if kind != "qdrant")

    calls.clear()
    runners["qdrant"] = _runner("qdrant", calls)
    assert bg._scheduled_backup("scheduled") is True
    assert calls == ["qdrant"]

    final = bg._load_backup_suite_state(state)
    assert set(final["kinds"]) == set(KINDS)
    assert all(item["ok"] is True for item in final["kinds"].values())


def test_next_day_resets_suite_state_and_runs_all_kinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []
    runners = {kind: _runner(kind, calls, day="20270101") for kind in KINDS}
    state = _patch_suite(monkeypatch, tmp_path, runners)
    monkeypatch.setattr(bg, "datetime", _Clock)

    _Clock.current = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
    assert bg._scheduled_backup("scheduled") is True
    assert calls == list(KINDS)

    calls.clear()
    for kind in KINDS:
        runners[kind] = _runner(kind, calls, day="20270102")
    _Clock.current = datetime(2027, 1, 2, 4, 0, tzinfo=UTC)
    assert bg._scheduled_backup("scheduled") is True

    assert calls == list(KINDS)
    document = bg._load_backup_suite_state(state)
    assert document["key"] == "daily:2027-01-02:04:00"
    assert document["kinds"]["qdrant"]["name"] == "dev-qdrant-20270102T040000Z.tar.gz"
