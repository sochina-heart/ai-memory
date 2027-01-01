"""合并视图与保留策略：规则匹配、设置、预演/执行、定时、仪表盘路由。

用临时 SQLite 和 fake world，不连真 Qdrant，不调嵌入或对话模型。
对应 docs/testing/2026-12-15-pending-dedupe-panel-retention.md 的待生成清单。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import (
    ai_memory_background,
    dashboard,
    dedupe_backfill,
    dedupe_candidates,
    policy,
    retention,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests.marks import test_user as mark_user

NOW = datetime(2026, 1, 11, 0, 0, 0, tzinfo=UTC)
OLD = "2026-01-01T00:00:00+00:00"


def _rule(
    rule_id: int = 1,
    *,
    project: str = "",
    user_id: str = "",
    category: str = "",
    ttl_days: int = 10,
) -> dict[str, Any]:
    return {
        "id": rule_id,
        "project": project,
        "scope_id": user_id,
        "category": category,
        "ttl_days": ttl_days,
    }


def _payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "scope_id": mark_user("alice"),
        "data": "alpha beta",
        "project": "",
        "category": "fact",
        "kind": "fact",
        "source": "distilled_fact",
        "updated_at": OLD,
    }
    if "user_id" in overrides and "scope_id" not in overrides:
        overrides = dict(overrides)
        overrides["scope_id"] = overrides.pop("user_id")
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _reset_apply_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retention, "_APPLY_OFFSET", None)


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", path)
    return path


def _request(
    method: str,
    path: str,
    *,
    tmp_path: Path,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    journal = ActivityLog(tmp_path, enabled=False)
    return dashboard.handle(method, path, {}, body, journal=journal)


# --- 纯函数 ---------------------------------------------------------------


def test_blank_rule_matches_any_point_and_filled_fields_must_equal() -> None:
    payload = _payload(project="repo", user_id=mark_user("alice"), category="fact")
    blank = _rule(1)
    assert retention.matching_rule(payload, [blank]) == blank
    assert retention.matching_rule(payload, [_rule(1, project="other")]) is None
    assert retention.matching_rule(payload, [_rule(1, user_id=mark_user("bob"))]) is None
    assert retention.matching_rule(payload, [_rule(1, category="decision")]) is None
    exact = _rule(1, project="repo", user_id=mark_user("alice"), category="fact")
    assert retention.matching_rule(payload, [exact]) == exact


def test_more_specific_rule_wins_and_equal_specificity_keeps_smaller_id() -> None:
    payload = _payload(project="repo", user_id=mark_user("alice"), category="fact")
    broad = _rule(1, ttl_days=10)
    narrow = _rule(2, project="repo", ttl_days=20)
    assert retention.matching_rule(payload, [broad, narrow])["id"] == 2

    later_but_smaller = _rule(3, project="repo")
    earlier_but_bigger = _rule(5, project="repo")
    assert retention.matching_rule(payload, [earlier_but_bigger, later_but_smaller])["id"] == 3


def test_protected_core_and_hidden_points_have_no_decision() -> None:
    rules = [_rule(1, ttl_days=1)]
    for flag in (
        {"protected": True},
        {"core": True, "core_slot": "who"},
        {"invalid_at": "2025-01-01T00:00:00+00:00"},
    ):
        assert retention.classify(_payload(**flag), rules, 0, NOW) is None


def test_expired_point_is_listed_even_when_a_ttl_rule_matches() -> None:
    payload = _payload(expiration_date="2026-01-05T00:00:00+00:00")
    decision = retention.classify(payload, [_rule(1, ttl_days=1)], 0, NOW)
    assert decision is not None
    assert decision["reason"] == "expired"
    assert decision["action"] == "listed"
    assert decision["rule_id"] is None


def test_ttl_needs_the_full_number_of_days_and_reports_the_rule_id() -> None:
    rule = _rule(7, ttl_days=10)
    hit = retention.classify(_payload(), [rule], 0, NOW)
    assert hit is not None
    assert hit["reason"] == "ttl"
    assert hit["action"] == "invalidate"
    assert hit["rule_id"] == 7

    one_day_short = _payload(updated_at="2026-01-02T00:00:00+00:00")
    assert retention.classify(one_day_short, [rule], 0, NOW) is None


def test_orphan_reason_ttl_precedence_and_zero_days() -> None:
    payload = _payload()
    orphan = retention.classify(payload, [], 10, NOW)
    assert orphan is not None
    assert orphan["reason"] == "orphan"
    assert orphan["action"] == "invalidate"
    assert orphan["rule_id"] is None

    both = retention.classify(payload, [_rule(1, ttl_days=10)], 10, NOW)
    assert both is not None and both["reason"] == "ttl"

    assert retention.classify(payload, [], 0, NOW) is None


def test_documents_summaries_and_provenanced_facts_are_not_orphans() -> None:
    assert retention.is_orphan(_payload()) is True
    for extra in (
        {"source": "document"},
        {"source": policy.SUMMARY_LAYER_SOURCE},
        {"episode_id": "ep-1"},
        {"provenance_ref": "source-1"},
        {"episode_ids": ["ep-1"]},
    ):
        assert retention.is_orphan(_payload(**extra)) is False


def test_points_without_any_timestamp_are_never_selected() -> None:
    payload = _payload()
    payload.pop("updated_at")
    assert retention.age_days(payload, NOW) is None
    assert retention.classify(payload, [_rule(1, ttl_days=1)], 1, NOW) is None


# --- 规则和设置 -----------------------------------------------------------


def test_settings_view_inserts_the_default_row_once(db: Path) -> None:
    expected = {"enabled": False, "interval_hours": 24, "orphan_days": 0, "last_run": ""}
    assert retention.settings_view(db) == expected
    assert retention.settings_view(db) == expected
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM retention_setting").fetchone()[0] == 1


def test_save_settings_validates_and_keeps_stored_values(db: Path) -> None:
    saved = retention.save_settings(db, enabled=True, interval_hours=48, orphan_days=30)
    assert saved["ok"] is True
    assert (saved["enabled"], saved["interval_hours"], saved["orphan_days"]) == (True, 48, 30)

    invalid = (
        {"enabled": 1, "interval_hours": 24, "orphan_days": 0},
        {"enabled": True, "interval_hours": 0, "orphan_days": 0},
        {"enabled": True, "interval_hours": 169, "orphan_days": 0},
        {"enabled": True, "interval_hours": True, "orphan_days": 0},
        {"enabled": True, "interval_hours": 24, "orphan_days": -1},
        {"enabled": True, "interval_hours": 24, "orphan_days": 3651},
        {"enabled": True, "interval_hours": 24, "orphan_days": True},
    )
    for kwargs in invalid:
        assert retention.save_settings(db, **kwargs)["ok"] is False

    view = retention.settings_view(db)
    assert (view["enabled"], view["interval_hours"], view["orphan_days"]) == (True, 48, 30)


def test_upsert_rule_folds_one_scope_and_validates_fields(db: Path) -> None:
    first = retention.upsert_rule(
        db, project="repo", user_id=mark_user("alice"), category="fact", ttl_days=10
    )
    assert first["ok"] is True and len(first["rules"]) == 1

    second = retention.upsert_rule(
        db, project="repo", user_id=mark_user("alice"), category="fact", ttl_days=30
    )
    assert second["ok"] is True and len(second["rules"]) == 1
    assert second["rules"][0]["ttl_days"] == 30

    retention.upsert_rule(db, project="repo", user_id=mark_user("bob"), category="fact", ttl_days=5)
    assert len(retention.list_rules(db)) == 2

    invalid = (
        ("repo", mark_user("alice"), "bogus", 10),
        ("repo", mark_user("alice"), "", 0),
        ("repo", mark_user("alice"), "", 3651),
        ("repo", mark_user("alice"), "", True),
    )
    for project, user_id, category, days in invalid:
        result = retention.upsert_rule(
            db, project=project, user_id=user_id, category=category, ttl_days=days
        )
        assert result["ok"] is False
    assert len(retention.list_rules(db)) == 2


def test_delete_rule_only_removes_an_existing_id(db: Path) -> None:
    retention.upsert_rule(
        db, project="repo", user_id=mark_user("alice"), category="fact", ttl_days=10
    )
    rule_id = retention.list_rules(db)[0]["id"]
    deleted = retention.delete_rule(db, rule_id)
    assert deleted["ok"] is True and deleted["rules"] == []
    assert retention.delete_rule(db, rule_id)["ok"] is False


# --- 预演和执行 -----------------------------------------------------------


def test_preview_reports_hits_without_writing_anything(world: Any, db: Path) -> None:
    retention.upsert_rule(db, project="", user_id="", category="", ttl_days=10)
    world.add("hit", "alpha beta", user_id=mark_user("alice"), updated_at=OLD)
    world.add("keep", "fresh", user_id=mark_user("alice"), updated_at="2026-01-10T00:00:00+00:00")
    before = {point_id: dict(payload) for point_id, payload in world.points.items()}

    result = retention.preview(db, now=NOW)
    assert result["ok"] is True and result["dry_run"] is True
    hits = [row for row in result["candidates"] if row["action"] == "invalidate"]
    assert [row["id"] for row in hits] == ["hit"]
    assert hits[0]["reason"] == "ttl" and hits[0]["rule_id"] is not None
    assert "alpha beta" in hits[0]["excerpt"]

    assert world.points == before
    assert world.waits == []
    assert retention._settings_row(db, insert=False) is None


def test_apply_marks_only_invalidate_hits(world: Any, db: Path) -> None:
    retention.upsert_rule(db, project="", user_id="", category="fact", ttl_days=10)
    retention.save_settings(db, enabled=False, interval_hours=24, orphan_days=10)
    world.add("ttl-hit", "ttl text", user_id=mark_user("alice"), category="fact", updated_at=OLD)
    world.add(
        "orphan-hit",
        "orphan text",
        user_id=mark_user("alice"),
        category="decision",
        kind="fact",
        source="distilled_fact",
        updated_at=OLD,
    )
    world.add(
        "expired",
        "expired text",
        user_id=mark_user("alice"),
        category="fact",
        expiration_date="2026-01-05T00:00:00+00:00",
        updated_at=OLD,
    )
    world.add(
        "protected",
        "pinned",
        user_id=mark_user("alice"),
        category="fact",
        protected=True,
        updated_at=OLD,
    )
    world.add(
        "core",
        "who",
        user_id=mark_user("alice"),
        category="fact",
        core=True,
        core_slot="who",
        updated_at=OLD,
    )
    before = {point_id: dict(payload) for point_id, payload in world.points.items()}

    result = retention.apply(db, now=NOW)
    assert result["ok"] is True
    assert result["counts"]["ttl"] == 1
    assert result["counts"]["orphan"] == 1
    assert result["counts"]["expired"] == 1
    assert result["invalidated"] == 2

    for point_id, reason in (("ttl-hit", "ttl"), ("orphan-hit", "orphan")):
        payload = world.points[point_id]
        assert payload["retention_reason"] == reason
        assert payload["invalid_at"] and payload["valid_to"]
    for point_id in ("expired", "protected", "core"):
        assert world.points[point_id] == before[point_id]


def test_apply_without_the_write_lock_reports_busy_without_touching_last_run(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    retention.upsert_rule(db, project="", user_id="", category="", ttl_days=1)
    world.add("hit", "old", user_id=mark_user("alice"), updated_at=OLD)
    retention.save_settings(db, enabled=False, interval_hours=24, orphan_days=0)
    retention._touch_last_run(db, datetime(2025, 1, 1, tzinfo=UTC))
    before = retention._settings_row(db, insert=False)["last_run"]

    monkeypatch.setattr(rt, "_acquire_write_lock", lambda scope: False)
    result = retention.apply(db, now=NOW)
    assert result["ok"] is False
    assert result["error"] == "memory store is busy, retry shortly"
    assert "invalid_at" not in world.points["hit"]
    assert world.waits == []
    assert retention._settings_row(db, insert=False)["last_run"] == before


def test_apply_caps_fifty_and_resumes_from_the_same_page(world: Any, db: Path) -> None:
    retention.settings_view(db)
    retention.upsert_rule(db, project="", user_id="", category="", ttl_days=1)
    for index in range(60):
        world.add(f"p{index:02d}", f"text {index}", user_id=mark_user("alice"), updated_at=OLD)

    first = retention.apply(db, now=NOW)
    assert first["ok"] is True and first["truncated"] is True
    assert first["invalidated"] == 50
    assert retention._settings_row(db, insert=False)["last_run"] == ""
    marked = [i for i in range(60) if "invalid_at" in world.points[f"p{i:02d}"]]
    assert len(marked) == 50

    second = retention.apply(db, now=NOW)
    assert second["ok"] is True and second["truncated"] is False
    assert second["invalidated"] == 10
    assert all("invalid_at" in world.points[f"p{i:02d}"] for i in range(60))
    assert retention._settings_row(db, insert=False)["last_run"] != ""


def test_preview_and_apply_without_qdrant_fail(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    assert retention.preview(db)["ok"] is False
    assert retention.apply(db)["ok"] is False


def test_scroll_failure_reports_scan_failed(world: Any, db: Path) -> None:
    world.qdrant.fail_scroll = True
    preview = retention.preview(db)
    applied = retention.apply(db)
    assert preview["ok"] is False and preview["error"] == "retention scan failed"
    assert applied["ok"] is False and applied["error"] == "retention scan failed"


# --- 定时 -----------------------------------------------------------------


def test_maybe_apply_without_a_settings_row_does_nothing(db: Path) -> None:
    assert retention.maybe_apply() is False
    assert retention._settings_row(db, insert=False) is None


def test_maybe_apply_respects_enabled_and_the_interval(db: Path) -> None:
    retention.save_settings(db, enabled=False, interval_hours=1, orphan_days=0)
    assert retention.maybe_apply() is False

    retention.save_settings(db, enabled=True, interval_hours=168, orphan_days=0)
    retention._touch_last_run(db, datetime.now(UTC))
    assert retention.maybe_apply() is False


def test_maybe_apply_marks_the_same_hits_when_due(world: Any, db: Path) -> None:
    retention.upsert_rule(db, project="", user_id="", category="", ttl_days=1)
    world.add("hit", "old", user_id=mark_user("alice"), updated_at=OLD)
    retention.save_settings(db, enabled=True, interval_hours=1, orphan_days=0)
    retention._touch_last_run(db, datetime(2020, 1, 1, tzinfo=UTC))

    assert retention.maybe_apply() is True
    assert "invalid_at" in world.points["hit"]


def test_maintenance_loop_logs_a_retention_failure_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> bool:
        raise RuntimeError("retention exploded")

    monkeypatch.setattr(retention, "maybe_apply", boom)
    monkeypatch.setattr(rt, "TALLY", False)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP", False)
    monkeypatch.setattr(ai_memory_background, "_tally_next", float("inf"))
    monkeypatch.setattr(ai_memory_background, "_workflow_review_next", float("inf"))

    far = float("inf")
    assert ai_memory_background._run_due_maintenance(
        next_backfill=far, next_evolve=far, next_cold=far, next_purge=far
    ) == (far, far, far, far, False)


# --- 仪表盘路由 -----------------------------------------------------------


def test_methods_for_covers_the_retention_routes() -> None:
    assert dashboard.methods_for("/dashboard/retention") == "GET, POST, OPTIONS"
    for path in (
        "/dashboard/retention/rules",
        "/dashboard/retention/rules/delete",
        "/dashboard/retention/preview",
        "/dashboard/retention/apply",
    ):
        assert dashboard.methods_for(path) == "POST, OPTIONS"


def test_get_retention_returns_settings_and_rules(db: Path, tmp_path: Path) -> None:
    retention.upsert_rule(
        db, project="repo", user_id=mark_user("alice"), category="fact", ttl_days=9
    )
    status, body = _request("GET", "/dashboard/retention", tmp_path=tmp_path)
    assert status == 200 and body["ok"] is True
    assert body["settings"]["enabled"] is False
    assert [rule["ttl_days"] for rule in body["rules"]] == [9]


def test_save_settings_route_rejects_missing_fields_without_changing_stored_values(
    db: Path, tmp_path: Path
) -> None:
    status, before = _request("GET", "/dashboard/retention", tmp_path=tmp_path)
    assert status == 200
    status, result = _request(
        "POST", "/dashboard/retention", body={"enabled": True}, tmp_path=tmp_path
    )
    assert status == 400 and result["ok"] is False

    status, after = _request("GET", "/dashboard/retention", tmp_path=tmp_path)
    assert status == 200 and after["settings"] == before["settings"]


def test_preview_route_does_not_write_but_apply_route_does(
    world: Any, db: Path, tmp_path: Path
) -> None:
    retention.upsert_rule(db, project="", user_id="", category="", ttl_days=1)
    world.add("hit", "old", user_id=mark_user("alice"), updated_at=OLD)

    status, preview = _request("POST", "/dashboard/retention/preview", tmp_path=tmp_path)
    assert status == 200 and preview["ok"] is True
    assert "invalid_at" not in world.points["hit"]

    status, applied = _request("POST", "/dashboard/retention/apply", tmp_path=tmp_path)
    assert status == 200 and applied["ok"] is True and applied["invalidated"] == 1
    assert "invalid_at" in world.points["hit"]


def test_dedupe_candidates_route_still_guards_merge_and_dismiss(
    world: Any, db: Path, tmp_path: Path
) -> None:
    world.add("keep", "keep text", user_id=mark_user("alice"))
    world.add("drop", "drop text", user_id=mark_user("alice"))
    dedupe_candidates.upsert(
        db,
        [
            {
                "left_id": "drop",
                "right_id": "keep",
                "suggested_keep": "keep",
                "relation": "near",
                "cosine": 0.8,
                "scope_id": mark_user("alice"),
                "project": "",
            }
        ],
    )
    row_id = dedupe_candidates.listing(db)["records"][0]["id"]

    status, bad = _request(
        "POST",
        "/dashboard/dedupe-candidates",
        body={"id": row_id, "action": "merge", "keep_id": "outsider"},
        tmp_path=tmp_path,
    )
    assert status == 400 and bad["ok"] is False
    assert "invalid_at" not in world.points["drop"]

    before = dict(world.points["drop"])
    status, dismissed = _request(
        "POST",
        "/dashboard/dedupe-candidates",
        body={"id": row_id, "action": "dismiss"},
        tmp_path=tmp_path,
    )
    assert status == 200 and dismissed["ok"] is True
    assert world.points["drop"] == before


# --- 近重候选的扫描与写库路由 ----------------------------------------------

_DEDUPE_SCAN_DEFAULTS: dict[str, Any] = {
    "running": False,
    "dry_run": True,
    "examined": 0,
    "failures": 0,
    "pairs": 0,
    "stored": 0,
    "report": "",
    "error": "",
    "truncated": False,
    "can_store": False,
    "project": "",
}


def _reset_dedupe_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dedupe_backfill, "_BUSY", False)
    monkeypatch.setattr(dedupe_backfill, "_THREAD", None)
    monkeypatch.setattr(dedupe_backfill, "_LAST_PAIRS", [])
    monkeypatch.setattr(dedupe_backfill, "_LAST", dict(_DEDUPE_SCAN_DEFAULTS))


def _dedupe_pair(**overrides: Any) -> dict[str, Any]:
    pair: dict[str, Any] = {
        "left_id": "a",
        "right_id": "b",
        "suggested_keep": "a",
        "relation": "near",
        "cosine": 0.9,
        "scope_id": mark_user("alice"),
        "project": "",
    }
    pair.update(overrides)
    return pair


def test_dedupe_candidates_route_returns_scan_without_memory_body(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_dedupe_scan(monkeypatch)
    body_text = "SECRET_MEMORY_BODY_ALPHA"
    world.add("a", body_text, user_id=mark_user("alice"))
    world.add("b", body_text + " more", user_id=mark_user("alice"))
    pair = _dedupe_pair(left_excerpt=body_text, right_excerpt=body_text + " more")
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kwargs: {
            "ok": True,
            "examined": 2,
            "failures": 0,
            "pairs": [pair],
            "truncated": False,
        },
    )
    assert dedupe_backfill.run(write_rows=False, directory=tmp_path)["ok"] is True

    status, payload = _request("GET", "/dashboard/dedupe-candidates", tmp_path=tmp_path)

    assert status == 200 and payload["ok"] is True
    assert payload["scan"]["examined"] == 2
    assert payload["scan"]["can_store"] is True
    assert payload["pagination"]["total"] == 0
    serialized = json.dumps(payload, ensure_ascii=False)
    assert body_text not in serialized
    assert pair["left_excerpt"] not in serialized

    assert dedupe_backfill.store_last()["ok"] is True
    status, listed = _request("GET", "/dashboard/dedupe-candidates", tmp_path=tmp_path)
    assert status == 200 and listed["pagination"]["total"] == 1
    assert body_text not in json.dumps(listed, ensure_ascii=False)


def test_dedupe_scan_post_is_dry_run_even_when_write_is_passed(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_dedupe_scan(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    pair = _dedupe_pair()

    def slow_scan(**_kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台扫描"
        return {
            "ok": True,
            "examined": 1,
            "failures": 0,
            "pairs": [pair],
            "truncated": False,
        }

    monkeypatch.setattr(dedupe_backfill, "scan", slow_scan)
    try:
        status, payload = _request(
            "POST",
            "/dashboard/dedupe-candidates",
            body={"action": "scan", "write": True},
            tmp_path=tmp_path,
        )
        assert status == 200 and payload["ok"] is True
        assert payload["scan"]["running"] is True
        assert payload["scan"]["dry_run"] is True
        assert entered.wait(5.0)
        assert dedupe_candidates.listing(db)["pagination"]["total"] == 0
    finally:
        release.set()
        thread = dedupe_backfill._THREAD
        if thread is not None:
            thread.join(10.0)
            assert not thread.is_alive()

    after = dedupe_backfill.snapshot()
    assert after["running"] is False
    assert after["dry_run"] is True
    assert after["can_store"] is True
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 0
    report = Path(after["report"])
    assert report.is_file()
    assert "只出报告" in report.read_text(encoding="utf-8")
