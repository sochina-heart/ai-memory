"""缺口行形状字段与审核 enters_search（2026-12-13 待生成清单）。

用临时 SQLite，不连真 Qdrant，不调模型。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import dashboard, gap_log, review_queue, sqlite_store

QUERY = "where did we put the backup target"
NOW = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)


@pytest.fixture()
def gap_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "gaps.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    return database


@pytest.fixture()
def review_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "reviews.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "all")
    return database


def _rows(path: Path) -> list[sqlite3.Row]:
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        return connection.execute("SELECT * FROM retrieval_gap ORDER BY id").fetchall()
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


def _observe(
    path: Path,
    screen: Any,
    *,
    text: str = QUERY,
    now: datetime = NOW,
) -> None:
    gap_log.observe(
        path,
        {"ok": True, "mode": "semantic", "count": 0, "results": [], "query": text},
        tool="memory_search",
        scopes=[("global", "global")],
        project=None,
        rules=gap_log.Rules(cosine_min=0.35, rrf_min=None),
        keep_days=90,
        screen=screen,
        now=now,
    )


# --- 一、缺口行的形状字段 --------------------------------------------------


def test_rejected_query_stores_shape_not_text(gap_db: Path) -> None:
    _observe(gap_db, lambda _text: ("", True))
    row = _rows(gap_db)[0]
    assert row["query_state"] == "rejected"
    assert row["query"] == ""
    assert row["query_len"] == len(QUERY)
    assert row["redacted"] == 1


def test_redacted_query_stores_replacement_text(gap_db: Path) -> None:
    _observe(gap_db, lambda _text: ("[REDACTED:openai]", True))
    row = _rows(gap_db)[0]
    assert row["query_state"] == "redacted"
    assert row["query"] == "[REDACTED:openai]"


def test_verbatim_query_is_stored(gap_db: Path) -> None:
    _observe(gap_db, lambda text: (text, False))
    row = _rows(gap_db)[0]
    assert row["query_state"] == "stored"
    assert row["query"] == QUERY


def test_screen_error_is_rejected_without_failing_the_call(gap_db: Path) -> None:
    def broken(_text: str) -> tuple[str, bool]:
        raise RuntimeError("detector down")

    _observe(gap_db, broken)
    row = _rows(gap_db)[0]
    assert row["query_state"] == "rejected"
    assert row["query"] == "" and row["query_len"] == len(QUERY)


@pytest.mark.parametrize(
    ("text", "flags"),
    [
        ("你好", "cjk"),
        ("go to https://example.com", "url"),
        ("see /a/b now", "path"),
        ("run `select` now", "code"),
        ("port 6333", "digits"),
        ("中文 https://a.com /a/b `select` 6333", "cjk,url,path,code,digits"),
    ],
)
def test_query_flags_are_coarse_and_ordered(text: str, flags: str) -> None:
    assert gap_log._flags(text) == flags


def test_record_defaults_to_stored_zero_and_empty_flags(gap_db: Path) -> None:
    gap_log.record(
        gap_db,
        _gap(),
        tool="memory_search",
        query=QUERY,
        redacted=False,
        scopes=[("global", "global")],
        project=None,
        keep_days=90,
        now=NOW,
    )
    row = _rows(gap_db)[0]
    assert (row["query_state"], row["query_len"], row["query_flags"]) == ("stored", 0, "")


def test_unknown_query_state_falls_back_to_stored(gap_db: Path) -> None:
    gap_log.record(
        gap_db,
        _gap(),
        tool="memory_search",
        query=QUERY,
        redacted=True,
        scopes=[("global", "global")],
        project=None,
        keep_days=90,
        now=NOW,
        query_state="bogus",
    )
    assert _rows(gap_db)[0]["query_state"] == "stored"


# --- 二、列表与过滤 --------------------------------------------------------


def test_listing_filters_query_state_and_shapes_each_row(gap_db: Path) -> None:
    _observe(gap_db, lambda _text: ("", True), text="reject me")  # rejected
    _observe(gap_db, lambda text: (text, False), text="你好")  # stored, cjk

    rejected = gap_log.listing(gap_db, query_state="rejected")
    assert len(rejected["records"]) == 1
    row = rejected["records"][0]
    assert row["query_state"] == "rejected"
    assert isinstance(row["query_len"], int) and row["query_len"] > 0
    assert isinstance(row["query_flags"], list)

    stored = gap_log.listing(gap_db, query_state="stored")["records"]
    assert len(stored) == 1 and stored[0]["query_flags"] == ["cjk"]

    empty_flags = gap_log.listing(gap_db, query_state="redacted")
    assert empty_flags["records"] == []


def test_unknown_state_filter_is_ignored(gap_db: Path) -> None:
    _observe(gap_db, lambda text: (text, False), text="hello")
    assert len(gap_log.listing(gap_db, query_state="bogus")["records"]) == 1


@pytest.mark.parametrize(
    ("query", "status"),
    [
        ({"state": "rejected"}, 200),
        ({"state": "REJECTED"}, 400),
        ({"state": "bogus!"}, 400),
        ({"state": "x" * 17}, 400),
    ],
)
def test_dashboard_state_filter_validation(
    gap_db: Path, query: dict[str, str], status: int
) -> None:
    _observe(gap_db, lambda _text: ("", True), text="reject me")
    code, payload = dashboard._search_gaps(query)
    assert code == status
    if status == 200:
        rows = payload["records"]
        assert len(rows) == 1 and rows[0]["query_state"] == "rejected"


# --- 三、旧库迁移 ----------------------------------------------------------


def _legacy_gap_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            CREATE TABLE retrieval_gap (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                tool TEXT NOT NULL,
                kind TEXT NOT NULL,
                mode TEXT NOT NULL,
                query TEXT NOT NULL,
                scope TEXT NOT NULL,
                project TEXT NOT NULL,
                user_id TEXT NOT NULL,
                top_score REAL,
                score_key TEXT NOT NULL,
                threshold REAL,
                redacted INTEGER NOT NULL
            )
            """
        )
        stamp = "2026-12-12T09:00:00+00:00"
        connection.executemany(
            "INSERT INTO retrieval_gap "
            "(created_at, tool, kind, mode, query, scope, project, user_id, "
            "top_score, score_key, threshold, redacted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    stamp,
                    "memory_search",
                    "empty",
                    "semantic",
                    "",
                    "global",
                    "",
                    "global",
                    None,
                    "score",
                    None,
                    1,
                ),  # 拒答
                (
                    stamp,
                    "memory_search",
                    "empty",
                    "semantic",
                    "sk-12345678abcd",
                    "global",
                    "",
                    "global",
                    None,
                    "score",
                    None,
                    1,
                ),  # 部分脱敏
                (
                    stamp,
                    "memory_search",
                    "empty",
                    "semantic",
                    "ordinary text",
                    "global",
                    "",
                    "global",
                    None,
                    "score",
                    None,
                    0,
                ),  # 原文
            ],
        )
        connection.commit()
    finally:
        connection.close()


def test_old_gap_schema_migrates_with_shape_backfill(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    _legacy_gap_db(path)
    connection = sqlite_store.connect(str(path))
    connection.close()

    rows = _rows(path)
    assert [row["query_state"] for row in rows] == ["rejected", "redacted", "stored"]
    assert [row["query_len"] for row in rows] == [0, len("sk-12345678abcd"), len("ordinary text")]
    assert [row["query_flags"] for row in rows] == ["", "", ""]


def test_reopening_current_schema_keeps_existing_shape_values(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    _legacy_gap_db(path)
    sqlite_store.connect(str(path)).close()
    gap_log.record(
        path,
        _gap(),
        tool="memory_search",
        query="new query",
        redacted=True,
        scopes=[("global", "global")],
        project=None,
        keep_days=90,
        now=NOW,
        query_state="rejected",
        query_len=9,
        query_flags="digits",
    )
    before = _rows(path)[-1]
    sqlite_store.connect(str(path)).close()
    after = _rows(path)[-1]
    assert before["id"] == after["id"]
    assert (after["query_state"], after["query_len"], after["query_flags"]) == (
        "rejected",
        9,
        "digits",
    )


# --- 四、审核队列 enters_search -------------------------------------------


def test_enqueue_enters_search_defaults_and_explicit_false(review_db: Path) -> None:
    assert review_queue.enqueue(
        review_db,
        tool="distill",
        memory_id="m1",
        user_id="global",
        project="",
        enters_search=False,
    )
    assert review_queue.enqueue(
        review_db, tool="distill", memory_id="m2", user_id="global", project=""
    )
    assert review_queue.get(review_db, "m1")["enters_search"] is False
    assert review_queue.get(review_db, "m2")["enters_search"] is True


def test_refresh_updates_enters_search_only_when_requested(review_db: Path) -> None:
    review_queue.enqueue(review_db, tool="distill", memory_id="m1", user_id="global", project="")
    review_queue.enqueue(
        review_db,
        tool="distill",
        memory_id="m1",
        user_id="global",
        project="",
        enters_search=False,
        refresh=True,
    )
    assert review_queue.get(review_db, "m1")["enters_search"] is False

    review_queue.enqueue(
        review_db, tool="distill", memory_id="m1", user_id="global", project="", refresh=True
    )
    assert review_queue.get(review_db, "m1")["enters_search"] is True

    review_queue.enqueue(
        review_db,
        tool="distill",
        memory_id="m1",
        user_id="global",
        project="",
        enters_search=False,
        refresh=False,
    )
    assert review_queue.get(review_db, "m1")["enters_search"] is True


def test_get_and_listing_return_bool_enters_search(review_db: Path) -> None:
    review_queue.enqueue(
        review_db,
        tool="summary",
        memory_id="m1",
        user_id="global",
        project="",
        enters_search=False,
    )
    assert review_queue.get(review_db, "m1")["enters_search"] is False
    rows = review_queue.listing(review_db)["records"]
    assert len(rows) == 1 and rows[0]["enters_search"] is False


def test_queue_review_summary_false_but_products_true(
    review_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "all")
    bg._queue_review(
        "summary", "s1", user_id="global", project=None, payload={"source": "daily_summary"}
    )
    for tool in ("distill", "evolve", "absorb"):
        bg._queue_review(
            tool, f"{tool}1", user_id="global", project=None, payload={"source": "user"}
        )
    assert review_queue.get(review_db, "s1")["enters_search"] is False
    for tool in ("distill", "evolve", "absorb"):
        assert review_queue.get(review_db, f"{tool}1")["enters_search"] is True


def _legacy_review_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            CREATE TABLE review_item (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tool TEXT NOT NULL,
                memory_id TEXT NOT NULL,
                status TEXT NOT NULL,
                user_id TEXT NOT NULL,
                project TEXT NOT NULL
            )
            """
        )
        connection.executemany(
            "INSERT INTO review_item "
            "(created_at, updated_at, tool, memory_id, status, user_id, project) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "2026-12-12T09:00:00+00:00",
                    "2026-12-12T09:00:00+00:00",
                    "summary",
                    "s1",
                    "pending",
                    "global",
                    "",
                ),
                (
                    "2026-12-12T09:00:00+00:00",
                    "2026-12-12T09:00:00+00:00",
                    "distill",
                    "d1",
                    "pending",
                    "global",
                    "",
                ),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def test_old_review_schema_migrates_enters_search(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    _legacy_review_db(path)
    sqlite_store.connect(str(path)).close()
    assert review_queue.get(path, "s1")["enters_search"] is False
    assert review_queue.get(path, "d1")["enters_search"] is True
