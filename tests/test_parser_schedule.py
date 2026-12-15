"""Clock slots for parser profiles: arming, catch-up ticks, and immediate runs."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import audit_log, doc_ingest_history, document_ingest, parser_schedule, secret_store
from app.secret_store import SecretStore


@pytest.fixture()
def schedule_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    monkeypatch.setattr(
        secret_store,
        "open_default",
        lambda: SecretStore.open(database, "wrapping-key-for-tests"),
    )
    opened = SecretStore.open(database, "wrapping-key-for-tests")
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    yield opened
    opened.close()


@pytest.fixture(autouse=True)
def _clear_schedule_events() -> Any:
    rt._PARSER_SCHEDULE_STOP.clear()
    rt._PARSER_SCHEDULE_WAKE.clear()
    yield
    rt._PARSER_SCHEDULE_STOP.clear()
    rt._PARSER_SCHEDULE_WAKE.clear()


def _local(hour: int, minute: int = 0) -> datetime:
    return (
        datetime.now()
        .astimezone()
        .replace(
            year=2026,
            month=12,
            day=8,
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
    )


def _patch_clock(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(parser_schedule, "datetime", Clock)


def _save(store: SecretStore, name: str, directory: Path, **extra: Any) -> None:
    public = {
        "strategy": "heading",
        "doc_dir": str(directory),
        "suffixes": "md",
        **extra,
    }
    store.save("parser", name, public, {}, select=False)


def _slot(name: str) -> str | None:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        row = connection.execute(
            "SELECT slot_date FROM parser_schedule_slot WHERE profile = ?", (name,)
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else str(row["slot_date"])


def _run_at(name: str) -> str | None:
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        row = connection.execute(
            "SELECT run_at FROM parser_schedule_slot WHERE profile = ?", (name,)
        ).fetchone()
    finally:
        connection.close()
    return None if row is None else str(row["run_at"])


class _Ingest:
    def __init__(self, *, result: dict[str, Any] | None = None, error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self.result = result if result is not None else {"ok": True, "ingest_id": 11}
        self.error = error

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return dict(self.result)


def _busy(name: str, directory: Path) -> None:
    doc_ingest_history.start_scan(
        rt.BACKUP_HISTORY_DB,
        started_at=_local(9),
        strategy="heading",
        doc_dir=str(directory),
        project="",
        files=0,
        added=0,
        updated=0,
        skipped=0,
        deleted=0,
        rejected=0,
        error="",
        pending=1,
        items=[],
        profile=name,
        trigger="manual",
    )


def _tick(monkeypatch: pytest.MonkeyPatch) -> None:
    rt._PARSER_SCHEDULE_STOP.clear()
    rt._PARSER_SCHEDULE_WAKE.clear()

    def stop_after_one_wait(seconds: float) -> bool:
        del seconds
        rt._PARSER_SCHEDULE_STOP.set()
        return True

    monkeypatch.setattr(parser_schedule, "_wait", stop_after_one_wait)
    parser_schedule.loop()


def test_next_fire_waits_until_tomorrow_once_the_slot_is_consumed() -> None:
    now = _local(8)

    tomorrow = parser_schedule.next_fire(now, "09:00", now.date().isoformat())
    assert tomorrow == now.replace(hour=9, minute=0) + timedelta(days=1)

    reached = parser_schedule.next_fire(_local(10), "09:00", "")
    assert reached == _local(10).replace(hour=9, minute=0) + timedelta(days=1)

    upcoming = parser_schedule.next_fire(now, "09:00", "")
    assert upcoming == now.replace(hour=9, minute=0)
    assert (upcoming.second, upcoming.microsecond) == (0, 0)


def test_remember_arms_today_after_the_time_and_leaves_it_blank_before(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _patch_clock(monkeypatch, _local(18))
    today = _local(18).date().isoformat()

    for name, mode, clock in (
        ("after", "daily", "09:00"),
        ("once-after", "once", "09:00"),
        ("before", "daily", "23:00"),
        ("legacy", "", "09:00"),
        ("seconds", "daily", "09:00:30"),
    ):
        _save(schedule_store, name, directory, run_mode=mode, run_at=clock)
        parser_schedule.remember(name, clock, wake_loop=False, run_mode=mode)

    assert _slot("after") == today
    assert _slot("once-after") == today
    assert _slot("before") == ""
    assert _slot("legacy") == today
    assert _run_at("seconds") == "09:00"


def test_remember_drops_the_slot_for_now_empty_or_invalid_time(
    schedule_store: SecretStore, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "p", directory, run_mode="daily", run_at="09:00")
    parser_schedule.remember("p", "09:00", wake_loop=False, run_mode="daily")
    assert _slot("p") is not None

    for mode, clock in (("now", "09:00"), ("", "abc"), ("daily", "abc")):
        parser_schedule.remember("p", clock, wake_loop=False, run_mode=mode)
        assert _slot("p") is None


def test_tick_scans_a_due_slot_with_the_profile_settings_and_marks_today(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(
        schedule_store,
        "p",
        directory,
        run_mode="daily",
        run_at="09:00",
        strategy="fixed",
        suffixes="txt",
    )
    parser_schedule._upsert("p", "09:00", "", _local(8))
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)

    assert fake.calls == [
        {
            "strategy": "fixed",
            "doc_dir": str(directory),
            "suffixes": "txt",
            "profile": "p",
            "trigger": "schedule",
        }
    ]
    assert _slot("p") == _local(10).date().isoformat()

    _tick(monkeypatch)
    assert len(fake.calls) == 1


def test_tick_marks_today_even_when_the_scan_raises(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "p", directory, run_mode="daily", run_at="09:00")
    parser_schedule._upsert("p", "09:00", "", _local(8))
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest(error=RuntimeError("目录不在了"))
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)

    assert len(fake.calls) == 1
    assert _slot("p") == _local(10).date().isoformat()


def test_tick_without_a_slot_only_catches_up_the_slot(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "p", directory, run_mode="daily", run_at="09:00")
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)

    assert fake.calls == []
    assert _slot("p") == _local(10).date().isoformat()


def test_tick_skips_a_busy_profile_but_still_marks_today(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "p", directory, run_mode="daily", run_at="09:00")
    parser_schedule._upsert("p", "09:00", "", _local(8))
    _busy("p", directory)
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)

    assert fake.calls == []
    assert _slot("p") == _local(10).date().isoformat()


def test_once_profile_runs_once_and_waits_for_tomorrow_after_busy_scan(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "once", directory, run_mode="once", run_at="09:00")
    parser_schedule._upsert("once", "09:00", "", _local(8))
    _busy("once", directory)
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)
    assert fake.calls == []
    assert _slot("once") == _local(10).date().isoformat()

    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        connection.execute("DELETE FROM doc_ingest WHERE profile = ?", ("once",))
    finally:
        connection.close()
    parser_schedule._upsert("once", "09:00", "", _local(8))

    _tick(monkeypatch)
    assert [call["trigger"] for call in fake.calls] == ["once"]
    assert _slot("once") == "once"

    _tick(monkeypatch)
    assert len(fake.calls) == 1


def test_now_profile_is_not_picked_up_by_the_clock(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "p", directory, run_mode="now", run_at="09:00")
    _patch_clock(monkeypatch, _local(10))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    _tick(monkeypatch)

    assert fake.calls == []
    assert _slot("p") is None


def test_start_now_uses_the_profile_and_drops_its_slot(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(
        schedule_store,
        "p",
        directory,
        run_mode="now",
        strategy="fixed",
        suffixes="txt",
    )
    parser_schedule._upsert("p", "09:00", "", _local(8))
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    parser_schedule.arm_saved("p")
    note = parser_schedule.start_now("p")

    assert note == ""
    assert fake.calls == [
        {
            "strategy": "fixed",
            "doc_dir": str(directory),
            "suffixes": "txt",
            "profile": "p",
            "trigger": "now",
        }
    ]
    assert _slot("p") is None


def test_start_now_reports_an_open_scan_and_ignores_other_modes(
    schedule_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save(schedule_store, "busy", directory, run_mode="now")
    _busy("busy", directory)
    _save(schedule_store, "daily", directory, run_mode="daily", run_at="09:00")
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    busy_note = parser_schedule.start_now("busy")

    assert "还在解析" in busy_note
    assert parser_schedule.start_now("daily") == ""
    assert fake.calls == []
