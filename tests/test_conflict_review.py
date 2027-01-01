"""冲突与失效建议：候选对、模型建议、人工确认、接口、定时任务和页面契约。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import (
    conflict_review,
    dashboard,
    dedupe_candidates,
    graphiti_memory,
    health_report,
    memory_audit,
    policy,
    secret_store,
)
from app.activity import ActivityLog
from tests import marks
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _pair(left: str = "a1", right: str = "a2", **overrides: Any) -> dict[str, Any]:
    pair: dict[str, Any] = {
        "source": "layer",
        "left_id": left,
        "right_id": right,
        "suggested_keep": "",
        "score": 0.9,
    }
    pair.update(overrides)
    return pair


def _suggestion(
    pair: dict[str, Any],
    action: str,
    *,
    keep_id: str | None = None,
    drop_id: str | None = None,
    reason: str = "理由",
    suggested: str = "建议",
) -> dict[str, Any]:
    return conflict_review._suggestion(
        pair,
        action,
        keep_id=keep_id,
        drop_id=drop_id,
        reason=reason,
        suggested=suggested,
    )


def _write_latest(suggestions: list[dict[str, Any]], **meta: Any) -> Path:
    body = {
        "meta": {
            "ran_at": conflict_review._now(),
            "elapsed_ms": 1.0,
            "pairs": len(suggestions),
            "reviewed": len(suggestions),
            "supersede": 0,
            "stale": 0,
            "conflict": 0,
            "duplicate": 0,
            "ignore": 0,
            "review": 0,
            "failed": 0,
            "model": "m",
            "limit": 20,
            **meta,
        },
        "suggestions": suggestions,
    }
    path = conflict_review._write_report(body)
    assert path is not None
    return path


def _setup_supersede(world: World, action: str = "supersede") -> str:
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    pair = _pair("a1", "a2")
    suggestion = _suggestion(
        pair,
        action,
        keep_id="a1",
        drop_id="a2",
        reason="新决定取代旧决定",
        suggested="保留新决定",
    )
    _write_latest([suggestion])
    return str(suggestion["suggestion_id"])


def _join() -> None:
    thread = conflict_review._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(conflict_review, "_BUSY", False)
    monkeypatch.setattr(conflict_review, "_THREAD", None)
    monkeypatch.setattr(
        conflict_review,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


@pytest.fixture()
def live_runtime(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    yield
    os.environ.clear()
    os.environ.update(saved_env)
    for name, value in saved_globals.items():
        setattr(rt, name, value)


def _runtime_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


def test_pairs_reads_dedupe_first_then_same_scope_layers_without_duplicates(
    world: World,
) -> None:
    text = "qdrant listens on port 6333 in production"
    world.add("core1", text, user_id=USER, core=True, core_slot="who")
    world.add("sum1", text, user_id=USER, source=policy.SUMMARY_LAYER_SOURCE)
    world.add(
        "fact1",
        text,
        user_id=USER,
        source=policy.FACT_LAYER_SOURCE,
        kind=policy.FACT_LAYER_KIND,
        category="fact",
    )
    world.add("core2", text, user_id=marks.test_user("bob"), core=True)
    world.add("sum2", text, user_id=marks.test_user("bob"), source=policy.SUMMARY_LAYER_SOURCE)
    world.add(
        "hidden_sum",
        text,
        user_id=USER,
        source=policy.SUMMARY_LAYER_SOURCE,
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    assert (
        dedupe_candidates.upsert(
            rt.BACKUP_HISTORY_DB,
            [
                {
                    "left_id": "core1",
                    "right_id": "fact1",
                    "suggested_keep": "core1",
                    "relation": "near",
                    "cosine": 0.95,
                    "user_id": USER,
                    "project": "",
                }
            ],
        )
        == 1
    )

    pairs = conflict_review._pairs(10)

    assert pairs[0]["source"] == "dedupe"
    assert (pairs[0]["left_id"], pairs[0]["right_id"]) == ("core1", "fact1")
    assert pairs[0]["suggested_keep"] == "core1"
    assert pairs[0]["score"] == 0.95
    keys = [frozenset((pair["left_id"], pair["right_id"])) for pair in pairs]
    assert len(keys) == len(set(keys))
    assert {
        frozenset(("core1", "fact1")),
        frozenset(("core1", "sum1")),
        frozenset(("sum1", "fact1")),
        frozenset(("core2", "sum2")),
    } == set(keys)
    # 跨 scope 不配对：核心与摘要只在各自 user_id 内组合。
    assert all("core1" not in key or "sum2" not in key for key in keys)
    assert all("core2" not in key or "sum1" not in key for key in keys)
    assert all("hidden_sum" not in key for key in keys)
    limited = conflict_review._pairs(2)
    assert len(limited) <= 2
    assert len({frozenset((p["left_id"], p["right_id"])) for p in limited}) == len(limited)


@pytest.mark.parametrize("action", ["supersede", "stale"])
@pytest.mark.parametrize(
    ("keep", "drop", "keep_id", "drop_id"),
    [("right", "left", "a2", "a1"), ("left", "right", "a1", "a2")],
)
def test_review_one_returns_keep_drop_and_suggestion_for_supersede_or_stale(
    action: str, keep: str, drop: str, keep_id: str, drop_id: str
) -> None:
    pair = _pair()
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {
                "action": action,
                "keep": keep,
                "drop": drop,
                "reason": "新决定更新",
                "suggested": "保留新决定",
            },
            ensure_ascii=False,
        )
    ]

    item = conflict_review._review_one(pair, {"data": "左侧"}, {"data": "右侧"}, llm)

    assert item["action"] == action
    assert item["keep_id"] == keep_id
    assert item["drop_id"] == drop_id
    assert item["reason"] == "新决定更新"
    assert item["suggested"] == "保留新决定"
    assert item["suggestion_id"] == "conflict:a1:a2"
    assert "error" not in item


@pytest.mark.parametrize(
    ("left_extra", "right_extra", "keep", "drop"),
    [
        ({"core": True}, {}, "right", "left"),
        ({}, {"protected": True}, "left", "right"),
    ],
)
def test_review_one_refuses_dropping_core_or_protected_memory(
    left_extra: dict[str, Any],
    right_extra: dict[str, Any],
    keep: str,
    drop: str,
) -> None:
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"action": "supersede", "keep": keep, "drop": drop, "reason": "x"},
            ensure_ascii=False,
        )
    ]

    item = conflict_review._review_one(
        _pair(),
        {"data": "左", **left_extra},
        {"data": "右", **right_extra},
        llm,
    )

    assert item["action"] == "review"
    assert item["keep_id"] is None
    assert item["drop_id"] is None
    assert item["error"] == "protected"
    assert "核心槽或受保护记忆" in item["reason"]


@pytest.mark.parametrize(
    ("raw", "expected_error"),
    [
        (
            {"action": "supersede", "keep": "left", "drop": "left", "reason": "x"},
            "side",
        ),
        ({"action": "stale", "keep": "left", "reason": "x"}, "side"),
        ({"action": "merge", "keep": "left", "drop": "right"}, "action"),
    ],
)
def test_review_one_maps_invalid_side_or_action_to_review(
    raw: dict[str, Any], expected_error: str
) -> None:
    llm = FakeLLM()
    llm.responses = [json.dumps(raw, ensure_ascii=False)]

    item = conflict_review._review_one(_pair(), {"data": "左"}, {"data": "右"}, llm)

    assert item["action"] == "review"
    assert item["keep_id"] is None
    assert item["drop_id"] is None
    assert item["error"] == expected_error


def test_run_marks_bad_pairs_and_keeps_going_when_model_throws(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a1", "正常左", user_id=USER)
    world.add("a2", "正常右", user_id=USER)
    world.add("b2", "只有右侧", user_id=USER)
    world.add("c1", "已失效", user_id=USER, invalid_at="2020-01-01T00:00:00+00:00")
    world.add("c2", "正常右", user_id=USER)
    world.add("d1", "", user_id=USER)
    world.add("d2", "正常右", user_id=USER)
    world.add("e1", "正常左", user_id=USER)
    world.add("e2", "正常右", user_id=USER)
    pairs = [
        _pair("a1", "a2"),
        _pair("b1", "b2"),
        _pair("c1", "c2"),
        _pair("d1", "d2"),
        _pair("e1", "e2"),
    ]
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: pairs)

    class FlakyLLM:
        def __init__(self) -> None:
            self.calls = 0

        def generate_response(self, messages: list[dict[str, str]]) -> str:
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"action": "ignore", "reason": "无关"}, ensure_ascii=False)
            raise RuntimeError("模型异常")

    llm = FlakyLLM()
    result = conflict_review.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["pairs"] == 5
    assert len(result["suggestions"]) == 5
    by_pair = {(item["left_id"], item["right_id"]): item for item in result["suggestions"]}
    assert by_pair[("a1", "a2")]["action"] == "ignore"
    assert "error" not in by_pair[("a1", "a2")]
    assert by_pair[("b1", "b2")]["action"] == "review"
    assert by_pair[("b1", "b2")]["error"] == "missing"
    assert by_pair[("c1", "c2")]["action"] == "review"
    assert by_pair[("c1", "c2")]["error"] == "hidden"
    assert by_pair[("d1", "d2")]["action"] == "review"
    assert by_pair[("d1", "d2")]["error"] == "empty"
    assert by_pair[("e1", "e2")]["action"] == "review"
    assert by_pair[("e1", "e2")]["error"] == "RuntimeError"
    assert llm.calls == 2
    assert Path(result["report"]).is_file()


@pytest.mark.parametrize("action", ["supersede", "stale"])
def test_decide_accepted_marks_drop_side_and_updates_chain_and_cache(
    world: World, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _setup_supersede(world, action)
    monkeypatch.setattr(rt, "HYBRID_ENABLED", True)
    rt.HYBRID_CACHE.upsert(USER, "a2", "旧决定：用 Debian 12")
    assert "a2" in rt.HYBRID_CACHE._owner

    result = conflict_review.decide(sid, "accepted")

    assert result["ok"] is True
    assert result["applied"] is True
    decision = result["suggestion"]["decision"]
    assert decision["decision"] == "accepted"
    assert decision["applied"] is True
    drop = world.points["a2"]
    assert drop["superseded_by"] == "a1"
    assert drop["invalid_at"]
    assert drop["valid_to"] == drop["invalid_at"]
    assert world.points["a1"]["supersedes"] == "a2"
    assert any(
        call.get("new_id") == "a1" and call.get("old_id") == "a2" for call in world.graph.superseded
    )
    assert "a2" not in rt.HYBRID_CACHE._owner
    audit = memory_audit.listing("a2")["records"]
    assert any(
        row["action"] == "conflict_supersede" and row["tool"] == "conflict_review" for row in audit
    )
    assert rt.WRITE_LOCK.acquire(blocking=False) is True
    rt.WRITE_LOCK.release()


def test_decide_accepted_keeps_existing_supersedes_on_keep_side(world: World) -> None:
    world.add("a1", "新决定", user_id=USER, supersedes="older")
    world.add("a2", "旧决定", user_id=USER)
    pair = _pair("a1", "a2")
    suggestion = _suggestion(pair, "supersede", keep_id="a1", drop_id="a2")
    _write_latest([suggestion])

    result = conflict_review.decide(str(suggestion["suggestion_id"]), "accepted")

    assert result["ok"] is True
    assert world.points["a1"]["supersedes"] == "older"
    assert world.points["a2"]["superseded_by"] == "a1"


def test_decide_accepted_for_other_actions_records_only(world: World) -> None:
    world.add("a1", "左", user_id=USER)
    world.add("a2", "右", user_id=USER)
    pair = _pair("a1", "a2")
    suggestion = _suggestion(pair, "conflict", reason="两条矛盾")
    _write_latest([suggestion])
    before = {key: dict(value) for key, value in world.points.items()}

    result = conflict_review.decide(str(suggestion["suggestion_id"]), "accepted")

    assert result["ok"] is True
    assert result["applied"] is False
    assert result["suggestion"]["decision"]["decision"] == "accepted"
    assert result["suggestion"]["decision"]["applied"] is False
    assert world.points == before
    assert any(
        row["action"] == "conflict_accepted" for row in memory_audit.listing("a1")["records"]
    )


def test_decide_dismissed_records_decision_and_does_not_touch_memory(world: World) -> None:
    sid = _setup_supersede(world)
    before = {key: dict(value) for key, value in world.points.items()}

    result = conflict_review.decide(sid, "dismissed")

    assert result["ok"] is True
    assert result["applied"] is False
    assert result["suggestion"]["decision"]["decision"] == "dismissed"
    assert world.points == before
    decisions = json.loads(conflict_review._decisions_path().read_text(encoding="utf-8"))
    assert decisions[sid]["decision"] == "dismissed"
    assert decisions[sid]["applied"] is False
    assert any(
        row["action"] == "conflict_dismissed" for row in memory_audit.listing("a1")["records"]
    )


def test_decide_rejects_unknown_id_bad_decision_and_write_lock_timeout(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _setup_supersede(world)
    before = {key: dict(value) for key, value in world.points.items()}

    unknown = conflict_review.decide("conflict:nope:none", "accepted")
    assert unknown == {"ok": False, "error": "没有这条建议"}
    bad = conflict_review.decide(sid, "maybe")
    assert bad == {"ok": False, "error": "decision must be accepted or dismissed"}
    decisions_path = conflict_review._decisions_path()
    assert not decisions_path.exists()

    monkeypatch.setattr(rt, "_acquire_write_lock", lambda scope: False)
    timed_out = conflict_review.decide(sid, "accepted")

    assert timed_out["ok"] is False
    assert timed_out["error"] == "写入繁忙，请稍后重试"
    assert world.points == before
    assert not decisions_path.exists()
    assert not any(
        row["action"] == "conflict_supersede" for row in memory_audit.listing("a2")["records"]
    )


def test_snapshot_merges_decisions_and_health_summary_has_only_counts_and_ids(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_pair = _pair("a1", "a2")
    second_pair = _pair("a3", "a4")
    first = _suggestion(
        first_pair,
        "supersede",
        keep_id="a1",
        drop_id="a2",
        reason="SECRET_REASON_TEXT",
        suggested="SECRET_SUGGEST_TEXT",
    )
    second = _suggestion(
        second_pair,
        "conflict",
        reason="SECRET_CONFLICT_REASON",
        suggested="SECRET_CONFLICT_SUGGEST",
    )
    _write_latest([first, second])
    conflict_review._write_decisions(
        {
            str(first["suggestion_id"]): {
                "decision": "dismissed",
                "decided_at": "2026-12-20T10:00:00+08:00",
                "action": "supersede",
                "keep_id": "a1",
                "drop_id": "a2",
                "applied": False,
            }
        }
    )

    view = conflict_review.snapshot()

    by_sid = {item["suggestion_id"]: item for item in view["suggestions"]}
    assert by_sid[first["suggestion_id"]]["decision"]["decision"] == "dismissed"
    assert by_sid[first["suggestion_id"]]["decision"]["applied"] is False
    assert "decision" not in by_sid[second["suggestion_id"]]

    summary = conflict_review.health_summary()
    assert summary["enabled"] is bool(rt.CONFLICT_REVIEW)
    assert summary["counts"] == {"conflict": 1}
    assert len(summary["items"]) == 1
    item = summary["items"][0]
    assert set(item) == {
        "suggestion_id",
        "action",
        "left_id",
        "right_id",
        "keep_id",
        "drop_id",
    }
    assert item["suggestion_id"] == second["suggestion_id"]
    encoded = json.dumps(summary, ensure_ascii=False)
    for secret in (
        "SECRET_REASON_TEXT",
        "SECRET_SUGGEST_TEXT",
        "SECRET_CONFLICT_REASON",
        "SECRET_CONFLICT_SUGGEST",
    ):
        assert secret not in encoded

    monkeypatch.setattr(graphiti_memory, "enabled", lambda: False)
    report = health_report.build()
    assert report["conflicts"] == summary
    assert "SECRET_CONFLICT_REASON" not in json.dumps(report["conflicts"], ensure_ascii=False)


def test_conflict_review_routes_read_run_refuse_and_decide(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _setup_supersede(world)

    status, view = dashboard.handle(
        "GET",
        "/dashboard/conflict-review",
        {},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert view["ok"] is True
    for key in (
        "suggestions",
        "meta",
        "running",
        "enabled",
        "interval",
        "limit",
        "history",
    ):
        assert key in view
    assert view["suggestions"][0]["suggestion_id"] == sid

    monkeypatch.setattr(conflict_review, "start", lambda: {"ok": True, "text": "冲突巡检已开始"})
    status, started = dashboard.handle(
        "POST",
        "/dashboard/conflict-review",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert started["ok"] is True
    assert started["text"] == "冲突巡检已开始"

    monkeypatch.setattr(conflict_review, "start", lambda: {"ok": False, "error": "冲突巡检进行中"})
    status, refused = dashboard.handle(
        "POST",
        "/dashboard/conflict-review",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 409
    assert refused["ok"] is False
    assert refused["error"] == "冲突巡检进行中"

    status, bad = dashboard.handle(
        "POST",
        "/dashboard/conflict-review/decide",
        {},
        {"suggestion_id": sid, "decision": "maybe"},
        journal=_journal(tmp_path),
    )
    assert status == 400
    assert bad["ok"] is False
    assert bad["error"] == "decision must be accepted or dismissed"
    assert (
        dashboard.handle(
            "POST",
            "/dashboard/conflict-review/decide",
            {},
            {"suggestion_id": sid},
            journal=_journal(tmp_path),
        )[0]
        == 400
    )

    status, decided = dashboard.handle(
        "POST",
        "/dashboard/conflict-review/decide",
        {},
        {"suggestion_id": sid, "decision": "accepted"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert decided["ok"] is True
    assert decided["decided"]["ok"] is True
    assert decided["decided"]["applied"] is True
    assert decided["decided"]["suggestion"]["decision"]["decision"] == "accepted"
    updated = next(item for item in decided["suggestions"] if item["suggestion_id"] == sid)
    assert updated["decision"]["decision"] == "accepted"
    assert updated["decision"]["applied"] is True
    assert world.points["a2"]["superseded_by"] == "a1"


def test_maybe_due_respects_off_interval_and_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_REVIEW", False)
    started: list[bool] = []
    monkeypatch.setattr(conflict_review, "start", lambda: started.append(True) or {"ok": True})
    conflict_review.maybe_due()
    assert started == []

    monkeypatch.setattr(rt, "CONFLICT_REVIEW", True)
    monkeypatch.setattr(rt, "CONFLICT_REVIEW_INTERVAL", 3600)
    state_path = conflict_review._state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_finished": conflict_review._now()}) + "\n",
        encoding="utf-8",
    )
    conflict_review.maybe_due()
    assert started == []

    state_path.write_text(
        json.dumps({"last_finished": "2020-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(conflict_review, "_BUSY", True)
    conflict_review.maybe_due()
    assert started == []

    monkeypatch.setattr(conflict_review, "_BUSY", False)
    conflict_review.maybe_due()
    assert started == [True]


def test_worker_writes_conflict_review_log_and_schedules_marks_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台巡检"
        return {
            "ok": True,
            "meta": {
                "pairs": 2,
                "reviewed": 2,
                "supersede": 1,
                "stale": 0,
                "conflict": 1,
                "duplicate": 0,
                "ignore": 0,
                "review": 0,
                "failed": 0,
                "model": "m",
                "elapsed_ms": 2.0,
            },
            "suggestions": [],
            "report": "",
        }

    monkeypatch.setattr(conflict_review, "run", slow_run)
    try:
        started = conflict_review.start()
        assert started["ok"] is True
        assert started["text"] == "冲突巡检已开始"
        assert entered.wait(5.0)
        status, payload = dashboard.handle(
            "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
        )
        assert status == 200
        job = next(item for item in payload["jobs"] if item["key"] == "conflict_review")
        assert job["running"] is True
    finally:
        release.set()
        _join()

    log_path = rt.BACKUP_HISTORY_DB.parent / "conflict_review" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["job"] == "conflict_review"
    assert record["ok"] is True
    assert record["text"] == "冲突巡检 2 对 · 取代 1 · 过时 0 · 矛盾 1"
    assert record["stats"]["pairs"] == 2
    _status, after = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    job = next(item for item in after["jobs"] if item["key"] == "conflict_review")
    assert job["running"] is False


def test_diagnostics_page_contract_for_conflict_panel() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")

    assert "{ value: 'conflicts', label: '冲突建议' }" in page
    for header in ("动作", "来源", "建议", "理由", "状态", "操作"):
        assert f"<th>{header}</th>" in page
    for label in ("取代", "过时", "矛盾", "重复", "忽略", "待人工"):
        assert f"'{label}'" in page
    assert "detail.left_id" in page and "detail.right_id" in page
    assert "item.suggested" in page and "item.reason" in page
    assert "item.decision" in page
    assert "已确认" in page and "已忽略" in page and "待处理" in page
    assert "item.decision ? (" in page
    assert "item.decision ? null : (" not in page
    assert "setPending({ suggestion: item, decision: 'accepted' })" in page
    assert "setPending({ suggestion: item, decision: 'dismissed' })" in page
    assert "确认\n" in page and "忽略\n" in page
    assert "标为已失效" in page and "只记录确认，不修改记忆" in page
    assert "只记录忽略，不修改记忆" in page
    assert (
        "pending.suggestion.action === 'supersede' || pending.suggestion.action === 'stale'" in page
    )
    assert "memory_add(" not in page
    assert "addMemory" not in page


def test_three_diagnostic_jobs_save_live_and_field_views_expose_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    env_keys = (
        "AI_MEMORY_EVAL_ANSWER",
        "AI_MEMORY_EVAL_ANSWER_INTERVAL",
        "AI_MEMORY_EVAL_ANSWER_LIMIT",
        "AI_MEMORY_EVAL_ANSWER_TOP_K",
        "AI_MEMORY_GAP_CLUSTER",
        "AI_MEMORY_GAP_CLUSTER_INTERVAL",
        "AI_MEMORY_GAP_CLUSTER_LIMIT",
        "AI_MEMORY_GAP_CLUSTER_DAYS",
        "AI_MEMORY_CONFLICT_REVIEW",
        "AI_MEMORY_CONFLICT_REVIEW_INTERVAL",
        "AI_MEMORY_CONFLICT_REVIEW_LIMIT",
    )
    for key in env_keys:
        monkeypatch.delenv(key, raising=False)
    rt.reload_operator_switches()
    assert rt.EVAL_ANSWER is False
    assert rt.EVAL_ANSWER_INTERVAL == 86400
    assert rt.EVAL_ANSWER_LIMIT == 30
    assert rt.EVAL_ANSWER_TOP_K == 5
    assert rt.GAP_CLUSTER is False
    assert rt.GAP_CLUSTER_INTERVAL == 86400
    assert rt.GAP_CLUSTER_LIMIT == 100
    assert rt.GAP_CLUSTER_DAYS == 30
    assert rt.CONFLICT_REVIEW is False
    assert rt.CONFLICT_REVIEW_INTERVAL == 86400
    assert rt.CONFLICT_REVIEW_LIMIT == 20

    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    cases = [
        (
            "eval_answer",
            {
                "eval_answer": True,
                "eval_answer_interval": 7200,
                "eval_answer_limit": 40,
                "eval_answer_top_k": 3,
            },
        ),
        (
            "gap_cluster",
            {
                "gap_cluster": True,
                "gap_cluster_interval": 7200,
                "gap_cluster_limit": 50,
                "gap_cluster_days": 14,
            },
        ),
        (
            "conflict_review",
            {
                "conflict_review": True,
                "conflict_review_interval": 7200,
                "conflict_review_limit": 10,
            },
        ),
    ]
    for key, values in cases:
        status, payload = dashboard._schedules_config({"key": key, "values": values})
        assert status == 200
        assert payload["restart_required"] is False
        job = next(item for item in payload["jobs"] if item["key"] == key)
        assert job["enabled"] is True

    assert rt.EVAL_ANSWER is True
    assert rt.EVAL_ANSWER_INTERVAL == 7200
    assert rt.EVAL_ANSWER_LIMIT == 40
    assert rt.EVAL_ANSWER_TOP_K == 3
    assert os.environ["AI_MEMORY_EVAL_ANSWER"] == "true"
    assert os.environ["AI_MEMORY_EVAL_ANSWER_INTERVAL"] == "7200"
    assert os.environ["AI_MEMORY_EVAL_ANSWER_LIMIT"] == "40"
    assert os.environ["AI_MEMORY_EVAL_ANSWER_TOP_K"] == "3"
    assert rt.GAP_CLUSTER is True
    assert rt.GAP_CLUSTER_INTERVAL == 7200
    assert rt.GAP_CLUSTER_LIMIT == 50
    assert rt.GAP_CLUSTER_DAYS == 14
    assert os.environ["AI_MEMORY_GAP_CLUSTER"] == "true"
    assert os.environ["AI_MEMORY_GAP_CLUSTER_INTERVAL"] == "7200"
    assert os.environ["AI_MEMORY_GAP_CLUSTER_LIMIT"] == "50"
    assert os.environ["AI_MEMORY_GAP_CLUSTER_DAYS"] == "14"
    assert rt.CONFLICT_REVIEW is True
    assert rt.CONFLICT_REVIEW_INTERVAL == 7200
    assert rt.CONFLICT_REVIEW_LIMIT == 10
    assert os.environ["AI_MEMORY_CONFLICT_REVIEW"] == "true"
    assert os.environ["AI_MEMORY_CONFLICT_REVIEW_INTERVAL"] == "7200"
    assert os.environ["AI_MEMORY_CONFLICT_REVIEW_LIMIT"] == "10"

    views = {
        view["name"]: view
        for view in secret_store.field_views(
            "runtime",
            [
                "eval_answer",
                "eval_answer_interval",
                "eval_answer_limit",
                "eval_answer_top_k",
                "gap_cluster",
                "gap_cluster_interval",
                "gap_cluster_limit",
                "gap_cluster_days",
                "conflict_review",
                "conflict_review_interval",
                "conflict_review_limit",
            ],
        )
    }
    expected = {
        "eval_answer": ("答案级评测", "bool", None, None),
        "eval_answer_interval": ("答案级评测间隔秒数（默认 86400）", "int", 3600, 31622400),
        "eval_answer_limit": ("答案级评测题数（默认 30）", "int", 1, 100),
        "eval_answer_top_k": ("答案级评测取前几条（默认 5）", "int", 1, 10),
        "gap_cluster": ("检索缺口聚类", "bool", None, None),
        "gap_cluster_interval": ("检索缺口聚类间隔秒数（默认 86400）", "int", 3600, 31622400),
        "gap_cluster_limit": ("缺口聚类取样上限（默认 100）", "int", 10, 500),
        "gap_cluster_days": ("缺口聚类回看天数（默认 30）", "int", 1, 365),
        "conflict_review": ("冲突与失效建议", "bool", None, None),
        "conflict_review_interval": ("冲突与失效建议间隔秒数（默认 86400）", "int", 3600, 31622400),
        "conflict_review_limit": ("冲突与失效建议每轮对数（默认 20）", "int", 1, 100),
    }
    assert set(views) == set(expected)
    for name, (label, input_type, low, high) in expected.items():
        view = views[name]
        assert view["label"] == label
        assert view["input"] == input_type
        assert view["optional"] is True
        assert view["group"] == "定时任务"
        assert view.get("low") == low
        assert view.get("high") == high


def _make_super(world: World, left: str, right: str, action: str = "supersede") -> str:
    world.add(left, f"新决定：{left}", user_id=USER)
    world.add(right, f"旧决定：{right}", user_id=USER)
    suggestion = _suggestion(
        _pair(left, right),
        action,
        keep_id=left,
        drop_id=right,
        reason="旧的被新的取代",
        suggested="保留新决定",
    )
    _write_latest([suggestion])
    return str(suggestion["suggestion_id"])


def _write_archive_file(name: str, suggestions: list[dict[str, Any]]) -> str:
    """Append one archived report to the rolling archive; return its record id."""
    from app import report_archive

    stamp = name[len("conflict-") : -len(".json")]
    rid = report_archive.append(
        conflict_review.directory(),
        "conflict",
        {
            "meta": {
                "ran_at": "2026-12-20T10:00:00+08:00",
                "elapsed_ms": 1.0,
                "pairs": len(suggestions),
                "reviewed": len(suggestions),
                "supersede": 0,
                "stale": 0,
                "conflict": len(suggestions),
                "duplicate": 0,
                "ignore": 0,
                "review": 0,
                "failed": 0,
                "model": "m",
                "limit": 20,
            },
            "suggestions": suggestions,
        },
        record_id=stamp,
    )
    assert rid is not None
    return rid


def test_conflict_route_selects_archived_report_and_reports_missing_or_unsafe_name(
    world: World,
    tmp_path: Path,
) -> None:
    sid = _setup_supersede(world)
    archived = _suggestion(
        _pair("z1", "z2"),
        "conflict",
        reason="两边有矛盾",
        suggested="人工判断",
    )
    archive_name = _write_archive_file("conflict-20261220T010000Z.json", [archived])
    dismissed = conflict_review.decide(str(archived["suggestion_id"]), "dismissed")
    assert dismissed["ok"] is True

    journal = _journal(tmp_path)
    status, view = dashboard.handle("GET", "/dashboard/conflict-review", {}, None, journal=journal)
    assert status == 200
    assert view["selected_report"] == "latest.json"
    assert view["report_error"] == ""
    names = {item["name"] for item in view["reports"]}
    assert "latest.json" in names and archive_name in names
    assert any(item["latest"] is True and item["name"] == "latest.json" for item in view["reports"])

    status, history = dashboard.handle(
        "GET", "/dashboard/conflict-review", {"report": archive_name}, None, journal=journal
    )
    assert status == 200
    assert history["selected_report"] == archive_name
    assert history["report_error"] == ""
    assert [item["suggestion_id"] for item in history["suggestions"]] == [archived["suggestion_id"]]
    assert history["suggestions"][0]["decision"]["decision"] == "dismissed"
    assert all(item["suggestion_id"] != sid for item in history["suggestions"])

    for bad in ("conflict-nope.json", "../conflict-20261220T010000Z.json", "sub/x.json"):
        status, missing = dashboard.handle(
            "GET", "/dashboard/conflict-review", {"report": bad}, None, journal=journal
        )
        assert status == 200
        assert missing["suggestions"] == []
        assert missing["selected_report"] == ""
        assert missing["report_error"] == "没有这份报告"


def test_decide_after_latest_overwritten_finds_archived_suggestion_and_merges_decision(
    world: World,
    tmp_path: Path,
) -> None:
    sid = _setup_supersede(world)
    archive_name = next(
        item["name"] for item in conflict_review.reports() if item["name"] != "latest.json"
    )
    # A newer run overwrites latest.json without the old suggestion.
    conflict_review.latest_path().write_text(
        json.dumps(
            {
                "meta": {"ran_at": "2026-12-21T12:00:00+08:00", "pairs": 0},
                "suggestions": [],
            }
        ),
        encoding="utf-8",
    )
    status, decided = dashboard.handle(
        "POST",
        "/dashboard/conflict-review/decide",
        {},
        {"suggestion_id": sid, "decision": "accepted", "report": archive_name},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert decided["ok"] is True
    assert decided["decided"]["ok"] is True and decided["decided"]["applied"] is True
    shown = next(item for item in decided["suggestions"] if item["suggestion_id"] == sid)
    assert shown["decision"]["decision"] == "accepted"
    assert shown["decision"]["applied"] is True
    assert world.points["a2"]["superseded_by"] == "a1"

    status, view = dashboard.handle(
        "GET",
        "/dashboard/conflict-review",
        {"report": archive_name},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert view["suggestions"][0]["decision"]["decision"] == "accepted"


@pytest.mark.parametrize("action", ["supersede", "stale"])
def test_decide_revoked_clears_invalid_fields_restores_history_cache_and_audit(
    world: World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(rt, "HYBRID_ENABLED", True)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER, valid_to="2099-01-01T00:00:00+00:00")
    suggestion = _suggestion(
        _pair("a1", "a2"),
        action,
        keep_id="a1",
        drop_id="a2",
        reason="新决定取代旧决定",
        suggested="保留新决定",
    )
    _write_latest([suggestion])
    sid = str(suggestion["suggestion_id"])
    rt.HYBRID_CACHE.upsert(USER, "a2", "旧决定：用 Debian 12")
    accepted = conflict_review.decide(sid, "accepted")
    assert accepted["ok"] is True and accepted["applied"] is True
    assert world.points["a2"]["superseded_by"] == "a1"
    assert world.points["a1"]["supersedes"] == "a2"
    assert "a2" not in rt.HYBRID_CACHE._owner

    # Graph projection restore failure must not block the revoke.
    def broken_restore(**kwargs: Any) -> None:
        del kwargs
        raise RuntimeError("graph down")

    monkeypatch.setattr(rt.GRAPH, "restore_supersede", broken_restore, raising=False)
    revoked = conflict_review.decide(sid, "revoked")
    assert revoked["ok"] is True
    assert revoked["applied"] is False and revoked["revoked"] is True
    record = revoked["suggestion"]["decision"]
    assert record["decision"] == "revoked"
    assert record["revoked_at"] and record["applied"] is False
    assert record["revoked_applied"] is True

    drop = world.points["a2"]
    for key in ("invalid_at", "superseded_by"):
        assert key not in drop
    assert drop["valid_to"] == "2099-01-01T00:00:00+00:00"
    assert "supersedes" not in world.points["a1"]
    assert "a2" in rt.HYBRID_CACHE._owner
    audit = memory_audit.listing("a2")["records"]
    assert any(
        row["action"] == "conflict_revoke" and row["tool"] == "conflict_review" for row in audit
    )
    saved = json.loads(conflict_review._decisions_path().read_text(encoding="utf-8"))
    assert saved[sid]["decision"] == "revoked" and saved[sid]["applied"] is False


def test_revoke_restores_previous_keep_supersedes_and_rejects_non_revocable(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "HYBRID_ENABLED", True)
    world.add("k1", "保留的新决定", user_id=USER, supersedes="older")
    world.add("k2", "失效的旧决定", user_id=USER)
    suggestion = _suggestion(
        _pair("k1", "k2"),
        "supersede",
        keep_id="k1",
        drop_id="k2",
        reason="新决定",
        suggested="保留新决定",
    )
    _write_latest([suggestion])
    sid = str(suggestion["suggestion_id"])
    conflict_review.decide(sid, "accepted")
    assert world.points["k1"]["supersedes"] == "older"
    revoked = conflict_review.decide(sid, "revoked")
    assert revoked["ok"] is True
    assert world.points["k1"]["supersedes"] == "older"
    assert "superseded_by" not in world.points["k2"]
    assert conflict_review.decide(sid, "revoked") == {
        "ok": False,
        "error": "没有可撤回的确认",
    }

    # Unconfirmed, dismissed, and accepted-but-not-applied decisions cannot be revoked.
    fresh = _make_super(world, "u1", "u2")
    assert conflict_review.decide(fresh, "revoked") == {
        "ok": False,
        "error": "没有可撤回的确认",
    }
    assert conflict_review.decide(fresh, "dismissed")["ok"] is True
    assert conflict_review.decide(fresh, "revoked") == {
        "ok": False,
        "error": "没有可撤回的确认",
    }
    plain = _make_super(world, "c1", "c2", action="conflict")
    assert conflict_review.decide(plain, "accepted")["applied"] is False
    assert conflict_review.decide(plain, "revoked") == {
        "ok": False,
        "error": "没有可撤回的确认",
    }

    lock_sid = _make_super(world, "l1", "l2")
    assert conflict_review.decide(lock_sid, "accepted")["applied"] is True
    before_points = {key: dict(value) for key, value in world.points.items()}
    before_decisions = json.loads(conflict_review._decisions_path().read_text(encoding="utf-8"))
    monkeypatch.setattr(rt, "_acquire_write_lock", lambda scope: False)
    busy = conflict_review.decide(lock_sid, "revoked")
    assert busy == {"ok": False, "error": "写入繁忙，请稍后重试"}
    assert world.points == before_points
    assert (
        json.loads(conflict_review._decisions_path().read_text(encoding="utf-8"))
        == before_decisions
    )
    rt.WRITE_LOCK.release() if rt.WRITE_LOCK.locked() else None


def test_diagnostics_page_history_and_revoke_contract_keeps_existing_actions() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")
    assert "item.decision ? (" in page
    assert "item.decision ? null : (" not in page
    for text in (
        "历史报告",
        "reports.map",
        "selected_report",
        "report_error",
        "撤回失效",
        "撤回已确认的失效",
        "item.decision?.decision === 'accepted' && item.decision.applied",
        "item.decision.decision === 'revoked'",
        "decision: 'revoked'",
        "setPending({ suggestion: item, decision: 'accepted' })",
        "setPending({ suggestion: item, decision: 'dismissed' })",
    ):
        assert text in page


def test_auto_apply_conflict_invalidates_high_confidence_supersede(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT_CONFIDENCE", 0.8)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: [_pair("a1", "a2", score=0.9)])
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {
                "action": "supersede",
                "keep": "left",
                "drop": "right",
                "reason": "新决定取代旧决定",
                "suggested": "保留新决定",
            },
            ensure_ascii=False,
        )
    ]

    result = conflict_review.run(llm=llm)

    assert result["ok"] is True
    assert result["auto_apply"] == {"applied": 1, "failed": 0, "skipped": 0}
    item = result["suggestions"][0]
    assert item["suggestion_id"] == "conflict:a1:a2"
    assert item["score"] == 0.9
    assert item["action"] == "supersede"
    assert world.points["a2"]["superseded_by"] == "a1"
    assert world.points["a2"].get("invalid_at")
    decision = conflict_review._read_decisions()["conflict:a1:a2"]
    assert decision["decision"] == "accepted"
    assert decision["applied"] is True


def test_auto_apply_conflict_skips_low_score_other_actions_and_protected_drop(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT_CONFIDENCE", 0.8)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    world.add("b1", "左侧", user_id=USER)
    world.add("b2", "右侧", user_id=USER)
    world.add("c1", "左侧", user_id=USER)
    world.add("c2", "受保护旧记忆", user_id=USER, protected=True)
    pairs = [
        _pair("a1", "a2", score=0.7),
        _pair("b1", "b2", score=0.99),
        _pair("c1", "c2", score=0.99),
    ]
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: pairs)
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"action": "supersede", "keep": "left", "drop": "right", "reason": "旧"},
            ensure_ascii=False,
        ),
        json.dumps(
            {"action": "duplicate", "keep": "left", "reason": "重复"},
            ensure_ascii=False,
        ),
        json.dumps(
            {"action": "supersede", "keep": "left", "drop": "right", "reason": "旧"},
            ensure_ascii=False,
        ),
    ]

    result = conflict_review.run(llm=llm)

    assert result["auto_apply"] == {"applied": 0, "failed": 0, "skipped": 3}
    assert conflict_review._read_decisions() == {}
    for point_id in ("a2", "b2", "c2"):
        assert "invalid_at" not in world.points[point_id]
        assert "superseded_by" not in world.points[point_id]


def test_conflict_archive_low_disabled_leaves_low_suggestions_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", False)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    world.add("a3", "第三条", user_id=USER)
    world.add("a4", "第四条", user_id=USER)
    before = {key: dict(value) for key, value in world.points.items()}
    pairs = [
        _pair("a1", "a2", source="dedupe", score=0.79),
        _pair("a3", "a4", source="layer", score=0.4),
    ]
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: pairs)
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "ignore", "reason": "无关"}, ensure_ascii=False),
        json.dumps({"action": "conflict", "reason": "跨层"}, ensure_ascii=False),
    ]

    result = conflict_review.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["archived"] == 0
    assert conflict_review._read_decisions() == {}
    assert world.points == before
    by_id = {entry["suggestion_id"]: entry for entry in conflict_review.snapshot()["suggestions"]}
    assert "decision" not in by_id["conflict:a1:a2"]
    assert "decision" not in by_id["conflict:a3:a4"]


def test_archive_low_dismisses_below_threshold_and_audits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    before = {key: dict(value) for key, value in world.points.items()}
    monkeypatch.setattr(
        conflict_review, "_pairs", lambda limit: [_pair("a1", "a2", source="dedupe", score=0.79)]
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"action": "supersede", "keep": "left", "drop": "right", "reason": "旧"},
            ensure_ascii=False,
        )
    ]

    result = conflict_review.run(llm=llm)

    assert result["archive"] == {"archived": 1, "failed": 0, "skipped": 0}
    assert result["meta"]["archived"] == 1
    latest = json.loads(conflict_review.latest_path().read_text(encoding="utf-8"))
    assert latest["meta"]["archived"] == 1
    decisions = json.loads(conflict_review._decisions_path().read_text(encoding="utf-8"))
    assert decisions["conflict:a1:a2"]["decision"] == "dismissed"
    assert decisions["conflict:a1:a2"]["applied"] is False
    assert any(
        row["action"] == "conflict_dismissed" and row["tool"] == "conflict_review"
        for row in memory_audit.listing("a1")["records"]
    )
    assert world.points == before
    assert "invalid_at" not in world.points["a2"]
    assert "superseded_by" not in world.points["a2"]
    assert world.points["a2"]["data"] == "旧决定：用 Debian 12"


@pytest.mark.parametrize("source", ["dedupe", "layer"])
def test_archive_low_dismisses_high_score_suggestion_with_hidden_side(
    world: World, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.5)
    world.add("a1", "左", user_id=USER)
    world.add(
        "a2",
        "右",
        user_id=USER,
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    before = {key: dict(value) for key, value in world.points.items()}
    suggestion = _suggestion(
        _pair("a1", "a2", source=source, score=0.99),
        "supersede",
        keep_id="a1",
        drop_id="a2",
    )
    _write_latest([suggestion])

    counts = conflict_review.archive_low()

    assert counts == {"archived": 1, "failed": 0, "skipped": 0}
    assert conflict_review._read_decisions()["conflict:a1:a2"]["decision"] == "dismissed"
    assert world.points == before


@pytest.mark.parametrize("score", [0.8, 0.81])
def test_archive_low_keeps_at_or_above_threshold_pending(
    world: World, monkeypatch: pytest.MonkeyPatch, score: float
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    world.add("a1", "左", user_id=USER)
    world.add("a2", "右", user_id=USER)
    monkeypatch.setattr(
        conflict_review,
        "_pairs",
        lambda limit: [_pair("a1", "a2", source="dedupe", score=score)],
    )
    llm = FakeLLM()
    llm.responses = [json.dumps({"action": "conflict", "reason": "矛盾"}, ensure_ascii=False)]

    result = conflict_review.run(llm=llm)

    assert result["archive"]["archived"] == 0
    assert result["meta"]["archived"] == 0
    assert conflict_review._read_decisions() == {}


@pytest.mark.parametrize("action", ["supersede", "stale"])
def test_archive_low_does_not_auto_apply_supersede_or_stale(
    world: World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT", False)
    world.add("a1", "新决定：用 Debian 13", user_id=USER)
    world.add("a2", "旧决定：用 Debian 12", user_id=USER)
    before = {key: dict(value) for key, value in world.points.items()}
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: [_pair("a1", "a2", score=0.95)])
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"action": action, "keep": "left", "drop": "right", "reason": "旧"},
            ensure_ascii=False,
        )
    ]

    result = conflict_review.run(llm=llm)

    assert result["archive"]["archived"] == 0
    assert conflict_review._read_decisions() == {}
    assert world.points == before
    for key in ("invalid_at", "valid_to", "superseded_by"):
        assert key not in world.points["a2"]


def test_pairs_skip_decided_pairs_and_allow_revoked_again(world: World) -> None:
    text = "qdrant listens on port 6333 in production"
    world.add("core1", text, user_id=USER, core=True, core_slot="who")
    world.add("sum1", text, user_id=USER, source=policy.SUMMARY_LAYER_SOURCE)
    world.add(
        "fact1",
        text,
        user_id=USER,
        source=policy.FACT_LAYER_SOURCE,
        kind=policy.FACT_LAYER_KIND,
        category="fact",
    )
    world.add("d1", "近重左", user_id=USER)
    world.add("d2", "近重右", user_id=USER)
    assert (
        dedupe_candidates.upsert(
            rt.BACKUP_HISTORY_DB,
            [
                {
                    "left_id": "d1",
                    "right_id": "d2",
                    "suggested_keep": "d1",
                    "relation": "near",
                    "cosine": 0.95,
                    "user_id": USER,
                    "project": "",
                }
            ],
        )
        == 1
    )
    dismissed = {
        "decision": "dismissed",
        "decided_at": conflict_review._now(),
        "action": "ignore",
        "keep_id": None,
        "drop_id": None,
        "applied": False,
    }
    conflict_review._write_decisions(
        {
            "conflict:core1:sum1": dismissed,
            "conflict:sum1:fact1": {**dismissed, "decision": "accepted"},
            "conflict:d1:d2": dismissed,
        }
    )

    keys = {frozenset((pair["left_id"], pair["right_id"])) for pair in conflict_review._pairs(10)}
    assert frozenset(("core1", "sum1")) not in keys
    assert frozenset(("sum1", "fact1")) not in keys
    assert frozenset(("d1", "d2")) not in keys
    assert frozenset(("core1", "fact1")) in keys

    conflict_review._write_decisions(
        {
            "conflict:core1:sum1": {**dismissed, "decision": "revoked"},
            "conflict:sum1:fact1": {**dismissed, "decision": "accepted"},
            "conflict:d1:d2": {**dismissed, "decision": "revoked"},
        }
    )
    again = {frozenset((pair["left_id"], pair["right_id"])) for pair in conflict_review._pairs(10)}
    assert frozenset(("core1", "sum1")) in again
    assert frozenset(("d1", "d2")) in again
    assert frozenset(("sum1", "fact1")) not in again


def test_pairs_skip_pairs_with_a_hidden_side(world: World) -> None:
    text = "qdrant listens on port 6333 in production"
    world.add("core1", text, user_id=USER, core=True, core_slot="who")
    world.add("sum1", text, user_id=USER, source=policy.SUMMARY_LAYER_SOURCE)
    world.add(
        "sum_hidden",
        text,
        user_id=USER,
        source=policy.SUMMARY_LAYER_SOURCE,
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    world.add("d1", text, user_id=USER)
    world.add(
        "d2",
        text,
        user_id=USER,
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    assert (
        dedupe_candidates.upsert(
            rt.BACKUP_HISTORY_DB,
            [
                {
                    "left_id": "d1",
                    "right_id": "d2",
                    "suggested_keep": "d1",
                    "relation": "near",
                    "cosine": 0.95,
                    "user_id": USER,
                    "project": "",
                }
            ],
        )
        == 1
    )

    pairs = conflict_review._pairs(10)

    ids = {point_id for pair in pairs for point_id in (pair["left_id"], pair["right_id"])}
    assert frozenset(("core1", "sum1")) in {
        frozenset((pair["left_id"], pair["right_id"])) for pair in pairs
    }
    assert "sum_hidden" not in ids
    assert "d2" not in ids


def test_layer_pairs_cap_and_skipped_pairs_do_not_take_slots(world: World) -> None:
    text = "qdrant listens on port 6333 in production"
    world.add("core", text, user_id=USER, core=True, core_slot="who")
    for index in range(1, 5):
        world.add(
            f"fact{index}",
            text,
            user_id=USER,
            source=policy.FACT_LAYER_SOURCE,
            kind=policy.FACT_LAYER_KIND,
            category="fact",
        )
    world.add(
        "fact_hidden",
        text,
        user_id=USER,
        source=policy.FACT_LAYER_SOURCE,
        kind=policy.FACT_LAYER_KIND,
        category="fact",
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    dismissed = {
        "decision": "dismissed",
        "decided_at": conflict_review._now(),
        "action": "ignore",
        "keep_id": None,
        "drop_id": None,
        "applied": False,
    }
    conflict_review._write_decisions({"conflict:core:fact1": dismissed})

    pairs = conflict_review._pairs(20)

    core_pairs = [pair for pair in pairs if pair["left_id"] == "core"]
    assert len(core_pairs) == 2
    paired = {pair["right_id"] for pair in core_pairs}
    assert paired <= {"fact2", "fact3", "fact4"}
    assert "fact1" not in paired
    assert "fact_hidden" not in paired

    bob = marks.test_user("bob")
    world.add("sum", text, user_id=bob, source=policy.SUMMARY_LAYER_SOURCE)
    for index in (1, 2):
        world.add(
            f"bfact{index}",
            text,
            user_id=bob,
            source=policy.FACT_LAYER_SOURCE,
            kind=policy.FACT_LAYER_KIND,
            category="fact",
        )
    pairs = conflict_review._pairs(20)
    summary_pairs = [pair for pair in pairs if pair["left_id"] == "sum"]
    assert len(summary_pairs) == 1
    assert summary_pairs[0]["right_id"] in {"bfact1", "bfact2"}

    decided_right = summary_pairs[0]["right_id"]
    conflict_review._write_decisions(
        {
            "conflict:core:fact1": dismissed,
            f"conflict:sum:{decided_right}": dismissed,
        }
    )
    pairs = conflict_review._pairs(20)
    summary_pairs = [pair for pair in pairs if pair["left_id"] == "sum"]
    assert len(summary_pairs) == 1
    assert summary_pairs[0]["right_id"] != decided_right


def test_run_archives_previous_latest_before_selecting_new_pairs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    world.add("a1", "左", user_id=USER)
    world.add("a2", "右", user_id=USER)
    world.add("b1", "左", user_id=USER)
    world.add(
        "b2",
        "右",
        user_id=USER,
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    low = _suggestion(_pair("a1", "a2", score=0.4), "conflict", reason="低")
    hidden = _suggestion(
        _pair("b1", "b2", score=0.99),
        "supersede",
        keep_id="b1",
        drop_id="b2",
    )
    _write_latest([low, hidden])
    seen: dict[str, Any] = {}

    def fake_pairs(limit: int) -> list[dict[str, Any]]:
        seen["decisions"] = conflict_review._read_decisions()
        return []

    monkeypatch.setattr(conflict_review, "_pairs", fake_pairs)

    result = conflict_review.run(llm=FakeLLM())

    assert result["ok"] is True
    assert set(seen["decisions"]) == {"conflict:a1:a2", "conflict:b1:b2"}
    assert all(record["decision"] == "dismissed" for record in seen["decisions"].values())


def test_run_reports_archived_count_in_meta_and_schedule_log(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    world.add("a1", "左", user_id=USER)
    world.add("a2", "右", user_id=USER)
    world.add("b1", "甲", user_id=USER)
    world.add("b2", "乙", user_id=USER)
    pairs = [
        _pair("a1", "a2", source="dedupe", score=0.5),
        _pair("b1", "b2", score=0.9),
    ]
    monkeypatch.setattr(conflict_review, "_pairs", lambda limit: pairs)
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "ignore", "reason": "弱"}, ensure_ascii=False),
        json.dumps({"action": "conflict", "reason": "矛盾"}, ensure_ascii=False),
    ]

    result = conflict_review.run(llm=llm)

    assert result["meta"]["archived"] == 1
    latest = json.loads(conflict_review.latest_path().read_text(encoding="utf-8"))
    assert latest["meta"]["archived"] == 1
    conflict_review._record_result(result)
    log_path = rt.BACKUP_HISTORY_DB.parent / "conflict_review" / "1.json"
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert "归档 1" in record["text"]
    assert record["stats"]["archived"] == 1


def test_archive_low_applies_distinct_default_thresholds_for_dedupe_and_layer(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.8)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.5)
    suggestions = [
        _suggestion(_pair("d1", "d2", source="dedupe", score=0.79), "conflict"),
        _suggestion(_pair("d3", "d4", source="dedupe", score=0.8), "conflict"),
        _suggestion(_pair("l1", "l2", source="layer", score=0.4), "conflict"),
        _suggestion(_pair("l3", "l4", score=0.4), "conflict"),
        _suggestion(_pair("l5", "l6", source="layer", score=0.5), "conflict"),
        _suggestion(_pair("l7", "l8", source="layer", score=0.79), "conflict"),
        {
            **_suggestion(_pair("h1", "h2", source="dedupe", score=0.99), "conflict"),
            "error": "hidden",
        },
    ]
    _write_latest(suggestions, archived=4)

    counts = conflict_review.archive_low()
    assert counts == {"archived": 4, "failed": 0, "skipped": 3}
    decisions = conflict_review._read_decisions()
    assert set(decisions) == {
        "conflict:d1:d2",
        "conflict:l1:l2",
        "conflict:l3:l4",
        "conflict:h1:h2",
    }
    assert all(record["decision"] == "dismissed" for record in decisions.values())
    status, view = dashboard.handle(
        "GET", "/dashboard/conflict-review", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and view["meta"]["archived"] == 4


def test_snapshot_exposes_archive_low_settings(
    monkeypatch: pytest.MonkeyPatch, live_runtime: None
) -> None:
    for key in (
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW",
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE",
        "AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE",
    ):
        monkeypatch.delenv(key, raising=False)
    rt.reload_operator_switches()

    view = conflict_review.snapshot()
    assert view["archive_low"] is False
    assert view["archive_low_score"] == pytest.approx(0.8)
    assert view["archive_low_layer_score"] == pytest.approx(0.5)

    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW", True)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_SCORE", 0.75)
    monkeypatch.setattr(rt, "CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.45)
    view = conflict_review.snapshot()
    assert view["archive_low"] is True
    assert view["archive_low_score"] == pytest.approx(0.75)
    assert view["archive_low_layer_score"] == pytest.approx(0.45)


def test_diagnostics_page_conflict_panel_reports_archive_count_and_thresholds() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")
    api = (ROOT / "web" / "src" / "api.ts").read_text(encoding="utf-8")

    assert "{ label: '归档', value: countOf(meta.archived) }" in page
    assert "view.archive_low" in page
    assert "view.archive_low_score ?? 0.8" in page
    assert "view.archive_low_layer_score ?? 0.5" in page
    assert "近重低于" in page and "跨层低于" in page
    for line in (
        "archive_low?: boolean",
        "archive_low_score?: number",
        "archive_low_layer_score?: number",
    ):
        assert line in api


def _write_golds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: list[str]) -> Path:
    folder = tmp_path / "eval"
    folder.mkdir()
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(folder))
    path = folder / "eval-questions.json"
    path.write_text(
        json.dumps(
            {
                "items": [{"id": memory_id, "question": f"q-{memory_id}"} for memory_id in ids],
                "abstain": [],
            }
        ),
        encoding="utf-8",
    )
    return path


def test_decide_many_previews_without_confirm_and_can_dismiss(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_golds(tmp_path, monkeypatch, [])
    sid = _setup_supersede(world)
    before = json.dumps(world.points, sort_keys=True)

    preview = conflict_review.decide_many([sid], "accepted")
    dismissed = conflict_review.decide_many([sid], "dismissed", confirm=True)

    assert preview["ok"] is True
    assert preview["dry_run"] is True
    assert preview["items"][0]["suggestion_id"] == sid
    assert json.dumps(world.points, sort_keys=True) == before
    assert "superseded_by" not in world.points["a2"]
    assert dismissed["ok"] is True
    assert dismissed["dry_run"] is False
    assert world.points["a2"].get("superseded_by") is None


def test_gold_drop_side_refuses_supersede_and_stale(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_golds(tmp_path, monkeypatch, ["a2"])
    sid = _setup_supersede(world)

    refused = conflict_review.decide(sid, "accepted")
    preview = conflict_review.decide_many([sid], "accepted")

    assert refused["ok"] is False
    assert "评测 gold" in refused["error"]
    assert "superseded_by" not in world.points["a2"]
    assert preview["items"][0]["ok"] is False
    assert preview["items"][0]["eval_gold"] is True


def test_unreadable_gold_file_refuses_supersede(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_golds(tmp_path, monkeypatch, ["a2"])
    path.write_text("{not-json", encoding="utf-8")
    sid = _setup_supersede(world)

    refused = conflict_review.decide(sid, "accepted")

    assert refused["ok"] is False
    assert "无法核对评测 gold" in refused["error"]
    assert "superseded_by" not in world.points["a2"]
