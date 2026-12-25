"""实体对齐建议：模型建议、别名写入与撤回、审计、后台任务与页面契约。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import dashboard, entity_admin, entity_align
from app.activity import ActivityLog
from tests.fakes import FakeLLM

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = entity_align._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


class _Graph:
    def __init__(self, rows: list[list[Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[list[dict[str, Any]]] = []
        self.error: dict[str, Any] | None = None

    def run(self, statements: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(statements)
        if self.error is not None:
            return self.error
        return {"ok": True, "results": [{"data": [{"row": list(row)} for row in self.rows]}]}


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(entity_admin, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(entity_align, "_BUSY", False)
    monkeypatch.setattr(entity_align, "_THREAD", None)
    monkeypatch.setattr(
        entity_align,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _install(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> None:
    monkeypatch.setattr(entity_align.graph_view, "run_statements", graph.run)


def _answer(
    action: str,
    canonical: str = "left",
    reason: str = "全称与缩写指同一对象",
) -> str:
    return json.dumps(
        {"action": action, "canonical": canonical, "reason": reason},
        ensure_ascii=False,
    )


def test_run_writes_report_and_suggestions_and_skips_existing_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph(
        [
            ["u1", "Qdrant向量库", "向量数据库"],
            ["u2", "Qdrant", "搜索引擎"],
            ["u3", "Redis", "缓存"],
            ["u4", "PostgreSQL", "关系数据库"],
            ["u5", "向量数据库", "已有人工别名"],
        ]
    )
    _install(monkeypatch, graph)
    assert entity_admin.save_alias("向量数据库", "人工规范名")["ok"] is True
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left")]

    result = entity_align.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["entities"] == 5
    assert result["meta"]["alias"] == 1
    assert result["meta"]["failed"] == 0
    assert len(llm.calls) == 1
    assert "Qdrant向量库" in llm.calls[0][1]["content"]
    assert "Qdrant" in llm.calls[0][1]["content"]
    suggestion = result["suggestions"][0]
    assert suggestion["action"] == "alias"
    assert suggestion["left_name"] == "Qdrant"
    assert suggestion["right_name"] == "Qdrant向量库"
    assert suggestion["canonical_name"] == "Qdrant"
    assert suggestion["alias_name"] == "Qdrant向量库"
    assert suggestion["reason"]
    report = Path(result["report"])
    assert report.is_file()
    assert report.parent == entity_align.directory()
    assert entity_align.latest_path().is_file()
    body = json.loads((entity_align.directory() / "suggestions.json").read_text(encoding="utf-8"))
    assert list(body) == [suggestion["suggestion_id"]]
    assert entity_admin.aliases() == {"向量数据库": "人工规范名"}


def test_auto_apply_writes_alias_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    graph = _Graph([["u1", "Qdrant向量库", "向量数据库"], ["u2", "Qdrant", "搜索引擎"]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left")]

    result = entity_align.run(llm=llm)

    assert result["ok"] is True
    assert result["auto_apply"]["applied"] == 1
    suggestion = result["suggestions"][0]
    assert suggestion["action"] == "alias"
    assert entity_admin.aliases().get(suggestion["alias_name"]) == suggestion["canonical_name"]


def test_auto_apply_leaves_review_suggestions_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    graph = _Graph([["u1", "Qdrant向量库", "向量数据库"], ["u2", "Qdrant", "搜索引擎"]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("alias", "")]  # empty canonical forces a review suggestion

    result = entity_align.run(llm=llm)

    assert result["ok"] is True
    assert result["suggestions"][0]["action"] == "review"
    assert result["auto_apply"]["applied"] == 0
    assert result["auto_apply"]["skipped"] >= 1
    assert entity_admin.aliases() == {}


def test_run_parses_fenced_json_and_marks_ignored_and_review_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph(
        [
            ["u1", "PostgreSQL", "关系数据库"],
            ["u2", "Postgres", "关系数据库"],
            ["u3", "Redis", "缓存"],
            ["u4", "Redis Cluster", "集群"],
        ]
    )
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [
        "```json\n" + _answer("alias", "left") + "\n```",
        _answer("ignore"),
    ]

    result = entity_align.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["alias"] == 1
    assert result["meta"]["ignored"] == 1
    assert result["meta"]["review"] == 0
    second = entity_align.run(llm=llm)
    assert second["meta"]["candidates"] == 0
    assert len(llm.calls) == 2

    alias_side_missing = FakeLLM()
    alias_side_missing.responses = [_answer("alias", "")]
    graph2 = _Graph([["u5", "Neo4j", ""], ["u6", "Neo4J 图库", ""]])
    _install(monkeypatch, graph2)
    forced = entity_align.run(llm=alias_side_missing)
    assert forced["meta"]["review"] == 1
    assert forced["meta"]["alias"] == 0
    assert forced["suggestions"][0]["action"] == "review"


def test_model_failure_records_failure_and_retries_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)

    class BoomLLM:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            raise RuntimeError("boom")

    first = entity_align.run(llm=BoomLLM())
    assert first["ok"] is True
    assert first["meta"]["failed"] == 1
    assert first["failures"][0]["error"] == "RuntimeError"
    assert first["suggestions"] == []

    llm = FakeLLM()
    llm.responses = [_answer("alias", "right")]
    second = entity_align.run(llm=llm)
    assert second["meta"]["candidates"] == 1
    assert second["meta"]["alias"] == 1
    assert second["suggestions"][0]["canonical_name"] == "Qdrant向量库"


def test_run_returns_graph_error(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    graph.error = {
        "ok": False,
        "error": "graph_not_configured",
        "note": "没有配置 Graphiti 图库连接",
    }
    _install(monkeypatch, graph)

    result = entity_align.run(llm=FakeLLM())

    assert result == {"ok": False, "error": "没有配置 Graphiti 图库连接"}


def test_accept_writes_alias_and_audit_then_revoke_deletes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left")]
    result = entity_align.run(llm=llm)
    sid = result["suggestions"][0]["suggestion_id"]
    canonical = result["suggestions"][0]["canonical_name"]
    alias = result["suggestions"][0]["alias_name"]
    assert entity_admin.aliases() == {}

    accepted = entity_align.decide(sid, "accepted")

    assert accepted["ok"] is True
    assert accepted["applied"] is True
    assert entity_admin.aliases() == {alias: canonical}
    audits = entity_admin.list_audit()
    assert any(
        row["action"] == "entity_alias_accepted"
        and row["alias"] == alias
        and row["canonical"] == canonical
        for row in audits
    )
    payload = entity_admin.list_admin()
    assert payload["audits"]

    revoked = entity_align.decide(sid, "revoked")

    assert revoked["ok"] is True
    assert revoked["revoked"] is True
    assert entity_admin.aliases() == {}
    assert any(row["action"] == "entity_alias_revoked" for row in entity_admin.list_audit())


def test_dismiss_and_guard_errors_do_not_write_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(
        [
            ["u1", "Qdrant", ""],
            ["u2", "Qdrant向量库", ""],
            ["u3", "Neo4j", ""],
            ["u4", "Neo4J 图库", ""],
        ]
    )
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left"), _answer("review")]
    result = entity_align.run(llm=llm)
    by_action: dict[str, dict[str, Any]] = {}
    for item in result["suggestions"]:
        by_action[item["action"]] = item
    assert set(by_action) == {"alias", "review"}
    alias_sid = by_action["alias"]["suggestion_id"]
    review_sid = by_action["review"]["suggestion_id"]

    review = by_action["review"]
    accepted_review = entity_align.decide(review_sid, "accepted")
    assert accepted_review["ok"] is True
    assert accepted_review["applied"] is True
    assert entity_admin.aliases().get(review["alias_name"]) == review["canonical_name"]
    assert entity_align.decide(review_sid, "revoked")["ok"] is True
    assert entity_admin.aliases() == {}
    assert entity_align.decide("missing-id", "accepted")["ok"] is False
    assert entity_align.decide(alias_sid, "maybe")["ok"] is False
    assert entity_align.decide(alias_sid, "revoked")["ok"] is False

    dismissed = entity_align.decide(alias_sid, "dismissed")
    assert dismissed["ok"] is True
    assert dismissed["applied"] is False
    assert entity_admin.aliases() == {}
    assert any(row["action"] == "entity_alias_dismissed" for row in entity_admin.list_audit())

    # Re-run does not re-suggest a pair that already has a decision.
    llm.responses = []
    again = entity_align.run(llm=llm)
    assert again["meta"]["candidates"] == 0


def test_accept_refuses_conflicting_alias_and_revoke_refuses_changed_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left")]
    result = entity_align.run(llm=llm)
    suggestion = result["suggestions"][0]
    sid = suggestion["suggestion_id"]
    alias = suggestion["alias_name"]
    canonical = suggestion["canonical_name"]

    # Never accepted yet: revoke must refuse.
    assert entity_align.decide(sid, "revoked")["ok"] is False

    assert entity_admin.save_alias(alias, "别的实体")["ok"] is True
    refused = entity_align.decide(sid, "accepted")
    assert refused["ok"] is False
    assert "其他实体" in refused["error"]

    assert entity_admin.save_alias(alias, canonical)["ok"] is True
    duplicate = entity_align.decide(sid, "accepted")
    assert duplicate["ok"] is False
    assert "已指向该规范名" in duplicate["error"]

    # Accept cleanly, then change the alias behind its back; revoke must refuse.
    assert entity_admin.delete_alias(alias)["ok"] is True
    accepted = entity_align.decide(sid, "accepted")
    assert accepted["ok"] is True
    assert entity_admin.save_alias(alias, "外部改成的值")["ok"] is True
    changed = entity_align.decide(sid, "revoked")
    assert changed["ok"] is False
    assert "无法撤回" in changed["error"]


def test_dashboard_routes_and_schedule_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)
    rt.ENTITY_ALIGN = True
    rt.ENTITY_ALIGN_INTERVAL = 43200
    rt.ENTITY_ALIGN_LIMIT = 10
    llm = FakeLLM()
    llm.responses = [_answer("alias", "left")]
    assert entity_align.run(llm=llm)["ok"] is True

    status, payload = dashboard.handle(
        "GET", "/dashboard/entity-align", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["enabled"] is True
    assert payload["interval"] == 43200
    assert payload["limit"] == 10
    assert len(payload["suggestions"]) == 1
    sid = payload["suggestions"][0]["suggestion_id"]

    status, decided = dashboard.handle(
        "POST",
        "/dashboard/entity-align/decide",
        {},
        {"suggestion_id": sid, "decision": "accepted"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert decided["decided"]["ok"] is True
    assert entity_admin.aliases()

    bad = dashboard.handle(
        "POST",
        "/dashboard/entity-align/decide",
        {},
        {"suggestion_id": sid},
        journal=_journal(tmp_path),
    )
    assert bad[0] == 400

    monkeypatch.setattr(entity_align, "start", lambda: {"ok": True, "text": "实体对齐建议已开始"})
    status, started = dashboard.handle(
        "POST", "/dashboard/entity-align", {}, {"action": "run"}, journal=_journal(tmp_path)
    )
    assert status == 200
    assert started["text"] == "实体对齐建议已开始"

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    job = next(item for item in schedules["jobs"] if item["key"] == "entity_align")
    assert job["label"] == "实体对齐建议"
    assert job["enabled"] is True
    assert job["values"]["entity_align_limit"] == 10


def test_background_worker_records_log_and_refuses_duplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台对齐"
        return {
            "ok": True,
            "meta": {
                "entities": 2,
                "candidates": 1,
                "alias": 1,
                "review": 0,
                "ignored": 0,
                "failed": 0,
                "model": "m",
                "elapsed_ms": 1.0,
            },
            "suggestions": [],
            "failures": [],
            "report": "",
        }

    monkeypatch.setattr(entity_align, "run", slow_run)
    try:
        started = entity_align.start()
        assert started["ok"] is True
        assert started["text"] == "实体对齐建议已开始"
        assert entered.wait(5.0)
        assert entity_align.running() is True
        assert entity_align.start() == {"ok": False, "error": "实体对齐建议进行中"}
    finally:
        release.set()
        _join()
    assert entity_align.running() is False
    log_path = rt.BACKUP_HISTORY_DB.parent / "entity_align" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["job"] == "entity_align"
    assert record["ok"] is True
    assert record["text"] == "实体 2 个 · 建议 1 对"


def test_maybe_due_respects_switch_and_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[bool] = []

    def fake_start() -> dict[str, Any]:
        started.append(True)
        return {"ok": True, "text": "实体对齐建议已开始"}

    monkeypatch.setattr(entity_align, "start", fake_start)
    rt.ENTITY_ALIGN = False
    entity_align.maybe_due()
    assert started == []

    rt.ENTITY_ALIGN = True
    rt.ENTITY_ALIGN_INTERVAL = 3600
    entity_align.maybe_due()
    assert started == [True]
    entity_align._mark_finished()
    monkeypatch.setattr(entity_align, "_BUSY", False)
    monkeypatch.setattr(entity_align, "_THREAD", None)
    entity_align.maybe_due()
    assert started == [True]


def test_entity_admin_panel_contract_for_alignment_suggestions() -> None:
    panel = (ROOT / "web" / "src" / "components" / "EntityAdminPanel.tsx").read_text(
        encoding="utf-8"
    )

    assert "AI 对齐建议" in panel
    assert "生成对齐建议" in panel
    assert (
        "loadEntityAlign" in panel and "startEntityAlign" in panel and "decideEntityAlign" in panel
    )
    assert "采纳" in panel and "忽略" in panel and "撤回" in panel and "需人工" in panel
    assert "不改图、不删实体" in panel
    assert "setPending({ suggestion: item, decision: 'accepted' })" in panel
    assert "setPending({ suggestion: item, decision: 'dismissed' })" in panel
    assert "setPending({ suggestion: item, decision: 'revoked' })" in panel
    assert "最近对齐操作" in panel and "entity_audit" not in panel


def test_review_suggestion_reports_names_and_similarity_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import difflib

    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("review")]

    result = entity_align.run(llm=llm)

    item = result["suggestions"][0]
    assert item["action"] == "review"
    assert item["canonical_name"] == "Qdrant向量库"
    assert item["alias_name"] == "Qdrant"
    expected = round(
        difflib.SequenceMatcher(None, "qdrant", "qdrant向量库").ratio(),
        4,
    )
    assert item["score"] == expected
    accepted = entity_align.decide(item["suggestion_id"], "accepted")
    assert accepted["ok"] is True and accepted["applied"] is True
    assert entity_admin.aliases()["Qdrant"] == "Qdrant向量库"


def test_auto_apply_entity_review_requires_enabled_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", 0.5)
    graph = _Graph([["u1", "Qdrant", ""], ["u2", "Qdrant向量库", ""]])
    _install(monkeypatch, graph)
    llm = FakeLLM()
    llm.responses = [_answer("review")]

    result = entity_align.run(llm=llm)

    assert result["auto_apply"] == {"applied": 1, "failed": 0, "skipped": 0}
    item = result["suggestions"][0]
    assert item["action"] == "review"
    assert entity_admin.aliases()["Qdrant"] == "Qdrant向量库"
    decision = entity_align._read_decisions()[item["suggestion_id"]]
    assert decision["decision"] == "accepted" and decision["applied"] is True

    # With the per-class threshold above the similarity score the pair stays pending.
    entity_align._write_decisions({})
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", 0.99)
    graph2 = _Graph([["u3", "Redis", ""], ["u4", "Redis Cluster", ""]])
    _install(monkeypatch, graph2)
    llm2 = FakeLLM()
    llm2.responses = [_answer("review")]

    low = entity_align.run(llm=llm2)

    assert low["auto_apply"]["applied"] == 0
    assert low["auto_apply"]["skipped"] >= 1
    assert low["suggestions"][0]["action"] == "review"
    assert entity_admin.aliases() == {"Qdrant": "Qdrant向量库"}


def test_auto_apply_entity_review_requires_alias_and_canonical_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", 0.5)
    _install(monkeypatch, _Graph([]))
    entity_align._write_suggestions(
        {
            "legacy": {
                "suggestion_id": "legacy",
                "action": "review",
                "alias_name": "",
                "canonical_name": "",
                "score": 0.99,
                "reason": "缺少名字",
            }
        }
    )

    result = entity_align.run(llm=FakeLLM())

    assert result["suggestions"] == []
    assert result["auto_apply"]["applied"] == 0
    assert result["auto_apply"]["skipped"] == 1
    assert entity_align._read_decisions() == {}
    assert entity_admin.aliases() == {}
