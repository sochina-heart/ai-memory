import json
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from app import activity_analytics, dashboard
from app.activity import ActivityLog, ActivitySite
from app.activity_analytics import ActivityAnalytics

needs_duckdb = pytest.mark.skipif(
    not activity_analytics.available(), reason="duckdb is not installed"
)


def _seed(directory) -> ActivityLog:
    journal = ActivityLog(directory, keep_days=30)
    base = datetime(2026, 12, 1, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    for index in range(3):
        journal.record(
            "memory_search hybrid",
            {
                "ok": index != 1,
                "error": "memory store is busy" if index == 1 else None,
                "count": index,
                "score": 0.75,
                "elapsed_ms": 12.5,
                "skipped": [{"reason": "secret"}],
            },
            now=base.replace(day=1, minute=index),
        )
        journal.record(
            "memory_add",
            {"ok": True, "added": [{"memory": "secret text"}]},
            now=base.replace(day=2, minute=index),
        )
    return journal


@needs_duckdb
def test_report_is_identical_through_the_duckdb_reader(tmp_path) -> None:
    journal = _seed(tmp_path)
    analytics = ActivityAnalytics(tmp_path)
    duck_journal = ActivityLog(tmp_path, reader=analytics.read_day)

    for day in (date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)):
        assert duck_journal.report(day) == journal.report(day)

    raw = (tmp_path / "2026-12-01.jsonl").read_text(encoding="utf-8")
    assert "secret text" not in raw
    analytics.close()


@needs_duckdb
def test_trend_counts_days_and_filters_tools(tmp_path) -> None:
    _seed(tmp_path)
    analytics = ActivityAnalytics(tmp_path)

    trend = analytics.trend(3, end=date(2026, 12, 2))
    assert trend["engine"] == "duckdb"
    assert trend["data"] == [
        {"day": "2026-11-30", "total": 0, "ok": 0, "failed": 0},
        {"day": "2026-12-01", "total": 3, "ok": 2, "failed": 1},
        {"day": "2026-12-02", "total": 3, "ok": 3, "failed": 0},
    ]
    filtered = analytics.trend(2, end=date(2026, 12, 2), tool="memory_add")
    assert [row["total"] for row in filtered["data"]] == [0, 3]
    with pytest.raises(ValueError):
        analytics.trend(0)
    analytics.close()


@needs_duckdb
def test_query_is_read_only(tmp_path) -> None:
    _seed(tmp_path)
    analytics = ActivityAnalytics(tmp_path)
    rows = analytics.query(
        "SELECT tool, count(*) AS n FROM activity_events GROUP BY tool ORDER BY tool"
    )
    assert rows == [
        {"tool": "memory_add", "n": 3},
        {"tool": "memory_search", "n": 3},
    ]
    with pytest.raises(ValueError):
        analytics.query("DELETE FROM activity_events")
    with pytest.raises(ValueError):
        analytics.query("SELECT 1; SELECT 2")
    analytics.close()


def test_activity_site_still_uses_the_default_reader(tmp_path) -> None:
    journal = _seed(tmp_path)
    app = ActivitySite(object(), journal, token="", origins=())
    assert app.journal._reader is None  # noqa: SLF001
    assert len(journal.read_day(date(2026, 12, 1))) == 3


@needs_duckdb
def test_dashboard_trend_uses_duckdb_when_available(tmp_path) -> None:
    journal = _seed(tmp_path)
    params = {"days": "3", "end": "2026-12-02"}
    status, payload = dashboard.handle(
        "GET", "/dashboard/activity/trend", params, None, journal=journal
    )
    assert status == 200
    assert payload["engine"] == "duckdb"
    assert payload["data"] == [
        {"day": "2026-11-30", "total": 0, "ok": 0, "failed": 0},
        {"day": "2026-12-01", "total": 3, "ok": 2, "failed": 1},
        {"day": "2026-12-02", "total": 3, "ok": 3, "failed": 0},
    ]


def test_dashboard_trend_degrades_without_duckdb(tmp_path, monkeypatch) -> None:
    journal = _seed(tmp_path)
    assert dashboard.methods_for("/dashboard/activity/trend") == "GET, OPTIONS"
    monkeypatch.setattr(activity_analytics, "available", lambda: False)

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/activity/trend",
        {"days": "3", "end": "2026-12-02"},
        None,
        journal=journal,
    )
    assert status == 200
    assert payload["engine"] == "jsonl"
    assert payload["data"] == [
        {"day": "2026-11-30", "total": 0, "ok": 0, "failed": 0},
        {"day": "2026-12-01", "total": 3, "ok": 2, "failed": 1},
        {"day": "2026-12-02", "total": 3, "ok": 3, "failed": 0},
    ]

    status, bad = dashboard.handle(
        "GET",
        "/dashboard/activity/trend",
        {"days": "101"},
        None,
        journal=journal,
    )
    assert status == 400
    assert bad["ok"] is False


@needs_duckdb
def test_redaction_columns_read_back_as_kind_to_count(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    journal.record(
        "memory_add",
        {"ok": True, "redacted": True, "redaction_counts": {"assignment": 2, "sk": 1}},
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )
    analytics = ActivityAnalytics(tmp_path)
    try:
        events = analytics.read_day(date(2026, 12, 13))
    finally:
        analytics.close()

    assert len(events) == 1
    assert events[0]["redacted"] is True
    assert events[0]["redactions"] == {"assignment": 2, "sk": 1}


@needs_duckdb
def test_legacy_rows_open_without_the_redaction_columns(tmp_path) -> None:
    legacy = {
        "at": "2026-12-12T09:00:00+00:00",
        "tool": "memory_add",
        "ok": True,
        "detail": "完成",
    }
    (tmp_path / "2026-12-12.jsonl").write_text(
        json.dumps(legacy, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    analytics = ActivityAnalytics(tmp_path)
    try:
        events = analytics.read_day(date(2026, 12, 12))
    finally:
        analytics.close()

    assert len(events) == 1
    assert events[0]["tool"] == "memory_add"
    assert events[0]["detail"] == "完成"
    assert "redactions" not in events[0]
