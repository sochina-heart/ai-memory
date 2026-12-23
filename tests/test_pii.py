"""PII 脱敏与 private 建议：策略、模型标签、审核队列与后台扫描。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import (
    ai_memory_mcp,
    dashboard,
    memory_audit,
    pii_suggest,
    policy,
    review_api,
    review_queue,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests import marks
from tests.fakes import World

USER = marks.test_user("alice")
PROJECT = "github.com/org/repo"
PII_TEXT = "联系 alice@example.com 或 13800138000，证件 11010519491231002X"


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(pii_suggest, "_BUSY", False)
    monkeypatch.setattr(pii_suggest, "_THREAD", None)
    monkeypatch.setattr(
        pii_suggest,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    monkeypatch.setattr(rt, "PII_REDACT", False)
    monkeypatch.setattr(rt, "REVIEW_GATE", False)
    yield
    thread = pii_suggest._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


# --- PII 规则与脱敏 ----------------------------------------------------------


def test_pii_rules_are_off_by_default_and_redact_when_enabled() -> None:
    default = policy.screen(PII_TEXT, "regex")
    assert default.action == "store"
    assert default.redactions == ()
    assert default.text == PII_TEXT

    enabled = policy.screen(PII_TEXT, "regex", pii=True)
    assert enabled.action == "redact"
    assert set(enabled.redactions) == {"email", "phone", "id_card"}
    assert "[REDACTED:email]" in enabled.text
    assert "[REDACTED:phone]" in enabled.text
    assert "[REDACTED:id_card]" in enabled.text
    assert "alice@example.com" not in enabled.text
    assert "13800138000" not in enabled.text
    assert "11010519491231002X" not in enabled.text
    assert enabled.regex_kinds["email"] == 1
    assert enabled.redaction_counts == {"email": 1, "id_card": 1, "phone": 1}


def test_pii_helpers_and_non_pii_text() -> None:
    assert policy.contains_pii("alice@example.com") is True
    assert policy.contains_pii("普通文本 12345") is False
    assert [span.kind for span in policy.pii_spans("mail alice@example.com")] == ["email"]
    assert policy.screen("普通文本没有个人信息", "regex", pii=True).action == "store"


def test_rt_screen_secret_follows_pii_redact_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "SECRET_POLICY", "regex")
    monkeypatch.setattr(rt, "GUARD", None)
    monkeypatch.setattr(rt, "PII_REDACT", False)
    assert rt.screen_secret("联系 alice@example.com", "test").action == "store"

    monkeypatch.setattr(rt, "PII_REDACT", True)
    result = rt.screen_secret("联系 alice@example.com", "test")
    assert result.action == "redact"
    assert "[REDACTED:email]" in result.text


def test_memory_add_uses_existing_redaction_pointer_convention(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SECRET_POLICY", "regex")
    monkeypatch.setattr(rt, "GUARD", None)
    monkeypatch.setattr(rt, "PII_REDACT", True)

    missing = ai_memory_mcp.memory_add("联系 alice@example.com 了解上线时间")
    assert missing["ok"] is True
    assert missing["redacted"] is True
    assert "email" in missing["redactions"]
    assert missing["pointer_required"] is True
    stored_text = world.memory.add_calls[0]["text"]
    assert "[REDACTED:email]" in stored_text
    assert "alice@example.com" not in stored_text

    with_ref = ai_memory_mcp.memory_add(
        "联系 bob@example.com 了解回滚步骤", secret_ref="1Password: contacts"
    )
    assert with_ref["ok"] is True
    assert with_ref["redacted"] is True
    assert with_ref["pointer"] == "1Password: contacts"
    assert "pointer_required" not in with_ref
    second_text = world.memory.add_calls[1]["text"]
    assert "[REDACTED:email]" in second_text
    assert second_text.endswith("→ 真实值：1Password: contacts")


def test_optional_model_detector_accepts_pii_labels_only_when_enabled() -> None:
    class Detector:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def detect(self, text: str) -> list[policy.SecretSpan]:
            self.calls.append("detect")
            return []

        def detect_pii(self, text: str) -> list[policy.SecretSpan]:
            self.calls.append("detect_pii")
            return [policy.SecretSpan(0, len(text), "email", "model")]

    detector = Detector()
    default = policy.screen("alice@example.com", "model", detector, pii=False)
    assert default.action == "store"
    assert detector.calls == ["detect"]

    detector.calls.clear()
    enabled = policy.screen("alice@example.com", "model", detector, pii=True)
    assert enabled.action == "redact"
    assert enabled.model_kinds == {"email": 1}
    assert enabled.text == "[REDACTED:email]"
    assert detector.calls == ["detect_pii"]


# --- 隐私建议扫描 ------------------------------------------------------------


def _add_project_memory(world: World, point_id: str, text: str, **extra: Any) -> None:
    payload = {
        "user_id": USER,
        "scope": "project",
        "project": PROJECT,
        "category": "fact",
    }
    payload.update(extra)
    world.add(point_id, text, **payload)


def test_pii_suggest_scans_project_memories_and_queues_review_rows(world: World) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    _add_project_memory(world, "m2", "普通的技术记录，不含个人信息")
    _add_project_memory(
        world, "m3", "全局记录 alice@example.com", user_id="global", scope="global", project=None
    )
    _add_project_memory(world, "m4", "已私密 alice@example.com", sensitivity="private")
    _add_project_memory(
        world, "m5", "已失效 alice@example.com", invalid_at="2026-01-01T00:00:00+00:00"
    )
    _add_project_memory(world, "m6", "摘要 alice@example.com", source=policy.SUMMARY_LAYER_SOURCE)
    _add_project_memory(world, "m7", "文档 alice@example.com", source="document")
    _add_project_memory(world, "m8", "核心槽 alice@example.com", core=True)

    first = pii_suggest.run()

    assert first["ok"] is True
    assert first["meta"]["scanned"] == 2
    assert first["meta"]["hits"] == 1
    assert first["meta"]["queued"] == 1
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "m1")
    assert row is not None
    assert (row["tool"], row["status"]) == ("pii", "pending")
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "m2") is None
    report = Path(first["report"])
    assert report.is_file()
    assert report.parent == pii_suggest.directory()
    raw = report.read_text(encoding="utf-8")
    assert "alice@example.com" not in raw
    assert "13800138000" not in raw
    assert "11010519491231002X" not in raw
    body = json.loads(raw)
    suggestion = body["suggestions"][0]
    assert suggestion["memory_id"] == "m1"
    assert suggestion["kinds"] == {"email": 1, "id_card": 1, "phone": 1}
    assert suggestion["queued"] is True

    second = pii_suggest.run()
    assert second["meta"]["scanned"] == 0
    assert second["meta"]["hits"] == 0
    assert second["suggestions"] == []


def test_pii_suggest_keeps_existing_pending_row_and_ignores_decided_pii(
    world: World,
) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    assert review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="distill",
        memory_id="m1",
        user_id=USER,
        project=PROJECT,
    )

    first = pii_suggest.run()
    assert first["meta"]["hits"] == 1
    assert first["meta"]["queued"] == 0
    assert first["meta"]["existing"] == 1
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "m1")
    assert row is not None and row["tool"] == "distill"

    # Once the other row settles, the next run can queue the pii row.
    assert review_queue.set_status(rt.BACKUP_HISTORY_DB, "m1", "accepted") is True
    second = pii_suggest.run()
    assert second["meta"]["queued"] == 1
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "m1")
    assert row is not None and row["tool"] == "pii"

    # A decided pii row is not suggested again for the same text.
    assert review_api.decide({"memory_id": "m1", "decision": "reject"})[0] == 200
    third = pii_suggest.run()
    assert third["meta"]["scanned"] == 0


def test_pii_suggest_refuses_without_qdrant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    assert pii_suggest.run() == {"ok": False, "error": "pii suggest requires Qdrant"}
    assert pii_suggest.start() == {"ok": False, "error": "pii suggest requires Qdrant"}


# --- 审核决定 ----------------------------------------------------------------


def test_accept_pii_review_marks_memory_private_and_writes_audit(world: World) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    assert pii_suggest.run()["meta"]["queued"] == 1

    status, payload = review_api.decide({"memory_id": "m1", "decision": "accept"})

    assert status == 200
    assert payload["ok"] is True
    assert payload["sensitivity"] == "private"
    assert payload["applied"] is True
    assert world.points["m1"]["sensitivity"] == "private"
    assert world.points["m1"]["expiration_date"] == policy.private_expiration()
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "m1")["status"] == "accepted"
    rows = memory_audit.listing("m1")["records"]
    assert any(row["action"] == "pii_private_accepted" and row["tool"] == "pii" for row in rows)
    assert rt.WRITE_LOCK.acquire(blocking=False) is True
    rt.WRITE_LOCK.release()

    repeat_status, repeat = review_api.decide({"memory_id": "m1", "decision": "accept"})
    assert repeat_status == 200
    assert repeat.get("unchanged") is True


def test_reject_pii_review_keeps_memory_and_audits(world: World) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    assert pii_suggest.run()["meta"]["queued"] == 1
    before = dict(world.points["m1"])

    status, payload = review_api.decide({"memory_id": "m1", "decision": "reject"})

    assert status == 200
    assert payload["ok"] is True
    assert payload["applied"] is False
    assert world.points["m1"] == before
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "m1")["status"] == "rejected"
    rows = memory_audit.listing("m1")["records"]
    assert any(row["action"] == "pii_private_rejected" and row["tool"] == "pii" for row in rows)


def test_pii_accept_refuses_global_or_hidden_memory(world: World) -> None:
    world.add("g1", PII_TEXT, user_id="global", scope="global")
    assert review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="pii",
        memory_id="g1",
        user_id="global",
        project="",
    )
    status, payload = review_api.decide({"memory_id": "g1", "decision": "accept"})
    assert status == 400
    assert payload["ok"] is False
    assert "project" in payload["error"]
    assert "sensitivity" not in world.points["g1"]
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "g1")["status"] == "pending"

    _add_project_memory(world, "h1", PII_TEXT, invalid_at="2026-01-01T00:00:00+00:00")
    assert review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="pii",
        memory_id="h1",
        user_id=USER,
        project=PROJECT,
    )
    status, payload = review_api.decide({"memory_id": "h1", "decision": "accept"})
    assert status == 404
    assert payload["ok"] is False


def test_pii_review_rows_do_not_trigger_the_review_gate(world: World) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    world.add("m2", "普通事实", user_id=USER, scope="project", project=PROJECT)
    assert pii_suggest.run()["meta"]["queued"] == 1
    assert review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="distill",
        memory_id="m2",
        user_id=USER,
        project=PROJECT,
    )

    assert review_queue.held_ids(rt.BACKUP_HISTORY_DB) == frozenset({"m2"})
    assert "m1" not in review_queue.held_ids(rt.BACKUP_HISTORY_DB)


def test_review_queue_filter_accepts_pii(tmp_path: Path, world: World) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    assert pii_suggest.run()["meta"]["queued"] == 1

    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {"tool": "pii"}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert [row["memory_id"] for row in payload["records"]] == ["m1"]

    status, payload = dashboard.handle(
        "GET", "/dashboard/review-queue", {"tool": "bogus"}, None, journal=_journal(tmp_path)
    )
    assert status == 400


# --- 接口、调度与页面契约 ------------------------------------------------------


def test_pii_suggest_dashboard_routes_and_schedule_entry(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_project_memory(world, "m1", PII_TEXT)
    rt.PII_SUGGEST = True
    rt.PII_SUGGEST_INTERVAL = 43200
    rt.PII_SUGGEST_LIMIT = 10
    assert pii_suggest.run()["ok"] is True

    status, payload = dashboard.handle(
        "GET", "/dashboard/pii-suggest", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["enabled"] is True
    assert payload["interval"] == 43200
    assert payload["limit"] == 10
    assert payload["suggestions"][0]["memory_id"] == "m1"

    monkeypatch.setattr(pii_suggest, "start", lambda: {"ok": True, "text": "隐私扫描已开始"})
    status, started = dashboard.handle(
        "POST", "/dashboard/pii-suggest", {}, {"action": "run"}, journal=_journal(tmp_path)
    )
    assert status == 200
    assert started["text"] == "隐私扫描已开始"

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    job = next(item for item in schedules["jobs"] if item["key"] == "pii_suggest")
    assert job["label"] == "隐私建议"
    assert job["enabled"] is True
    assert job["values"]["pii_suggest_limit"] == 10
    assert "审核队列" in job["cadence"]


def test_maybe_due_respects_switch_and_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[bool] = []

    def fake_start() -> dict[str, Any]:
        started.append(True)
        return {"ok": True, "text": "隐私扫描已开始"}

    monkeypatch.setattr(pii_suggest, "start", fake_start)
    rt.PII_SUGGEST = False
    pii_suggest.maybe_due()
    assert started == []

    rt.PII_SUGGEST = True
    rt.PII_SUGGEST_INTERVAL = 3600
    pii_suggest.maybe_due()
    assert started == [True]
    pii_suggest._mark_finished()
    monkeypatch.setattr(pii_suggest, "_BUSY", False)
    monkeypatch.setattr(pii_suggest, "_THREAD", None)
    pii_suggest.maybe_due()
    assert started == [True]


def test_new_page_switches_are_hot_reloadable() -> None:
    from app import ai_memory_background as bg

    for key in (
        "AI_MEMORY_TAG_SUGGEST",
        "AI_MEMORY_TAG_SUGGEST_INTERVAL",
        "AI_MEMORY_TAG_SUGGEST_LIMIT",
        "AI_MEMORY_ENTITY_ALIGN",
        "AI_MEMORY_ENTITY_ALIGN_INTERVAL",
        "AI_MEMORY_ENTITY_ALIGN_LIMIT",
        "AI_MEMORY_PII_SUGGEST",
        "AI_MEMORY_PII_SUGGEST_INTERVAL",
        "AI_MEMORY_PII_SUGGEST_LIMIT",
        "AI_MEMORY_PII_REDACT",
    ):
        assert key in bg._RUNTIME_HOT


def test_review_page_contract_for_pii_tool() -> None:
    root = Path(__file__).resolve().parents[1]
    review_ts = (root / "web" / "src" / "review.ts").read_text(encoding="utf-8")
    types_ts = (root / "web" / "src" / "types.ts").read_text(encoding="utf-8")
    page = (root / "web" / "src" / "pages" / "ReviewQueuePage.tsx").read_text(encoding="utf-8")

    assert "{ value: 'pii', label: '隐私建议' }" in review_ts
    assert "'pii'" in types_ts
    assert "result.sensitivity === 'private'" in page
    assert "已标记为 private 隐私记忆" in page
