"""近重 AI 预审：模型建议、报告、后台任务、页面与定时开关契约。"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, dedupe_candidates, dedupe_review, secret_store
from app.activity import ActivityLog
from tests import marks
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")


def _pair(left: str, right: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "left_id": left,
        "right_id": right,
        "suggested_keep": left,
        "relation": "near",
        "cosine": 0.92,
        "user_id": USER,
        "project": "",
    }
    row.update(overrides)
    return row


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = dedupe_review._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(dedupe_review, "_BUSY", False)
    monkeypatch.setattr(dedupe_review, "_THREAD", None)
    monkeypatch.setattr(
        dedupe_review,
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


def test_run_writes_report_and_returns_merge_and_dismiss_counts(
    world: World, tmp_path: Path
) -> None:
    for point_id, text in (
        ("a1", "左侧记忆甲"),
        ("a2", "右侧记忆乙"),
        ("b1", "左侧记忆丙"),
        ("b2", "右侧记忆丁"),
    ):
        world.add(point_id, text, user_id=USER)
    assert (
        dedupe_candidates.upsert(
            rt.BACKUP_HISTORY_DB,
            [_pair("a1", "a2"), _pair("b1", "b2", suggested_keep="b1")],
        )
        == 2
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"action": "merge", "keep": "left", "reason": "保留左侧更完整"},
            ensure_ascii=False,
        ),
        json.dumps({"action": "dismiss", "reason": "两条互补"}, ensure_ascii=False),
    ]

    result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["pending"] == 2
    assert result["meta"]["reviewed"] == 2
    assert result["meta"]["merge"] == 1
    assert result["meta"]["dismiss"] == 1
    assert result["meta"]["review"] == 0
    report = Path(result["report"])
    assert report.is_file()
    assert report.parent == dedupe_review.directory()
    assert report.name.startswith("pre-review-")
    assert dedupe_review.latest_path().is_file()
    body = json.loads(dedupe_review.latest_path().read_text(encoding="utf-8"))
    assert body["suggestions"] == result["suggestions"]
    assert body["meta"]["pending"] == 2
    suggestions = {item["candidate_id"]: item for item in result["suggestions"]}
    assert suggestions[1]["action"] == "merge"
    assert suggestions[1]["keep_id"] == "a1"
    assert suggestions[2]["action"] == "dismiss"
    assert suggestions[2]["keep_id"] is None
    assert len(llm.calls) == 2
    assert dedupe_candidates.get(rt.BACKUP_HISTORY_DB, 1)["status"] == "pending"
    assert dedupe_candidates.get(rt.BACKUP_HISTORY_DB, 2)["status"] == "pending"


def test_run_parses_fenced_and_prose_json_answers(world: World) -> None:
    for point_id in ("a1", "a2", "b1", "b2"):
        world.add(point_id, f"记忆 {point_id}", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2"), _pair("b1", "b2")])
    llm = FakeLLM()
    llm.responses = [
        "```json\n"
        + json.dumps({"action": "merge", "keep": "left", "reason": "同一条"}, ensure_ascii=False)
        + "\n```",
        "判断结果如下："
        + json.dumps({"action": "dismiss", "reason": "不同事实"}, ensure_ascii=False)
        + " 以上。",
    ]

    result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    suggestions = {item["candidate_id"]: item for item in result["suggestions"]}
    assert suggestions[1]["action"] == "merge"
    assert suggestions[1]["keep_id"] == "a1"
    assert suggestions[1]["reason"] == "同一条"
    assert suggestions[2]["action"] == "dismiss"
    assert suggestions[2]["keep_id"] is None
    assert suggestions[2]["reason"] == "不同事实"


def test_run_maps_bad_json_missing_action_and_bad_keep_to_review(world: World) -> None:
    for point_id in ("a1", "a2", "b1", "b2", "c1", "c2"):
        world.add(point_id, f"记忆 {point_id}", user_id=USER)
    dedupe_candidates.upsert(
        rt.BACKUP_HISTORY_DB,
        [_pair("a1", "a2"), _pair("b1", "b2"), _pair("c1", "c2")],
    )
    llm = FakeLLM()
    llm.responses = [
        "不是 JSON",
        json.dumps({"reason": "没有动作"}, ensure_ascii=False),
        json.dumps({"action": "merge", "keep": "middle", "reason": "侧别无效"}, ensure_ascii=False),
    ]

    result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    suggestions = {item["candidate_id"]: item for item in result["suggestions"]}
    for candidate_id in (1, 2, 3):
        assert suggestions[candidate_id]["action"] == "review"
        assert suggestions[candidate_id]["keep_id"] is None
    assert suggestions[1]["error"] == "parse"
    assert suggestions[2]["error"] == "parse"
    assert "保留侧" in suggestions[3]["reason"]
    assert result["meta"]["review"] == 3
    assert result["meta"]["merge"] == 0


@pytest.mark.parametrize(
    ("extra", "needle"),
    [({"core": True}, "核心槽"), ({"protected": True}, "受保护记忆")],
)
def test_run_refuses_merge_that_drops_core_or_protected(
    world: World, extra: dict[str, Any], needle: str
) -> None:
    world.add("a1", "普通记忆", user_id=USER)
    world.add("a2", "受保护记忆", user_id=USER, **extra)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "保留左侧"}, ensure_ascii=False)
    ]

    result = dedupe_review.run(llm=llm)

    item = result["suggestions"][0]
    assert item["action"] == "review"
    assert item["keep_id"] is None
    assert needle in item["reason"]


def test_run_marks_missing_hidden_and_empty_sides_and_continues(world: World) -> None:
    world.add("a1", "左侧正常", user_id=USER)
    world.add("a2", "右侧正常", user_id=USER)
    # b1 缺失；c1 已失效；d1 没有正文。
    world.add("b2", "只有右侧", user_id=USER)
    world.add("c1", "已失效", user_id=USER, invalid_at="2020-01-01T00:00:00+00:00")
    world.add("c2", "右侧正常", user_id=USER)
    world.add("d1", "", user_id=USER)
    world.add("d2", "右侧正常", user_id=USER)
    dedupe_candidates.upsert(
        rt.BACKUP_HISTORY_DB,
        [_pair("a1", "a2"), _pair("b1", "b2"), _pair("c1", "c2"), _pair("d1", "d2")],
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "保留左侧"}, ensure_ascii=False)
    ]

    result = dedupe_review.run(llm=llm)

    suggestions = {item["candidate_id"]: item for item in result["suggestions"]}
    assert suggestions[1]["action"] == "merge"
    assert suggestions[1]["keep_id"] == "a1"
    assert suggestions[2]["action"] == "review"
    assert suggestions[2]["error"] == "missing"
    assert suggestions[3]["action"] == "review"
    assert suggestions[3]["error"] == "hidden"
    assert suggestions[4]["action"] == "review"
    assert suggestions[4]["error"] == "empty"
    assert len(llm.calls) == 1
    assert result["meta"]["failed"] == 3


def test_run_keeps_going_when_model_raises_and_logs_warning(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    for point_id in ("a1", "a2", "b1", "b2"):
        world.add(point_id, f"记忆 {point_id}", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2"), _pair("b1", "b2")])

    class FlakyLLM:
        def __init__(self) -> None:
            self.calls = 0

        def generate_response(self, messages: list[dict[str, str]]) -> str:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("模型挂了")
            return json.dumps({"action": "dismiss", "reason": "两条不同"}, ensure_ascii=False)

    llm = FlakyLLM()
    with caplog.at_level(logging.WARNING, logger="ai-memory-mcp"):
        result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    suggestions = {item["candidate_id"]: item for item in result["suggestions"]}
    assert suggestions[1]["action"] == "review"
    assert suggestions[1]["error"] == "RuntimeError"
    assert suggestions[1]["keep_id"] is None
    assert suggestions[2]["action"] == "dismiss"
    assert llm.calls == 2
    assert any(
        "dedupe pre-review candidate=1 model failed: RuntimeError" in record.getMessage()
        for record in caplog.records
    )


def test_run_without_pending_does_not_call_model(world: World) -> None:
    llm = FakeLLM()

    result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["pending"] == 0
    assert result["suggestions"] == []
    assert llm.calls == []
    assert Path(result["report"]).is_file()
    assert dedupe_review.latest_path().is_file()


def test_run_and_start_without_qdrant_return_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    assert dedupe_review.run() == {
        "ok": False,
        "error": "dedupe pre-review requires Qdrant",
    }
    assert dedupe_review.start() == {
        "ok": False,
        "error": "dedupe pre-review requires Qdrant",
    }


def test_start_runs_in_background_refuses_duplicate_and_snapshot_merges_report(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a1", "左侧记忆", user_id=USER)
    world.add("a2", "右侧记忆", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]
    assert dedupe_review.run(llm=llm)["ok"] is True

    entered, release = threading.Event(), threading.Event()

    def slow_run() -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台预审"
        return {
            "ok": True,
            "meta": {"pending": 1, "merge": 1, "model": "m"},
            "report": str(dedupe_review.latest_path()),
        }

    monkeypatch.setattr(dedupe_review, "run", slow_run)
    try:
        started = dedupe_review.start()
        assert started["ok"] is True
        assert started["text"] == "预审已开始"
        assert entered.wait(5.0)
        assert dedupe_review._LAST["running"] is True
        assert dedupe_review.running() is True
        view = dedupe_review.snapshot()
        assert view["running"] is True
        assert view["suggestions"]["1"]["action"] == "merge"
        assert view["meta"]["pending"] == 1
        assert dedupe_review.start() == {"ok": False, "error": "预审进行中"}
    finally:
        release.set()
        _join()
    after = dedupe_review.snapshot()
    assert after["running"] is False


def test_candidates_route_exposes_pre_review_and_maps_start_result(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a1", "左侧记忆", user_id=USER)
    world.add("a2", "右侧记忆", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]
    assert dedupe_review.run(llm=llm)["ok"] is True

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/dedupe-candidates",
        {},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert payload["pre_review"]["suggestions"]["1"]["action"] == "merge"
    assert payload["pre_review"]["enabled"] is bool(rt.DEDUPE_REVIEW)
    assert payload["pre_review"]["interval"] == int(rt.DEDUPE_REVIEW_INTERVAL)

    monkeypatch.setattr(
        dedupe_review,
        "start",
        lambda: {"ok": True, "text": "预审已开始", "pre_review": {"running": True}},
    )
    status, started = dashboard.handle(
        "POST",
        "/dashboard/dedupe-candidates",
        {},
        {"action": "pre_review"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert started["ok"] is True
    assert started["text"] == "预审已开始"

    monkeypatch.setattr(
        dedupe_review,
        "start",
        lambda: {"ok": False, "error": "预审进行中"},
    )
    status, refused = dashboard.handle(
        "POST",
        "/dashboard/dedupe-candidates",
        {},
        {"action": "pre_review"},
        journal=_journal(tmp_path),
    )
    assert status == 400
    assert refused["ok"] is False
    assert refused["error"] == "预审进行中"


def test_report_write_failure_still_returns_suggestions_and_worker_finishes(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a1", "左侧记忆", user_id=USER)
    world.add("a2", "右侧记忆", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    blocked_dir = blocker / "dedupe"
    monkeypatch.setattr(dedupe_review, "directory", lambda: blocked_dir)
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]

    result = dedupe_review.run(llm=llm)

    assert result["ok"] is True
    assert result["report"] == ""
    assert result["suggestions"][0]["action"] == "merge"
    assert dedupe_review.snapshot()["suggestions"] == {}

    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]
    started = dedupe_review.start()
    assert started["ok"] is True
    _join()
    assert dedupe_review.running() is False
    view = dedupe_review.snapshot()
    assert view["running"] is False
    assert view["error"] == ""


def test_dedupe_panel_contract_for_ai_pre_review() -> None:
    panel = (ROOT / "web" / "src" / "components" / "DedupePanel.tsx").read_text(encoding="utf-8")

    assert "AI 预审" in panel
    assert "disabled={preReview.running || preReviewBusy}" in panel
    assert "const POLL_MS = 2_000" in panel
    assert "window.setInterval" in panel
    assert "preReview.running" in panel
    assert "AI 建议合并：${side}" in panel
    assert "保留左侧" in panel and "保留右侧" in panel
    assert "AI 建议忽略${reason}" in panel
    assert "AI 需人工确认${reason}" in panel
    assert "建议合并 " in panel and "建议忽略 " in panel and "需人工 " in panel
    assert "模型 ${meta.model}" in panel
    assert 'title="预审记录"' in panel
    assert "stats.model" in panel and "stats.report" in panel
    assert "schedule-failed" in panel
    assert "不会自动合并" in panel
    assert "decideDedupe({ action: 'pre_review' }, token)" in panel
    assert "decideDedupe({ id: row.id, action: 'merge', keep_id: keepId }, token)" in panel
    assert "{suggestionText(row, suggestion)}" in panel


def test_dedupe_review_switch_defaults_off_and_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live_runtime: None
) -> None:
    monkeypatch.delenv("AI_MEMORY_DEDUPE_REVIEW", raising=False)
    monkeypatch.delenv("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", raising=False)
    rt.reload_operator_switches()
    assert rt.DEDUPE_REVIEW is False
    assert rt.DEDUPE_REVIEW_INTERVAL == 86400

    for raw, expected in (("10", 3600), ("999999999", 31622400), ("7200", 7200)):
        monkeypatch.setenv("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", raw)
        rt.reload_operator_switches()
        assert rt.DEDUPE_REVIEW_INTERVAL == expected


def test_schedule_page_saves_dedupe_review_and_interval_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, bad = dashboard._schedules_config(
        {"key": "dedupe_review", "values": {"dedupe_review": True, "dedupe_review_interval": 60}}
    )
    assert status == 400
    assert "3600" in bad["error"]
    assert rt.DEDUPE_REVIEW_INTERVAL != 60

    status, payload = dashboard._schedules_config(
        {
            "key": "dedupe_review",
            "values": {"dedupe_review": True, "dedupe_review_interval": 7200},
        }
    )
    assert status == 200
    assert payload["restart_required"] is False
    assert rt.DEDUPE_REVIEW is True
    assert rt.DEDUPE_REVIEW_INTERVAL == 7200
    assert os.environ["AI_MEMORY_DEDUPE_REVIEW"] == "true"
    assert os.environ["AI_MEMORY_DEDUPE_REVIEW_INTERVAL"] == "7200"
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_review")
    assert job["enabled"] is True
    assert job["values"] == {"dedupe_review_interval": 7200}


def test_maybe_due_skips_not_due_and_running_and_starts_when_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "DEDUPE_REVIEW", True)
    monkeypatch.setattr(rt, "DEDUPE_REVIEW_INTERVAL", 3600)
    started: list[bool] = []
    monkeypatch.setattr(dedupe_review, "start", lambda: started.append(True) or {"ok": True})
    monkeypatch.setattr(dedupe_candidates, "pending", lambda _path: [{"id": 1}])

    state_path = dedupe_review._state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_finished": dedupe_review._now()}) + "\n",
        encoding="utf-8",
    )
    dedupe_review.maybe_due()
    assert started == []

    state_path.write_text(
        json.dumps({"last_finished": "2020-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dedupe_review, "_BUSY", True)
    dedupe_review.maybe_due()
    assert started == []

    monkeypatch.setattr(dedupe_review, "_BUSY", False)
    dedupe_review.maybe_due()
    assert started == [True]


def test_worker_writes_dedupe_review_log_and_route_exposes_history(
    world: World, tmp_path: Path
) -> None:
    world.add("a1", "左侧记忆", user_id=USER)
    world.add("a2", "右侧记忆", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    world.memory.llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]
    assert dedupe_review.start()["ok"] is True
    _join()

    log_path = tmp_path / "dedupe_review" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["job"] == "dedupe_review"
    assert record["ok"] is True
    assert "待审 1 对" in record["text"] and "合并 1" in record["text"]
    assert record["stats"]["model"] == rt.LLM_MODEL
    assert "/dedupe/pre-review-" in record["stats"]["report"]
    assert record["stats"]["report"].endswith(".json")

    view = dedupe_review.snapshot()
    assert view["history"][0]["text"] == record["text"]
    assert view["history"][0]["stats"]["report"] == record["stats"]["report"]

    dedupe_review._record_result({"ok": False, "error": "llm unavailable"})
    assert (tmp_path / "dedupe_review" / "2.json").is_file()
    status, payload = dashboard.handle(
        "GET",
        "/dashboard/dedupe-candidates",
        {},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    history = payload["pre_review"]["history"]
    assert history[0]["ok"] is False
    assert history[0]["text"] == "预审失败，详见日志"
    assert history[0]["stats"]["error"] == "llm unavailable"
    assert history[1]["ok"] is True


def test_schedules_payload_marks_dedupe_review_running_during_pre_review(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("a1", "左侧记忆", user_id=USER)
    world.add("a2", "右侧记忆", user_id=USER)
    dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2")])
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台预审"
        return {
            "ok": True,
            "meta": {"pending": 1, "merge": 0, "dismiss": 0, "review": 0},
            "report": "",
        }

    monkeypatch.setattr(dedupe_review, "run", slow_run)
    try:
        assert dedupe_review.start()["ok"] is True
        assert entered.wait(5.0)
        status, payload = dashboard.handle(
            "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
        )
        assert status == 200
        job = next(item for item in payload["jobs"] if item["key"] == "dedupe_review")
        assert job["running"] is True
    finally:
        release.set()
        _join()
    _status, after = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    job = next(item for item in after["jobs"] if item["key"] == "dedupe_review")
    assert job["running"] is False


def test_auto_apply_dedupe_merges_only_high_cosine_merge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import dedupe_backfill, memory_audit

    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_DEDUPE", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_DEDUPE_COSINE", 0.92)
    world.add("a1", "左侧记忆甲", user_id=USER)
    world.add("a2", "右侧记忆乙", user_id=USER)
    assert dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, [_pair("a1", "a2", cosine=0.95)]) == 1
    merges: list[tuple[int, str]] = []

    def fake_merge(candidate_id: int, keep_id: str) -> dict[str, Any]:
        merges.append((candidate_id, keep_id))
        return {"ok": True}

    monkeypatch.setattr(dedupe_backfill, "merge", fake_merge)
    monkeypatch.setattr(memory_audit, "remember", lambda *args, **kwargs: None)
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False)
    ]

    result = dedupe_review.run(llm=llm)

    item = result["suggestions"][0]
    assert item["suggestion_id"] == "1"
    assert item["left_id"] == "a1" and item["right_id"] == "a2"
    assert item["cosine"] == 0.95
    assert result["auto_apply"] == {"applied": 1, "failed": 0, "skipped": 0}
    assert merges == [(1, "a1")]
    decisions_path = dedupe_review.directory() / "pre-review-decisions.json"
    assert decisions_path == dedupe_review._decisions_path()
    decisions = json.loads(decisions_path.read_text(encoding="utf-8"))
    assert decisions["1"]["decision"] == "accepted"
    assert decisions["1"]["applied"] is True
    snap = dedupe_review.snapshot()
    assert snap["suggestions"]["1"]["decision"]["decision"] == "accepted"
    refused = dedupe_review.decide("1", "revoked")
    assert refused["ok"] is False
    assert "合并页" in refused["error"]


def test_auto_apply_dedupe_rejects_low_cosine_dismiss_and_protected(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import dedupe_backfill, memory_audit

    monkeypatch.setattr(rt, "AUTO_APPLY_DEDUPE", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_DEDUPE_COSINE", 0.92)
    world.add("a1", "左侧记忆甲", user_id=USER, protected=True)
    world.add("a2", "右侧记忆乙", user_id=USER)
    world.add("b1", "左侧记忆丙", user_id=USER)
    world.add("b2", "右侧记忆丁", user_id=USER)
    assert (
        dedupe_candidates.upsert(
            rt.BACKUP_HISTORY_DB,
            [
                _pair("a1", "a2", cosine=0.95),
                _pair("b1", "b2", cosine=0.5),
            ],
        )
        == 2
    )
    merges: list[tuple[int, str]] = []
    monkeypatch.setattr(
        dedupe_backfill,
        "merge",
        lambda candidate_id, keep_id: merges.append((candidate_id, keep_id)) or {"ok": True},
    )
    monkeypatch.setattr(memory_audit, "remember", lambda *args, **kwargs: None)
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"action": "merge", "keep": "left", "reason": "重复"}, ensure_ascii=False),
        json.dumps({"action": "merge", "keep": "right", "reason": "重复"}, ensure_ascii=False),
    ]

    result = dedupe_review.run(llm=llm)

    assert result["auto_apply"] == {"applied": 0, "failed": 0, "skipped": 2}
    assert merges == []
    assert dedupe_review._read_decisions() == {}

    # A dismiss suggestion must never be auto-merged even at high cosine.
    monkeypatch.setattr(
        dedupe_candidates,
        "pending",
        lambda path: [
            {"id": 3, "left_id": "b1", "right_id": "b2", "suggested_keep": "b1", "cosine": 0.99}
        ],
    )
    monkeypatch.setattr(
        dedupe_review,
        "directory",
        lambda: rt.BACKUP_HISTORY_DB.parent / "dedupe2",
    )
    llm.responses = [
        json.dumps({"action": "dismiss", "reason": "互补"}, ensure_ascii=False),
    ]
    dismissed = dedupe_review.run(llm=llm)
    assert dismissed["auto_apply"]["applied"] == 0
    assert dismissed["auto_apply"]["skipped"] == 1
    assert merges == []
