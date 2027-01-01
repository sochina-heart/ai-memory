"""Review queue: eligibility, storage, write hooks, decisions, and the retrieval gate."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import (
    ai_memory_search,
    consolidate,
    dashboard,
    policy,
    review_api,
    review_archive,
    review_queue,
)
from app.activity import ActivityLog
from tests.fakes import World

NOW = datetime(2026, 12, 12, 9, 30, tzinfo=UTC)
PLAIN = "the queue moved to redis"


@pytest.fixture()
def review_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "reviews.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    # These cases were written when every organized product queued. Pin `all`
    # here; the scope cases below switch it back to `low_trust` themselves.
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "all")
    return database


def _rows(path: Path) -> list[sqlite3.Row]:
    if not path.exists():
        return []
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute("SELECT * FROM review_item ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def _enqueue(
    path: Path,
    memory_id: str,
    *,
    tool: str = "distill",
    now: datetime = NOW,
    refresh: bool = False,
) -> int | None:
    return review_queue.enqueue(
        path,
        tool=tool,
        memory_id=memory_id,
        user_id="global",
        project="",
        now=now,
        refresh=refresh,
    )


@pytest.fixture(autouse=True)
def _no_brief_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


# --- 资格 ------------------------------------------------------------------


def test_review_eligible_accepts_summaries_but_not_documents_or_commands() -> None:
    assert policy.review_eligible({"source": "daily_summary", "category": "summary", "data": PLAIN})
    assert not policy.review_eligible({"source": "document", "data": PLAIN})
    assert not policy.review_eligible({"core": True, "data": PLAIN})
    assert not policy.review_eligible({"core": "true", "data": PLAIN})
    assert not policy.review_eligible({"category": "command", "data": PLAIN})


def test_review_eligible_rejects_command_and_path_lines() -> None:
    assert not policy.review_eligible(
        {"source": "distilled_fact", "data": "systemctl restart ai-memory"}
    )
    assert not policy.review_eligible({"source": "distilled_fact", "data": "/srv/data/backups"})
    assert policy.review_eligible({"source": "distilled_fact", "data": PLAIN})


def test_review_blocks_retrieval_statuses() -> None:
    assert policy.review_blocks_retrieval("pending") is True
    assert policy.review_blocks_retrieval("rejected") is True
    assert policy.review_blocks_retrieval("accepted") is False
    assert policy.review_blocks_retrieval(None) is False


# --- 落库 ------------------------------------------------------------------


def test_enqueue_inserts_a_pending_row_without_a_body(review_db: Path) -> None:
    assert _enqueue(review_db, "m1", tool="distill") is not None

    rows = _rows(review_db)
    assert len(rows) == 1
    row = rows[0]
    assert (row["tool"], row["status"], row["memory_id"]) == ("distill", "pending", "m1")
    assert row["created_at"] == row["updated_at"] == "2026-12-12T09:30:00+00:00"
    assert "data" not in row.keys()
    assert PLAIN not in repr(tuple(row))


@pytest.mark.parametrize("tool", ["Distill", "unknown", "", "other"])
def test_enqueue_rejects_unknown_tools(review_db: Path, tool: str) -> None:
    assert _enqueue(review_db, "m1", tool=tool) is None
    assert _rows(review_db) == []


def test_enqueue_rejects_an_empty_memory_id(review_db: Path) -> None:
    assert _enqueue(review_db, "  ") is None
    assert _rows(review_db) == []


def test_enqueue_repeat_keeps_status_unless_refresh(review_db: Path) -> None:
    _enqueue(review_db, "m1", tool="distill", now=NOW)
    later = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)
    assert review_queue.set_status(review_db, "m1", "accepted", now=later)

    assert _enqueue(review_db, "m1", tool="evolve", now=later) is not None
    row = review_queue.get(review_db, "m1")
    assert (row["tool"], row["status"], row["updated_at"]) == (
        "distill",
        "accepted",
        "2026-12-12T11:00:00+00:00",
    )

    newest = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    assert _enqueue(review_db, "m1", tool="absorb", now=newest, refresh=True) is not None
    row = review_queue.get(review_db, "m1")
    assert (row["tool"], row["status"], row["updated_at"]) == (
        "absorb",
        "pending",
        "2026-12-12T12:00:00+00:00",
    )


def test_enqueue_returns_none_when_the_database_cannot_be_written(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    assert _enqueue(blocker / "reviews.sqlite", "m1") is None

    broken = tmp_path / "broken.sqlite"
    broken.write_text("not a database", encoding="utf-8")
    assert _enqueue(broken, "m1") is None


def test_set_status_moves_existing_rows_only(review_db: Path) -> None:
    _enqueue(review_db, "m1")
    later = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)

    assert review_queue.set_status(review_db, "m1", "rejected", now=later) is True
    assert review_queue.get(review_db, "m1")["status"] == "rejected"
    assert review_queue.get(review_db, "m1")["updated_at"] == "2026-12-12T11:00:00+00:00"
    assert review_queue.set_status(review_db, "missing", "accepted") is False
    assert review_queue.set_status(review_db, "m1", "pending") is False
    assert _rows(review_db)[0]["status"] == "rejected"


def test_held_ids_include_pending_and_rejected_only(review_db: Path) -> None:
    _enqueue(review_db, "pending1")
    _enqueue(review_db, "rejected1")
    _enqueue(review_db, "accepted1")
    review_queue.set_status(review_db, "rejected1", "rejected")
    review_queue.set_status(review_db, "accepted1", "accepted")

    assert review_queue.held_ids(review_db) == {"pending1", "rejected1"}

    broken = review_db.parent / "broken.sqlite"
    broken.write_text("not a database", encoding="utf-8")
    assert review_queue.held_ids(broken) == frozenset()


# --- 写入入口 --------------------------------------------------------------


def test_store_fact_queues_distill_but_not_confirm_reuse_or_commands(
    review_db: Path, world: World
) -> None:
    action = consolidate.Action(op="add", category="fact", text=PLAIN)

    stored = bg._store_fact(
        "global", "global", None, action, "ep1", sources=(PLAIN,), review_tool="distill"
    )
    assert stored
    assert [row["tool"] for row in _rows(review_db)] == ["distill"]

    reused = bg._store_fact(
        "global", "global", None, action, "ep2", sources=(PLAIN,), review_tool="distill"
    )
    confirmed = bg._store_fact(
        "global",
        "global",
        None,
        consolidate.Action(op="confirm", category="fact", text=PLAIN, old_id=stored),
        "ep3",
        sources=(PLAIN,),
        review_tool="distill",
    )
    empty = bg._store_fact(
        "global",
        "global",
        None,
        consolidate.Action(op="add", category="command", text="systemctl restart ai-memory"),
        "ep4",
        review_tool="distill",
    )

    assert reused == stored
    assert confirmed == stored
    assert empty == ""
    assert len(_rows(review_db)) == 1


def test_evolve_fact_queues_but_core_promotion_does_not(review_db: Path, world: World) -> None:
    action = consolidate.Action(op="add", category="fact", text=PLAIN)

    stored = bg._store_fact(
        "global", "global", None, action, "ep1", sources=(PLAIN,), review_tool="evolve"
    )

    assert stored
    assert [row["tool"] for row in _rows(review_db)] == ["evolve"]

    from app import ai_memory_write

    ai_memory_write._apply_core("global", "global", None, "always answer in Chinese")
    assert len(_rows(review_db)) == 1


def test_summary_queue_refreshes_the_same_day(review_db: Path, world: World) -> None:
    from datetime import date

    first = bg._store_summary(
        {"user_id": "global", "label": "global"}, "today digest", date(2026, 12, 7)
    )
    assert first
    assert [row["tool"] for row in _rows(review_db)] == ["summary"]
    review_queue.set_status(
        review_db, first, "accepted", now=datetime(2026, 12, 12, 11, tzinfo=UTC)
    )

    stored = bg._store_summary(
        {"user_id": "global", "label": "global", "existing_id": first},
        "revised digest",
        date(2026, 12, 7),
    )

    assert stored == first
    assert review_queue.get(review_db, first)["status"] == "pending"


def test_absorb_queues_only_new_added_ids(review_db: Path, world: World) -> None:
    transcript = (
        "user: we decided to move the queue to redis. "
        "assistant: noted, the queue will use redis from now on. " * 3
    )
    world.memory.llm.responses = [f"FACT fact {PLAIN}"]

    queued = bg.memory_absorb(transcript)
    assert queued["queued"] is True
    assert queued["facts"] == 0
    assert _rows(review_db) == []
    first = bg.drain_absorb_job()
    assert first is not None and first["facts"] == 1
    assert [row["tool"] for row in _rows(review_db)] == ["absorb"]
    assert bg.drain_absorb_job() is None

    world.memory.llm.responses = [f"FACT fact {PLAIN}"]
    bg.memory_absorb(transcript)
    assert bg.drain_absorb_job() is not None
    assert len(_rows(review_db)) == 1  # 重复 id 不新增队列行

    world.memory.llm.responses = ["FACT command systemctl restart ai-memory"]
    bg.memory_absorb(transcript)
    assert bg.drain_absorb_job() is not None
    assert len(_rows(review_db)) == 1

    world.memory.llm.responses = [f"FACT fact {PLAIN}"]
    bg.memory_absorb(transcript, source="document")
    assert bg.drain_absorb_job() is not None
    assert len(_rows(review_db)) == 1
    assert all("user: we decided" not in repr(tuple(row)) for row in _rows(review_db))


# --- 采纳和驳回 ------------------------------------------------------------


def _decide(review_db: Path, body: dict[str, Any], tmp_path: Path) -> tuple[int, dict[str, Any]]:
    return dashboard.handle("POST", "/dashboard/review-queue", {}, body, journal=_journal(tmp_path))


def test_review_decide_validates_before_touching_the_queue(review_db: Path, tmp_path: Path) -> None:
    assert dashboard.methods_for("/dashboard/review-queue") == "GET, POST, OPTIONS"

    status, payload = _decide(review_db, {"memory_id": "missing", "decision": "accept"}, tmp_path)
    assert (status, payload["error"]) == (404, "review item not found")

    _enqueue(review_db, "m1")
    for body in (
        {"memory_id": "m1", "decision": "maybe"},
        {"memory_id": "", "decision": "accept"},
    ):
        status, payload = _decide(review_db, body, tmp_path)
        assert status == 400


def test_review_accept_clears_staging_and_returns_counts(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    from app import ai_memory_write

    added = ai_memory_write.memory_add(PLAIN, provenance_writer="hook", provenance_confidence=0.5)
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id)

    status, payload = _decide(review_db, {"memory_id": memory_id, "decision": "accept"}, tmp_path)

    assert status == 200
    assert payload["status"] == "accepted"
    assert payload["verdict"] == "useful"
    assert payload["cite_count"] == 1
    assert payload["reject_count"] == 0
    assert "memory" not in payload
    point = world.points[memory_id]
    assert "staging" not in point
    assert "staging_reason" not in point
    assert point["provenance_confidence"] >= 0.6


def test_review_reject_records_one_wrong_without_deleting(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    from app import ai_memory_write

    added = ai_memory_write.memory_add(PLAIN, provenance_writer="user")
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id)

    status, payload = _decide(review_db, {"memory_id": memory_id, "decision": "reject"}, tmp_path)

    assert status == 200
    assert payload["status"] == "rejected"
    assert payload["reject_count"] == 1
    assert memory_id in world.points
    assert "invalid_at" not in world.points[memory_id]
    assert "staging" not in world.points[memory_id]


def test_review_reject_summary_stays_unstaged(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    world.add(
        "sum1",
        "a digest sentence",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )
    _enqueue(review_db, "sum1", tool="summary")

    status, payload = _decide(review_db, {"memory_id": "sum1", "decision": "reject"}, tmp_path)

    assert status == 200
    assert payload["status"] == "rejected"
    assert "staging" not in world.points["sum1"]


def test_review_decide_repeats_do_not_recount(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    from app import ai_memory_write

    added = ai_memory_write.memory_add(PLAIN, provenance_writer="user")
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id)
    body = {"memory_id": memory_id, "decision": "reject"}

    assert _decide(review_db, body, tmp_path)[1]["reject_count"] == 1
    status, payload = _decide(review_db, body, tmp_path)

    assert status == 200
    assert payload["unchanged"] is True
    assert world.points[memory_id]["reject_count"] == 1


def test_review_decide_keeps_pending_when_feedback_fails(
    review_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enqueue(review_db, "m1")
    monkeypatch.setattr(
        review_api, "memory_feedback", lambda *args, **kwargs: {"ok": False, "error": "boom"}
    )

    status, payload = _decide(review_db, {"memory_id": "m1", "decision": "accept"}, tmp_path)

    assert status == 400
    assert payload["error"] == "boom"
    assert review_queue.get(review_db, "m1")["status"] == "pending"


def _batch(review_db: Path, body: dict[str, Any], tmp_path: Path) -> tuple[int, dict[str, Any]]:
    return dashboard.handle(
        "POST", "/dashboard/review-queue/batch", {}, body, journal=_journal(tmp_path)
    )


def test_review_batch_validates_before_touching_the_queue(review_db: Path, tmp_path: Path) -> None:
    assert dashboard.methods_for("/dashboard/review-queue/batch") == "POST, OPTIONS"
    invalid = (
        {},
        {"memory_ids": [], "decision": "accept"},
        {"memory_ids": "m1", "decision": "accept"},
        {"memory_ids": ["m1"], "decision": "maybe"},
        {"memory_ids": ["m1", "x" * 129], "decision": "reject"},
        {"memory_ids": [f"m{i}" for i in range(201)], "decision": "accept"},
    )
    for body in invalid:
        status, payload = _batch(review_db, body, tmp_path)
        assert status == 400, body
        assert payload["ok"] is False
    assert _rows(review_db) == []


def test_review_batch_reject_is_partial_success_and_dedupes(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    _enqueue(review_db, "m1")
    _enqueue(review_db, "m2")

    status, payload = _batch(
        review_db,
        {"memory_ids": ["m1", "m1", "m2", "missing"], "decision": "reject"},
        tmp_path,
    )

    assert status == 200
    assert payload["ok"] is True
    assert (payload["total"], payload["succeeded"], payload["skipped"], payload["failed"]) == (
        3,
        2,
        0,
        1,
    )
    by_id = {row["memory_id"]: row for row in payload["results"]}
    assert len(by_id) == 3
    assert by_id["m1"]["ok"] is True and by_id["m1"]["changed"] is True
    assert by_id["m1"]["gone"] is True  # 点不在库里，驳回仍把队列行标掉
    assert by_id["m2"]["ok"] is True
    assert by_id["missing"]["ok"] is False
    assert "review item not found" in by_id["missing"]["error"]
    assert review_queue.get(review_db, "m1")["status"] == "rejected"
    assert review_queue.get(review_db, "m2")["status"] == "rejected"
    assert "missing" not in {row["memory_id"] for row in _rows(review_db)}


def test_review_batch_accept_counts_once_and_repeats_skip(
    review_db: Path, world: World, tmp_path: Path
) -> None:
    from app import ai_memory_write

    ids = [
        ai_memory_write.memory_add(f"fact {index}", provenance_writer="user")["added"][0]["id"]
        for index in range(2)
    ]
    for memory_id in ids:
        _enqueue(review_db, memory_id)
    body = {"memory_ids": ids, "decision": "accept"}

    status, payload = _batch(review_db, body, tmp_path)
    assert status == 200
    assert (payload["succeeded"], payload["skipped"], payload["failed"]) == (2, 0, 0)
    assert all(row["changed"] is True for row in payload["results"])

    status, repeat = _batch(review_db, body, tmp_path)
    assert status == 200
    assert (repeat["succeeded"], repeat["skipped"], repeat["failed"]) == (0, 2, 0)
    assert all(row["unchanged"] is True for row in repeat["results"])
    assert world.points[ids[0]]["cite_count"] == 1  # 重复决策不再计一次有用反馈


def test_review_batch_feedback_failure_does_not_abort_other_rows(
    review_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _enqueue(review_db, "m1")
    _enqueue(review_db, "m2")
    monkeypatch.setattr(
        review_api, "memory_feedback", lambda *args, **kwargs: {"ok": False, "error": "boom"}
    )

    status, payload = _batch(
        review_db, {"memory_ids": ["m1", "m2"], "decision": "accept"}, tmp_path
    )

    assert status == 200  # 请求级成功；失败逐条返回
    assert (payload["succeeded"], payload["failed"]) == (0, 2)
    assert all(row["ok"] is False and row["error"] == "boom" for row in payload["results"])
    assert review_queue.get(review_db, "m1")["status"] == "pending"
    assert review_queue.get(review_db, "m2")["status"] == "pending"


def test_review_list_sorts_filters_and_survives_a_missing_database(
    review_db: Path, tmp_path: Path
) -> None:
    _enqueue(review_db, "m1", tool="distill", now=NOW)
    _enqueue(review_db, "m2", tool="evolve", now=datetime(2026, 12, 12, 11, tzinfo=UTC))
    review_queue.set_status(review_db, "m1", "accepted", now=datetime(2026, 12, 12, 12, tzinfo=UTC))
    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert [row["memory_id"] for row in payload["records"]] == ["m1", "m2"]
    assert "data" not in payload["records"][0]

    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {"tool": "evolve"}, None, journal=_journal(tmp_path)
    )
    assert [row["memory_id"] for row in payload["records"]] == ["m2"]
    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {"status": "bogus"}, None, journal=_journal(tmp_path)
    )
    assert status == 400

    review_db.write_text("not a database", encoding="utf-8")
    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {}, None, journal=_journal(tmp_path)
    )
    assert (status, payload["ok"], payload["records"]) == (200, True, [])


# --- 检索开关 --------------------------------------------------------------


def test_review_gate_off_keeps_pending_rows_visible(
    review_db: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_GATE", False)
    world.add("m1", PLAIN, kind="fact", source="distilled_fact", score=0.9)
    _enqueue(review_db, "m1")

    found = ai_memory_search.memory_search(PLAIN, mode="semantic")
    assert "m1" in {item["id"] for item in found["results"]}
    assert "m1" in {item["id"] for item in ai_memory_search.memory_brief(limit=10)["memories"]}


def test_review_gate_on_hides_held_rows_but_keeps_accepted(
    review_db: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_GATE", True)
    for point_id in ("pending1", "rejected1", "accepted1"):
        world.add(point_id, PLAIN + " " + point_id, kind="fact", source="distilled_fact", score=0.9)
    _enqueue(review_db, "pending1", tool="distill")
    _enqueue(review_db, "rejected1", tool="distill")
    _enqueue(review_db, "accepted1", tool="distill")
    review_queue.set_status(review_db, "rejected1", "rejected")
    review_queue.set_status(review_db, "accepted1", "accepted")

    search_ids = {
        item["id"] for item in ai_memory_search.memory_search(PLAIN, mode="semantic")["results"]
    }
    brief_ids = {item["id"] for item in ai_memory_search.memory_brief(limit=10)["memories"]}
    list_ids = {item["id"] for item in ai_memory_search.memory_list(limit=10)["results"]}
    for ids in (search_ids, brief_ids, list_ids):
        assert "accepted1" in ids
        assert {"pending1", "rejected1"}.isdisjoint(ids)
    assert ai_memory_search.memory_get("pending1")["ok"] is True


def test_review_gate_on_read_failure_does_not_empty_results(
    review_db: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_GATE", True)
    world.add("m1", PLAIN, kind="fact", source="distilled_fact", score=0.9)
    _enqueue(review_db, "m1")
    review_db.write_text("not a database", encoding="utf-8")

    found = ai_memory_search.memory_search(PLAIN, mode="semantic")
    assert "m1" in {item["id"] for item in found["results"]}


# --- 审核范围 --------------------------------------------------------------


def test_low_trust_scope_queues_only_what_staging_held_back() -> None:
    plain = {"data": PLAIN, "category": "fact", "source": "distilled_fact"}
    assert policy.needs_review(plain, "all") is True
    assert policy.needs_review(plain, "low_trust") is False
    assert policy.needs_review({**plain, "staging": True}, "low_trust") is True
    assert policy.needs_review({**plain, "staging": "true"}, "low_trust") is True


def test_low_trust_scope_also_reads_the_writer_name() -> None:
    payload = {
        "data": PLAIN,
        "category": "fact",
        "source": "distilled_fact",
        "provenance_writer": "hook",
    }
    assert policy.needs_review(payload, "low_trust") is False
    assert policy.needs_review(payload, "low_trust", low_writers=("hook",)) is True
    assert policy.needs_review(payload, "low_trust", low_writers=("HOOK",)) is True


def test_low_trust_scope_keeps_summaries_in_the_queue() -> None:
    summary = {"data": "digest", "source": policy.SUMMARY_LAYER_SOURCE}
    assert policy.needs_review(summary, "low_trust") is True


def test_scope_parsing_falls_back_to_full_review() -> None:
    assert policy.parse_review_scope("low-trust") == "low_trust"
    assert policy.parse_review_scope(" LOW_TRUST ") == "low_trust"
    assert policy.parse_review_scope(None) == "all"
    assert policy.parse_review_scope("everything") == "all"


def test_low_trust_scope_skips_the_queue_for_a_trusted_product(
    review_db: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "low_trust")
    action = consolidate.Action(op="add", category="fact", text=PLAIN)

    stored = bg._store_fact(
        "global", "global", None, action, "ep1", sources=(PLAIN,), review_tool="distill"
    )

    assert stored
    assert _rows(review_db) == []


# --- 过期归档 --------------------------------------------------------------


def _archive_rows(path: Path) -> list[sqlite3.Row]:
    if not path.exists():
        return []
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute("SELECT * FROM review_archive ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def test_expire_moves_only_pending_rows_past_the_ttl(review_db: Path) -> None:
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    _enqueue(review_db, "fresh", now=datetime(2026, 12, 13, 8, 30, tzinfo=UTC))
    _enqueue(review_db, "decided", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    review_queue.set_status(review_db, "decided", "accepted")

    moved = review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))

    assert moved == 1
    assert [row["memory_id"] for row in _rows(review_db)] == ["fresh", "decided"]
    archived = _archive_rows(review_db)
    assert [(row["memory_id"], row["reason"]) for row in archived] == [("old", "expired")]


def test_expire_is_off_when_the_ttl_is_zero(review_db: Path) -> None:
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))

    assert review_archive.expire(review_db, 0) == 0
    assert len(_rows(review_db)) == 1
    assert _archive_rows(review_db) == []


def test_expire_releases_the_gate_and_restore_puts_the_row_back(
    review_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_GATE", True)
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    assert review_queue.is_held(review_db, "old") is True

    review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))
    assert review_queue.held_ids(review_db) == frozenset()

    archived_id = int(_archive_rows(review_db)[0]["id"])
    later = datetime(2026, 12, 13, 10, tzinfo=UTC)
    ok, error = review_archive.restore(review_db, archived_id, now=later)

    assert (ok, error) == (True, None)
    row = review_queue.get(review_db, "old")
    assert row is not None
    assert row["status"] == "pending"
    assert row["created_at"] == "2026-12-13T10:00:00+00:00"
    assert _archive_rows(review_db) == []


def test_restore_refuses_when_the_memory_is_already_queued(review_db: Path) -> None:
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))
    archived_id = int(_archive_rows(review_db)[0]["id"])
    _enqueue(review_db, "old", now=datetime(2026, 12, 13, 9, tzinfo=UTC))

    ok, error = review_archive.restore(review_db, archived_id)

    assert (ok, error) == (False, "memory already in the review queue")
    assert len(_archive_rows(review_db)) == 1


def test_forget_drops_the_archive_row_only(review_db: Path) -> None:
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))
    archived_id = int(_archive_rows(review_db)[0]["id"])

    assert review_archive.forget(review_db, archived_id) is True
    assert _archive_rows(review_db) == []
    assert review_queue.get(review_db, "old") is None
    assert review_archive.forget(review_db, archived_id) is False


def test_archive_routes_list_restore_and_forget(review_db: Path, tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    assert dashboard.methods_for("/dashboard/review-archive") == "GET, OPTIONS"
    assert dashboard.methods_for("/dashboard/review-archive/restore") == "POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/review-archive/forget") == "POST, OPTIONS"

    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))

    status, payload = dashboard.handle(
        "GET", "/dashboard/review-archive", {}, None, journal=journal
    )
    assert status == 200
    assert [record["memory_id"] for record in payload["records"]] == ["old"]
    archived_id = payload["records"][0]["id"]

    status, payload = dashboard.handle(
        "POST",
        "/dashboard/review-archive/restore",
        {},
        {"archive_id": archived_id},
        journal=journal,
    )
    assert (status, payload["status"]) == (200, "pending")

    for body in ({"archive_id": 0}, {"archive_id": "3"}, {}):
        status, payload = dashboard.handle(
            "POST", "/dashboard/review-archive/restore", {}, body, journal=journal
        )
        assert status == 400

    status, payload = dashboard.handle(
        "POST", "/dashboard/review-archive/forget", {}, {"archive_id": archived_id}, journal=journal
    )
    assert (status, payload["ok"]) == (404, False)


def test_archive_listing_rejects_an_unknown_tool(review_db: Path, tmp_path: Path) -> None:
    status, payload = dashboard.handle(
        "GET", "/dashboard/review-archive", {"tool": "nope"}, None, journal=_journal(tmp_path)
    )

    assert status == 400
    assert "tool must be" in payload["error"]


def test_queue_reads_the_writer_when_staging_was_cleared(
    review_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "low_trust")

    bg._queue_review(
        "absorb",
        "m1",
        user_id="global",
        project="",
        payload={
            "data": PLAIN,
            "category": "fact",
            "source": "hook:stop",
            "provenance_writer": "hook",
        },
    )

    assert [row["memory_id"] for row in _rows(review_db)] == ["m1"]


def test_queue_skips_a_product_from_a_trusted_writer(
    review_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "low_trust")

    bg._queue_review(
        "absorb",
        "m2",
        user_id="global",
        project="",
        payload={
            "data": PLAIN,
            "category": "fact",
            "source": "document",
            "provenance_writer": "user",
        },
    )

    assert _rows(review_db) == []


def test_maintenance_sweep_uses_the_ttl_setting(
    review_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    _enqueue(review_db, "old", now=datetime.now(UTC) - timedelta(hours=2))
    monkeypatch.setattr(rt, "REVIEW_TTL_HOURS", 1.0)

    assert bg._expire_review_queue() is True
    assert _rows(review_db) == []
    assert [row["memory_id"] for row in _archive_rows(review_db)] == ["old"]


def test_maintenance_sweep_is_off_at_zero(review_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enqueue(review_db, "old", now=datetime(2026, 12, 10, 9, tzinfo=UTC))
    monkeypatch.setattr(rt, "REVIEW_TTL_HOURS", 0.0)

    assert bg._expire_review_queue() is False
    assert len(_rows(review_db)) == 1


def test_expire_counts_from_the_last_time_the_row_entered_pending(review_db: Path) -> None:
    _enqueue(review_db, "refreshed", now=datetime(2026, 12, 8, 9, tzinfo=UTC))
    _enqueue(review_db, "refreshed", now=datetime(2026, 12, 13, 8, tzinfo=UTC), refresh=True)

    moved = review_archive.expire(review_db, 24, now=datetime(2026, 12, 13, 9, tzinfo=UTC))

    assert moved == 0
    assert [row["memory_id"] for row in _rows(review_db)] == ["refreshed"]


def test_review_dry_run_lists_rows_without_changing_status(review_db: Path) -> None:
    _enqueue(review_db, "m1")
    before = [dict(row) for row in _rows(review_db)]

    preview = review_api.memory_review_decide("accept", memory_id="m1", dry_run=True)
    batch = review_api.decide_batch({"memory_ids": ["m1"], "decision": "reject", "dry_run": True})

    assert preview["ok"] is True
    assert preview["dry_run"] is True
    assert preview["items"][0]["memory_id"] == "m1"
    assert preview["items"][0]["status"] == "pending"
    assert preview["items"][0]["target"] == "accepted"
    assert batch[0] == 200
    assert batch[1]["dry_run"] is True
    assert [dict(row) for row in _rows(review_db)] == before
    assert review_queue.get(review_db, "m1")["status"] == "pending"
