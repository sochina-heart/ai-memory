"""标签与类别建议：模型建议、报告、采纳与撤回、后台任务与页面契约。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import dashboard, memory_audit, policy, tag_suggest
from app.activity import ActivityLog
from tests import marks
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = tag_suggest._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(tag_suggest, "_BUSY", False)
    monkeypatch.setattr(tag_suggest, "_THREAD", None)
    monkeypatch.setattr(
        tag_suggest,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _answer(
    tags: list[str] | None = None,
    category: str = "decision",
    reason: str = "正文明确写了分类",
) -> str:
    return json.dumps(
        {
            "tags": tags if tags is not None else ["qdrant", "向量库"],
            "category": category,
            "reason": reason,
        },
        ensure_ascii=False,
    )


def test_run_writes_report_and_only_scans_untagged_visible_memories(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")
    world.add("m2", "已打标签的记忆", user_id=USER, tags=["old"])
    world.add("m3", "私密记忆正文内容充足", user_id=USER, sensitivity="private")
    world.add("m4", "已失效的记忆正文", user_id=USER, invalid_at="2026-01-01T00:00:00+00:00")
    world.add("m5", "日终摘要正文内容", user_id=USER, source=policy.SUMMARY_LAYER_SOURCE)
    world.add("m6", "文档切块正文内容", user_id=USER, source="document")
    world.add("m7", "核心槽正文内容", user_id=USER, core=True)
    llm = FakeLLM()
    llm.responses = [_answer()]

    result = tag_suggest.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["scanned"] == 1
    assert result["meta"]["suggested"] == 1
    assert result["meta"]["failed"] == 0
    assert len(llm.calls) == 1
    report = Path(result["report"])
    assert report.is_file()
    assert report.parent == tag_suggest.directory()
    assert tag_suggest.latest_path().is_file()
    body = json.loads(tag_suggest.latest_path().read_text(encoding="utf-8"))
    assert body["suggestions"] == result["suggestions"]
    suggestion = result["suggestions"][0]
    assert suggestion["memory_id"] == "m1"
    assert suggestion["tags_suggested"] == ["qdrant", "向量库"]
    assert suggestion["category_before"] == "fact"
    assert suggestion["category_suggested"] == "decision"
    assert suggestion["reason"]
    assert suggestion["has_tags"] is False
    assert world.points["m1"].get("tags") is None
    assert world.points["m1"].get("category") == "fact"


def test_auto_apply_accepts_pending_suggestions_when_enabled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")
    llm = FakeLLM()
    llm.responses = [_answer()]

    result = tag_suggest.run(llm=llm)

    assert result["ok"] is True
    assert result["auto_apply"]["applied"] == 1
    assert world.points["m1"].get("tags") == ["qdrant", "向量库"]
    assert world.points["m1"].get("category") == "decision"
    # A second pass has nothing left to apply: the decision is already recorded.
    llm.responses = [_answer()]
    again = tag_suggest.run(llm=llm)
    assert again["auto_apply"]["applied"] == 0


def test_second_run_skips_seen_and_accept_then_revoke_restores_payload(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")
    llm = FakeLLM()
    llm.responses = [_answer(tags=["Qdrant", "向量库", "qdrant"])]
    result = tag_suggest.run(llm=llm)
    sid = result["suggestions"][0]["suggestion_id"]
    assert result["suggestions"][0]["tags_suggested"] == ["qdrant", "向量库"]

    second = tag_suggest.run(llm=llm)
    assert second["meta"]["scanned"] == 0
    assert len(llm.calls) == 1

    accepted = tag_suggest.decide(sid, "accepted")
    assert accepted["ok"] is True, accepted
    assert accepted["applied"] is True
    assert world.points["m1"]["tags"] == ["qdrant", "向量库"]
    assert world.points["m1"]["category"] == "decision"
    audit = memory_audit.listing("m1")["records"]
    assert any(
        row["action"] == "tag_suggest_accepted" and row["tool"] == "tag_suggest" for row in audit
    )
    assert rt.WRITE_LOCK.acquire(blocking=False) is True
    rt.WRITE_LOCK.release()

    revoked = tag_suggest.decide(sid, "revoked")
    assert revoked["ok"] is True
    assert revoked["revoked"] is True
    assert "tags" not in world.points["m1"]
    assert world.points["m1"]["category"] == "fact"
    audit = memory_audit.listing("m1")["records"]
    assert any(row["action"] == "tag_suggest_revoked" for row in audit)


def test_accept_leaves_category_alone_and_dismiss_does_not_touch_memory(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="decision")
    world.add("m2", "决定用 Redis 做缓存", user_id=USER, category="decision")
    llm = FakeLLM()
    llm.responses = [
        _answer(tags=["qdrant"], category="decision"),
        _answer(tags=["redis"], category="fact"),
    ]
    result = tag_suggest.run(llm=llm)
    by_id = {item["memory_id"]: item for item in result["suggestions"]}
    assert by_id["m1"]["category_suggested"] == ""
    before = {key: dict(value) for key, value in world.points.items()}

    dismissed = tag_suggest.decide(by_id["m2"]["suggestion_id"], "dismissed")
    assert dismissed["ok"] is True
    assert dismissed["applied"] is False
    assert world.points == before
    audit = memory_audit.listing("m2")["records"]
    assert any(row["action"] == "tag_suggest_dismissed" for row in audit)

    accepted = tag_suggest.decide(by_id["m1"]["suggestion_id"], "accepted")
    assert accepted["ok"] is True
    assert world.points["m1"]["tags"] == ["qdrant"]
    assert world.points["m1"]["category"] == "decision"


def test_accept_refuses_when_memory_changed_hidden_or_missing(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")
    world.add("m2", "决定用 Redis 做缓存", user_id=USER, category="fact")
    llm = FakeLLM()
    llm.responses = [_answer(tags=["qdrant"]), _answer(tags=["redis"])]
    result = tag_suggest.run(llm=llm)
    by_id = {item["memory_id"]: item for item in result["suggestions"]}

    world.points["m1"]["data"] = "已经改写的正文"
    world.points["m1"]["norm_hash"] = policy.text_digest("已经改写的正文")
    changed = tag_suggest.decide(by_id["m1"]["suggestion_id"], "accepted")
    assert changed["ok"] is False
    assert "内容已变化" in changed["error"]

    world.points["m2"]["invalid_at"] = "2026-01-01T00:00:00+00:00"
    hidden = tag_suggest.decide(by_id["m2"]["suggestion_id"], "accepted")
    assert hidden["ok"] is False
    assert hidden["error"] == "记忆已失效"

    world.points["m2"]["tags"] = ["manual"]
    hidden_cleared = tag_suggest.decide(by_id["m2"]["suggestion_id"], "accepted")
    assert hidden_cleared["ok"] is False

    assert tag_suggest.decide("missing-id", "accepted")["ok"] is False
    assert tag_suggest.decide(by_id["m1"]["suggestion_id"], "maybe")["ok"] is False


def test_model_failure_records_failure_and_does_not_mark_seen(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")

    class BoomLLM:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            raise RuntimeError("boom")

    first = tag_suggest.run(llm=BoomLLM())
    assert first["ok"] is True
    assert first["meta"]["scanned"] == 1
    assert first["meta"]["failed"] == 1
    assert first["failures"][0]["memory_id"] == "m1"
    assert first["suggestions"] == []

    llm = FakeLLM()
    llm.responses = [_answer(tags=["qdrant"])]
    second = tag_suggest.run(llm=llm)
    assert second["meta"]["scanned"] == 1
    assert second["meta"]["suggested"] == 1


def test_no_change_answer_is_seen_and_not_listed(world: World) -> None:
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="decision")
    llm = FakeLLM()
    llm.responses = [json.dumps({"tags": [], "category": "decision", "reason": "无需改动"})]
    first = tag_suggest.run(llm=llm)
    assert first["meta"]["suggested"] == 0
    assert first["meta"]["no_change"] == 1
    assert first["suggestions"] == []
    second = tag_suggest.run(llm=llm)
    assert second["meta"]["scanned"] == 0


def test_run_and_start_require_qdrant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    assert tag_suggest.run() == {"ok": False, "error": "tag suggest requires Qdrant"}
    assert tag_suggest.start() == {"ok": False, "error": "tag suggest requires Qdrant"}


def test_dashboard_routes_and_schedule_entry(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt.TAG_SUGGEST = True
    rt.TAG_SUGGEST_INTERVAL = 43200
    rt.TAG_SUGGEST_LIMIT = 15
    world.add("m1", "决定用 Qdrant 做向量库", user_id=USER, category="fact")
    llm = FakeLLM()
    llm.responses = [_answer(tags=["qdrant"])]
    assert tag_suggest.run(llm=llm)["ok"] is True

    status, payload = dashboard.handle(
        "GET", "/dashboard/tag-suggest", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["ok"] is True
    sid = payload["suggestions"][0]["suggestion_id"]
    assert payload["enabled"] is True
    assert payload["interval"] == 43200
    assert payload["limit"] == 15
    assert payload["reports"]

    status, decided = dashboard.handle(
        "POST",
        "/dashboard/tag-suggest/decide",
        {},
        {"suggestion_id": sid, "decision": "dismissed"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert decided["decided"]["ok"] is True
    assert decided["suggestions"][0]["decision"]["decision"] == "dismissed"

    bad = dashboard.handle(
        "POST",
        "/dashboard/tag-suggest/decide",
        {},
        {"suggestion_id": sid},
        journal=_journal(tmp_path),
    )
    assert bad[0] == 400

    monkeypatch.setattr(tag_suggest, "start", lambda: {"ok": True, "text": "标签建议已开始"})
    status, started = dashboard.handle(
        "POST", "/dashboard/tag-suggest", {}, {"action": "run"}, journal=_journal(tmp_path)
    )
    assert status == 200
    assert started["text"] == "标签建议已开始"

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    job = next(item for item in schedules["jobs"] if item["key"] == "tag_suggest")
    assert job["label"] == "标签与类别建议"
    assert job["enabled"] is True
    assert job["values"]["tag_suggest_interval"] == 43200
    assert job["values"]["tag_suggest_limit"] == 15


def test_background_worker_records_schedule_log_and_refuses_duplicate(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台建议"
        return {
            "ok": True,
            "meta": {
                "scanned": 2,
                "suggested": 1,
                "no_change": 1,
                "failed": 0,
                "model": "m",
                "elapsed_ms": 1.0,
            },
            "suggestions": [],
            "failures": [],
            "report": "",
        }

    monkeypatch.setattr(tag_suggest, "run", slow_run)
    try:
        started = tag_suggest.start()
        assert started["ok"] is True
        assert started["text"] == "标签建议已开始"
        assert entered.wait(5.0)
        assert tag_suggest.running() is True
        assert tag_suggest.start() == {"ok": False, "error": "标签建议进行中"}
        view = tag_suggest.snapshot()
        assert view["running"] is True
    finally:
        release.set()
        _join()
    assert tag_suggest.running() is False
    log_path = rt.BACKUP_HISTORY_DB.parent / "tag_suggest" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["job"] == "tag_suggest"
    assert record["ok"] is True
    assert record["text"] == "扫描 2 条 · 建议 1 条"


def test_maybe_due_respects_switch_and_interval(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[bool] = []

    def fake_start() -> dict[str, Any]:
        started.append(True)
        return {"ok": True, "text": "标签建议已开始"}

    monkeypatch.setattr(tag_suggest, "start", fake_start)
    rt.TAG_SUGGEST = False
    tag_suggest.maybe_due()
    assert started == []

    rt.TAG_SUGGEST = True
    rt.TAG_SUGGEST_INTERVAL = 3600
    tag_suggest.maybe_due()
    assert started == [True]
    tag_suggest._mark_finished()
    monkeypatch.setattr(tag_suggest, "_BUSY", False)
    monkeypatch.setattr(tag_suggest, "_THREAD", None)
    tag_suggest.maybe_due()
    assert started == [True]


def test_diagnostics_page_contract_for_tag_panel() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")

    assert "{ value: 'tags', label: '标签建议' }" in page
    assert "TagSuggestPanel" in page
    assert "loadTagSuggest" in page and "startTagSuggest" in page and "decideTagSuggest" in page
    assert "生成标签建议" in page
    assert "建议标签" in page and "建议分类" in page
    assert "采纳" in page and "忽略" in page and "撤回" in page
    assert "setPending({ suggestion: item, decision: 'accepted' })" in page
    assert "setPending({ suggestion: item, decision: 'dismissed' })" in page
    assert "setPending({ suggestion: item, decision: 'revoked' })" in page
