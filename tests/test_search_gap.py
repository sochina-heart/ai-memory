"""Retrieval-gap logging: classification, screening, storage, listing, suppression."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search, audit_log, dashboard, gap_log
from app.activity import ActivityLog
from tests.doc_fakes import screen_result
from tests.fakes import World

QUERY = "where did we put the backup target"
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)


@pytest.fixture()
def gap_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "gaps.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    return database


@pytest.fixture()
def activity_journal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    journal = ActivityLog(tmp_path, enabled=True)
    monkeypatch.setattr(rt, "ACTIVITY", journal)
    return tmp_path


def _rows(path: Path) -> list[sqlite3.Row]:
    if not path.exists():
        return []
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute("SELECT * FROM retrieval_gap ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def _gap(**overrides: Any) -> gap_log.Gap:
    values: dict[str, Any] = {
        "kind": "empty",
        "mode": "semantic",
        "top_score": None,
        "score_key": "",
        "threshold": None,
    }
    values.update(overrides)
    return gap_log.Gap(**values)


def _record(
    path: Path,
    gap: gap_log.Gap,
    *,
    scopes: list[tuple[str, str]] | None = None,
    project: str | None = None,
    query: str = QUERY,
    keep_days: int = 90,
    now: datetime = NOW,
) -> int | None:
    return gap_log.record(
        path,
        gap,
        tool="memory_search",
        query=query,
        redacted=False,
        scopes=scopes if scopes is not None else [("global", "global")],
        project=project,
        keep_days=keep_days,
        now=now,
    )


# --- 分类 ------------------------------------------------------------------


def test_classify_ignores_errors_and_dense_outage() -> None:
    rules = gap_log.Rules(cosine_min=0.35, rrf_min=0.5)

    assert gap_log.classify({"ok": False, "results": []}, rules) is None
    assert (
        gap_log.classify(
            {"ok": True, "results": [], "count": 0, "note": "dense_unavailable"}, rules
        )
        is None
    )
    judged = gap_log.classify(
        {
            "ok": True,
            "mode": "semantic",
            "results": [{"score": 0.2}],
            "count": 1,
            "note": "dense_unavailable",
        },
        rules,
    )
    assert judged == gap_log.Gap("low_score", "semantic", 0.2, "score", 0.35)


def test_classify_empty_results_and_no_match_category() -> None:
    rules = gap_log.Rules(cosine_min=0.35, rrf_min=0.5)

    for payload in (
        {"ok": True, "mode": "semantic", "results": [], "count": 0},
        {"ok": True, "mode": "semantic", "results": [], "count": 3, "note": "category_no_match"},
    ):
        assert gap_log.classify(payload, rules) == gap_log.Gap("empty", "semantic", None, "", None)


def test_classify_semantic_low_score_respects_cosine_floor() -> None:
    rules = gap_log.Rules(cosine_min=0.35, rrf_min=0.5)

    low = gap_log.classify(
        {"ok": True, "mode": "semantic", "count": 1, "results": [{"score": 0.2}]}, rules
    )
    assert low == gap_log.Gap("low_score", "semantic", 0.2, "score", 0.35)

    at_floor = gap_log.classify(
        {"ok": True, "mode": "semantic", "count": 1, "results": [{"score": 0.35}]}, rules
    )
    assert at_floor is None


def test_classify_disabled_floors_only_leave_empty_as_gap() -> None:
    no_cosine = gap_log.Rules(cosine_min=0, rrf_min=None)
    no_rrf = gap_log.Rules(cosine_min=0.35, rrf_min=0)

    assert (
        gap_log.classify(
            {"ok": True, "mode": "semantic", "count": 1, "results": [{"score": 0.2}]},
            no_cosine,
        )
        is None
    )
    for mode in ("hybrid", "keyword"):
        assert (
            gap_log.classify(
                {"ok": True, "mode": mode, "count": 1, "results": [{"rrf_score": 0.01}]},
                no_rrf,
            )
            is None
        )
    assert gap_log.classify(
        {"ok": True, "mode": "hybrid", "results": [], "count": 0}, no_rrf
    ) == gap_log.Gap("empty", "hybrid", None, "", None)


def test_classify_uses_rrf_scale_and_skips_unmapped_or_missing_scores() -> None:
    rules = gap_log.Rules(cosine_min=0.35, rrf_min=0.5)

    hybrid = gap_log.classify(
        {
            "ok": True,
            "mode": "hybrid",
            "count": 1,
            "results": [{"score": 0.99, "rrf_score": 0.02}],
        },
        rules,
    )
    assert hybrid == gap_log.Gap("low_score", "hybrid", 0.02, "rrf_score", 0.5)

    assert (
        gap_log.classify(
            {"ok": True, "mode": "future", "count": 1, "results": [{"score": 0.01}]}, rules
        )
        is None
    )
    assert (
        gap_log.classify(
            {"ok": True, "mode": "hybrid", "count": 1, "results": [{"score": 0.9}]}, rules
        )
        is None
    )


# --- 落库 ------------------------------------------------------------------


def test_record_scopes_and_timestamp(gap_db: Path) -> None:
    assert _record(gap_db, _gap(), scopes=[("global", "global")]) is not None
    assert _record(gap_db, _gap(), scopes=[("proj-1", "project")], project="ai-memory") is not None
    assert (
        _record(
            gap_db,
            _gap(),
            scopes=[("global", "global"), ("proj-1", "project")],
            project="ai-memory",
        )
        is not None
    )

    rows = _rows(gap_db)
    assert [row["scope"] for row in rows] == ["global", "project", "mixed"]
    assert [row["scope_id"] for row in rows] == ["global", "proj-1", "proj-1"]
    assert [row["project"] for row in rows] == ["", "ai-memory", "ai-memory"]
    assert rows[0]["created_at"] == audit_log.stamp(NOW)
    assert rows[0]["tool"] == "memory_search"
    assert rows[0]["query"] == QUERY


def test_observe_screens_query_and_survives_screen_error(gap_db: Path) -> None:
    payload = {"ok": True, "mode": "semantic", "count": 0, "results": [], "query": QUERY}
    rules = gap_log.Rules(cosine_min=0.35, rrf_min=None)
    options: dict[str, Any] = {
        "tool": "memory_search",
        "scopes": [("global", "global")],
        "project": None,
        "rules": rules,
        "keep_days": 90,
        "now": NOW,
    }

    gap_log.observe(gap_db, payload, screen=lambda text: ("[REDACTED]", True), **options)

    def broken(_text: str) -> tuple[str, bool]:
        raise RuntimeError("detector down")

    gap_log.observe(gap_db, payload, screen=broken, **options)

    rows = _rows(gap_db)
    assert (rows[0]["query"], rows[0]["redacted"]) == ("[REDACTED]", 1)
    assert (rows[1]["query"], rows[1]["redacted"]) == ("", 1)


def test_record_rejects_unknown_kind_and_tool(gap_db: Path) -> None:
    assert (
        gap_log.record(
            gap_db,
            _gap(kind="mystery"),
            tool="memory_search",
            query=QUERY,
            redacted=False,
            scopes=[],
            project=None,
            keep_days=90,
            now=NOW,
        )
        is None
    )
    assert (
        gap_log.record(
            gap_db,
            _gap(),
            tool="Bad Tool",
            query=QUERY,
            redacted=False,
            scopes=[],
            project=None,
            keep_days=90,
            now=NOW,
        )
        is None
    )
    assert _rows(gap_db) == []


def test_record_prunes_old_rows_and_keeps_minimum(gap_db: Path) -> None:
    assert _record(gap_db, _gap(), now=NOW - timedelta(days=10)) is not None
    assert _record(gap_db, _gap(), now=NOW, keep_days=0) is not None

    rows = _rows(gap_db)
    assert len(rows) == 1
    assert rows[0]["created_at"] == audit_log.stamp(NOW)


def test_record_returns_none_when_database_cannot_be_written(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    assert _record(blocker / "gaps.sqlite", _gap()) is None

    broken = tmp_path / "broken.sqlite"
    broken.write_text("not a database", encoding="utf-8")
    assert _record(broken, _gap()) is None


# --- 检索入口 --------------------------------------------------------------


def test_search_logs_empty_low_score_and_strong_hits(
    world: World, gap_db: Path, activity_journal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "GAP_COSINE_MIN", 0.35)
    # This test is about gap rows, so keep the answer/abstain floor out of the way:
    # a 0.2 cosine is a legitimate hit here, not a reason to return an empty page.
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.0)

    assert ai_memory_search.memory_search(QUERY, mode="semantic")["ok"] is True
    assert _rows(gap_db)[0]["kind"] == "empty"

    world.add("p1", "backup target is webdav", score=0.2)
    result = ai_memory_search.memory_search(QUERY, mode="semantic")
    assert result["count"] == 1
    low = _rows(gap_db)[1]
    assert (low["kind"], low["top_score"], low["score_key"]) == ("low_score", 0.2, "score")

    world.add("p2", "a much stronger memory", score=0.9)
    ai_memory_search.memory_search(QUERY, mode="semantic")
    assert len(_rows(gap_db)) == 2

    blob = "".join(path.read_text(encoding="utf-8") for path in activity_journal.glob("*.jsonl"))
    assert QUERY not in blob


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": ""},
        {"query": "x" * (rt.MAX_QUERY_CHARS + 1)},
        {"limit": "abc"},
        {"max_tokens": 0},
    ],
)
def test_invalid_search_args_do_not_log_gaps(
    world: World, gap_db: Path, kwargs: dict[str, Any]
) -> None:
    query = kwargs.pop("query", QUERY)

    assert ai_memory_search.memory_search(query, **kwargs)["ok"] is False
    assert _rows(gap_db) == []


def test_search_screen_reject_and_redact_query(
    world: World, gap_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "screen_secret", lambda text, tool: screen_result("reject", text))
    ai_memory_search.memory_search(QUERY, mode="semantic")
    assert (_rows(gap_db)[0]["query"], _rows(gap_db)[0]["redacted"]) == ("", 1)

    monkeypatch.setattr(
        rt,
        "screen_secret",
        lambda text, tool: screen_result("redact", "[REDACTED:openai]"),
    )
    ai_memory_search.memory_search(QUERY, mode="semantic")
    assert (_rows(gap_db)[1]["query"], _rows(gap_db)[1]["redacted"]) == (
        "[REDACTED:openai]",
        1,
    )


def test_search_hybrid_rrf_floor_is_off_by_default(
    world: World, gap_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "GAP_RRF_MIN", None)

    ai_memory_search.memory_search("qdrant 6333", mode="hybrid")
    assert _rows(gap_db)[0]["kind"] == "empty"

    world.add("p1", "qdrant listens on 6333", score=0.9)
    assert ai_memory_search.memory_search("qdrant 6333", mode="hybrid")["ok"] is True
    assert len(_rows(gap_db)) == 1


# --- 仪表盘 ----------------------------------------------------------------


def test_dashboard_lists_gaps_newest_first(gap_db: Path) -> None:
    assert dashboard.methods_for("/dashboard/search-gaps") == dashboard._GET

    _record(gap_db, _gap(), query="older query", now=NOW - timedelta(minutes=1))
    _record(gap_db, _gap(), query=QUERY, now=NOW)

    journal = ActivityLog(gap_db.parent, enabled=False)
    status, payload = dashboard.handle("GET", "/dashboard/search-gaps", {}, None, journal=journal)

    assert status == 200
    assert payload["ok"] is True
    assert [row["query"] for row in payload["records"]] == [QUERY, "older query"]
    assert payload["pagination"]["total"] == 2
    assert "memory" not in payload["records"][0]


@pytest.mark.parametrize(
    "query",
    [
        {"page": "0"},
        {"page_size": "201"},
        {"tool": "Bad Tool"},
        {"kind": "BAD"},
        {"mode": "Bad-Mode"},
    ],
)
def test_dashboard_rejects_bad_paging_and_tokens(gap_db: Path, query: dict[str, str]) -> None:
    journal = ActivityLog(gap_db.parent, enabled=False)

    status, payload = dashboard.handle(
        "GET", "/dashboard/search-gaps", query, None, journal=journal
    )

    assert status == 400
    assert payload["ok"] is False


def test_dashboard_filters_gaps_exactly(gap_db: Path) -> None:
    _record(gap_db, _gap(), project="ai-memory", scopes=[("proj-1", "project")])
    journal = ActivityLog(gap_db.parent, enabled=False)

    status, payload = dashboard.handle(
        "GET", "/dashboard/search-gaps", {"project": "ai-memory"}, None, journal=journal
    )
    assert status == 200
    assert [row["query"] for row in payload["records"]] == [QUERY]

    status, payload = dashboard.handle(
        "GET", "/dashboard/search-gaps", {"user_id": "someone-else"}, None, journal=journal
    )
    assert status == 200
    assert payload["records"] == []


def test_dashboard_missing_or_broken_gap_db_is_an_empty_page(gap_db: Path) -> None:
    journal = ActivityLog(gap_db.parent, enabled=False)

    status, payload = dashboard.handle("GET", "/dashboard/search-gaps", {}, None, journal=journal)
    assert (status, payload["ok"], payload["records"]) == (200, True, [])

    gap_db.write_text("not a database", encoding="utf-8")
    status, payload = dashboard.handle("GET", "/dashboard/search-gaps", {}, None, journal=journal)
    assert (status, payload["ok"], payload["records"]) == (200, True, [])
