"""AI decision summary: collect, apply low-impact items, report and page contract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import ai_decision, cross_scope, dashboard, entity_align, review_api, tag_suggest
from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(ai_decision._TASK, "_busy", False)
    monkeypatch.setattr(ai_decision._TASK, "_thread", None)
    monkeypatch.setattr(
        ai_decision._TASK,
        "_last",
        {"running": False, "error": "", "report": "", "meta": {}},
    )


def _write_json(path: Path, body: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_latest(name: str, body: dict[str, Any]) -> None:
    _write_json(diag.directory(name) / "latest.json", body)


def _item(
    source: str,
    source_id: str,
    action: str,
    impact: str,
    confidence: float | None,
    memory_ids: list[str],
    *,
    reason: str = "理由",
) -> dict[str, Any]:
    return ai_decision._item(
        source=source,
        source_id=source_id,
        action=action,
        impact=impact,
        confidence=confidence,
        reason=reason,
        memory_ids=memory_ids,
        report=f"{source}.json",
    )


def test_ai_decision_default_off_maybe_due_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "AI_DECISION", False)
    called: list[str] = []
    monkeypatch.setattr(ai_decision._TASK, "start", lambda: called.append("start") or {"ok": True})

    ai_decision.maybe_due()

    assert called == []


def test_collect_reads_all_reports_and_marks_impact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tag_suggest, "_read_suggestions", lambda: {})
    monkeypatch.setattr(entity_align, "_read_suggestions", lambda: {})
    monkeypatch.setattr(cross_scope, "_read_suggestions", lambda: {})
    _write_json(
        rt.BACKUP_HISTORY_DB.parent / "triage" / "latest.json",
        {
            "records": [
                {"memory_id": "t_rej", "bucket": "reject", "confidence": 0.9, "reason": "r"},
                {"memory_id": "t_acc", "bucket": "accept", "confidence": 0.9, "reason": "r"},
                {"memory_id": "t_sug", "bucket": "suggest", "confidence": 0.9, "reason": "r"},
                {"memory_id": "t_hold", "bucket": "hold", "confidence": None, "reason": "r"},
            ]
        },
    )
    _write_latest(
        "tag-suggest",
        {
            "suggestions": [
                {
                    "suggestion_id": "tag1",
                    "action": "add",
                    "confidence": 0.9,
                    "memory_id": "m1",
                    "reason": "tag",
                }
            ]
        },
    )
    _write_latest(
        "entity-align",
        {
            "suggestions": [
                {
                    "suggestion_id": "ent1",
                    "action": "alias",
                    "score": 0.8,
                    "reason": "alias",
                }
            ]
        },
    )
    _write_latest(
        "cross-scope",
        {
            "suggestions": [
                {
                    "suggestion_id": "cross1",
                    "action": "suggest",
                    "score": 0.7,
                    "source_id": "s1",
                    "reason": "cross",
                }
            ]
        },
    )
    _write_json(
        rt.BACKUP_HISTORY_DB.parent / "dedupe" / "pre-review-latest.json",
        {
            "suggestions": [
                {
                    "candidate_id": 1,
                    "suggestion_id": "1",
                    "action": "merge",
                    "cosine": 0.95,
                    "left_id": "a1",
                    "right_id": "a2",
                    "reason": "dup",
                }
            ]
        },
    )
    _write_latest(
        "conflicts",
        {
            "suggestions": [
                {
                    "suggestion_id": "c1",
                    "action": "supersede",
                    "score": 0.9,
                    "left_id": "a1",
                    "right_id": "a2",
                    "drop_id": "a2",
                    "keep_id": "a1",
                    "reason": "conflict",
                }
            ]
        },
    )

    items = ai_decision.collect()
    by_id = {item["item_id"]: item for item in items}

    assert len(items) == 9
    required = {"item_id", "source", "source_id", "memory_ids", "report"}
    for item in items:
        assert required <= set(item)
        assert item["impact"] in {"low", "high"}
    assert by_id["triage:t_rej"]["impact"] == "low"
    assert by_id["triage:t_acc"]["impact"] == "high"
    assert by_id["triage:t_sug"]["impact"] == "high"
    assert by_id["triage:t_hold"]["impact"] == "high"
    assert by_id["tag_suggest:tag1"]["impact"] == "low"
    assert by_id["entity_align:ent1"]["impact"] == "low"
    assert by_id["cross_scope:cross1"]["impact"] == "low"
    assert by_id["dedupe_review:1"]["impact"] == "high"
    assert by_id["conflict_review:c1"]["impact"] == "high"
    assert by_id["tag_suggest:tag1"]["memory_ids"] == ["m1"]
    assert by_id["entity_align:ent1"]["memory_ids"] == []
    assert by_id["cross_scope:cross1"]["memory_ids"] == ["s1"]
    assert set(by_id["dedupe_review:1"]["memory_ids"]) == {"a1", "a2"}
    assert set(by_id["conflict_review:c1"]["memory_ids"]) == {"a1", "a2"}
    assert by_id["cross_scope:cross1"]["confidence"] == 0.7
    assert by_id["dedupe_review:1"]["confidence"] == 0.95
    assert "tag-suggest" in by_id["tag_suggest:tag1"]["report"]
    assert "conflicts" in by_id["conflict_review:c1"]["report"]


def test_collect_uses_stored_tag_entity_cross_suggestions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tag_suggest,
        "_read_suggestions",
        lambda: {
            "tag1": {
                "suggestion_id": "tag1",
                "action": "add",
                "confidence": 0.9,
                "memory_id": "m1",
                "reason": "stored",
            }
        },
    )
    monkeypatch.setattr(
        entity_align,
        "_read_suggestions",
        lambda: {
            "ent1": {
                "suggestion_id": "ent1",
                "action": "alias",
                "score": 0.8,
                "reason": "stored",
            }
        },
    )
    monkeypatch.setattr(
        cross_scope,
        "_read_suggestions",
        lambda: {
            "cross1": {
                "suggestion_id": "cross1",
                "action": "suggest",
                "score": 0.7,
                "source_id": "s1",
                "reason": "stored",
            }
        },
    )
    _write_json(
        rt.BACKUP_HISTORY_DB.parent / "triage" / "latest.json",
        {"records": []},
    )
    _write_json(
        rt.BACKUP_HISTORY_DB.parent / "dedupe" / "pre-review-latest.json",
        {"suggestions": []},
    )
    _write_latest("conflicts", {"suggestions": []})

    items = ai_decision.collect()

    ids = {item["item_id"] for item in items}
    assert ids == {"tag_suggest:tag1", "entity_align:ent1", "cross_scope:cross1"}


def test_run_applies_only_low_impact_confident_safe_items(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for memory_id, extra in (
        ("m1", {}),
        ("m2", {}),
        ("m3", {}),
        ("m4", {}),
        ("m5", {}),
        ("s1", {}),
        ("core1", {"core": True}),
    ):
        world.add(memory_id, f"记忆 {memory_id}", user_id="u", **extra)
    items = [
        _item("triage", "m1", "reject", "low", 0.9, ["m1"]),
        _item("tag_suggest", "tag1", "add", "low", 0.9, ["m2"]),
        _item("entity_align", "ent1", "review", "low", 0.9, []),
        _item("cross_scope", "c1", "suggest", "low", 0.9, ["s1"]),
        _item("triage", "m3", "accept", "high", 0.99, ["m3"]),
        _item("triage", "m4", "reject", "low", None, ["m4"]),
        _item("triage", "done", "reject", "low", 0.99, ["m5"]),
        _item("triage", "core1", "reject", "low", 0.99, ["core1"]),
    ]
    monkeypatch.setattr(ai_decision, "collect", lambda: [dict(item) for item in items])
    monkeypatch.setattr(ai_decision, "_already_decided", lambda item: item["source_id"] == "done")
    decisions: list[tuple[str, str, Any]] = []

    monkeypatch.setattr(
        review_api,
        "decide",
        lambda body: (
            decisions.append(("review_api", body["decision"], body["memory_id"]))
            or (200, {"ok": True})
        ),
    )
    monkeypatch.setattr(
        tag_suggest,
        "decide",
        lambda sid, verdict: (
            decisions.append(("tag_suggest", sid, verdict)) or {"ok": True, "applied": True}
        ),
    )
    monkeypatch.setattr(
        entity_align,
        "decide",
        lambda sid, verdict: (
            decisions.append(("entity_align", sid, verdict)) or {"ok": True, "applied": True}
        ),
    )
    monkeypatch.setattr(
        cross_scope,
        "decide",
        lambda sid, verdict: (
            decisions.append(("cross_scope", sid, verdict)) or {"ok": True, "applied": True}
        ),
    )
    monkeypatch.setattr(rt, "AI_DECISION_CONFIDENCE", 0.8)
    monkeypatch.setattr(rt, "AI_DECISION_LIMIT", 10)
    monkeypatch.setattr(rt, "LLM_MODEL", "test-model")
    switches = {
        name: getattr(rt, name)
        for name in (
            "ADVISORY_AUTO_APPLY",
            "AUTO_APPLY_CROSS_SCOPE",
            "AUTO_APPLY_DEDUPE",
            "AUTO_APPLY_CONFLICT",
            "AUTO_APPLY_ENTITY_REVIEW",
        )
    }
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_DEDUPE", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_CONFLICT", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_ENTITY_REVIEW", False)

    result = ai_decision.run()

    assert decisions == [
        ("review_api", "reject", "m1"),
        ("tag_suggest", "tag1", "accepted"),
        ("entity_align", "ent1", "accepted"),
        ("cross_scope", "c1", "accepted"),
    ]
    assert result["meta"]["items"] == 8
    assert result["meta"]["applied"] == 4
    assert result["meta"]["failed"] == 0
    assert result["meta"]["held"] == 3
    assert result["meta"]["threshold"] == 0.8
    assert result["meta"]["limit"] == 10
    assert result["meta"]["model"] == "test-model"
    assert result["meta"]["prompt_version"] == "ai-decision-v1"
    assert Path(result["report"]).is_file()
    by_id = {item["source"] + ":" + item["source_id"]: item for item in result["items"]}
    assert by_id["triage:m3"]["held"] is True and by_id["triage:m3"]["applied"] is False
    assert by_id["triage:m4"]["held"] is True
    assert by_id["triage:core1"]["held"] is True
    assert by_id["triage:done"]["applied"] is True and by_id["triage:done"]["held"] is False
    assert {name: getattr(rt, name) for name in switches} == switches


def test_failed_auto_apply_records_error_and_limit_caps_round(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for memory_id in ("m1", "m2", "m3"):
        world.add(memory_id, f"记忆 {memory_id}", user_id="u")
    items = [
        _item("triage", "m1", "reject", "low", 0.9, ["m1"]),
        _item("triage", "m2", "reject", "low", 0.9, ["m2"]),
        _item("triage", "m3", "reject", "low", 0.9, ["m3"]),
    ]
    monkeypatch.setattr(ai_decision, "collect", lambda: [dict(item) for item in items])
    monkeypatch.setattr(ai_decision, "_already_decided", lambda item: False)
    calls: list[str] = []

    def decide(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        calls.append(body["memory_id"])
        if body["memory_id"] == "m1":
            return 400, {"ok": False, "error": "nope"}
        return 200, {"ok": True}

    monkeypatch.setattr(review_api, "decide", decide)
    monkeypatch.setattr(rt, "AI_DECISION_CONFIDENCE", 0.8)
    monkeypatch.setattr(rt, "AI_DECISION_LIMIT", 2)

    result = ai_decision.run()

    assert calls == ["m1", "m2"]
    assert result["meta"]["items"] == 3
    assert result["meta"]["applied"] == 1
    assert result["meta"]["failed"] == 1
    assert result["meta"]["held"] == 2
    assert result["meta"]["limit"] == 2
    assert result["failures"] == [{"item_id": "triage:m1", "error": "nope"}]
    failed_item = next(item for item in result["items"] if item["source_id"] == "m1")
    assert failed_item["held"] is True and failed_item["error"] == "nope"


def test_repeat_run_does_not_reapply_already_decided_items(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "记忆 m1", user_id="u")
    _write_latest(
        "tag-suggest",
        {
            "suggestions": [
                {
                    "suggestion_id": "tag1",
                    "action": "add",
                    "confidence": 0.9,
                    "memory_id": "m1",
                    "reason": "tag",
                }
            ]
        },
    )
    decisions: dict[str, Any] = {}
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(tag_suggest, "_read_suggestions", lambda: {})
    monkeypatch.setattr(tag_suggest, "_read_decisions", lambda: decisions)

    def decide(sid: str, verdict: str) -> dict[str, Any]:
        calls.append((sid, verdict))
        decisions[sid] = {"decision": verdict, "applied": True}
        return {"ok": True, "applied": True}

    monkeypatch.setattr(tag_suggest, "decide", decide)
    monkeypatch.setattr(rt, "AI_DECISION_CONFIDENCE", 0.8)

    first = ai_decision.run()
    second = ai_decision.run()

    assert calls == [("tag1", "accepted")]
    assert first["meta"]["applied"] == 1
    assert second["meta"]["applied"] == 0
    assert first["items"][0]["item_id"] == second["items"][0]["item_id"] == "tag_suggest:tag1"
    assert second["items"][0]["applied"] is True
    assert second["items"][0]["held"] is False
    latest = json.loads(ai_decision.latest_path().read_text(encoding="utf-8"))
    assert latest["items"][0]["item_id"] == "tag_suggest:tag1"


def test_dashboard_routes_and_frontend_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    directory = ai_decision.directory()
    _write_json(
        directory / "latest.json",
        {
            "meta": {
                "ran_at": "2026-12-25T00:00:00+00:00",
                "items": 1,
                "applied": 1,
                "failed": 0,
                "held": 0,
                "threshold": 0.8,
                "limit": 30,
            },
            "items": [
                {
                    "item_id": "triage:m1",
                    "source": "triage",
                    "source_id": "m1",
                    "action": "reject",
                    "impact": "low",
                    "confidence": 0.9,
                    "reason": "r",
                    "memory_ids": ["m1"],
                    "report": "triage.json",
                    "applied": True,
                    "held": False,
                }
            ],
            "failures": [],
        },
    )
    status, view = dashboard.handle(
        "GET",
        "/dashboard/ai-decision",
        {},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert view["ok"] is True
    assert view["items"][0]["item_id"] == "triage:m1"
    assert view["items"][0]["source_id"] == "m1"
    assert view["items"][0]["report"] == "triage.json"

    monkeypatch.setattr(
        ai_decision,
        "start",
        lambda: {"ok": True, "text": "AI 决策汇总已开始"},
    )
    status, started = dashboard.handle(
        "POST",
        "/dashboard/ai-decision",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert started["ok"] is True
    assert started["text"] == "AI 决策汇总已开始"

    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")
    assert "{ value: 'ai-decision', label: 'AI 决策汇总' }" in page
    assert "loadAiDecision" in page and "startAiDecision" in page
    assert "decideAiDecision" not in page
    for header in ("来源", "动作", "影响", "置信度", "理由"):
        assert f"<th>{header}</th>" in page
    for label in ("源 id", "记忆 id", "源报告"):
        assert f"label: '{label}'" in page
    assert "立即汇总" in page
