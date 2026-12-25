"""跨项目经验迁移建议：扫描配对、模型判定、采纳撤回、报告与页面契约。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from app import (
    advisory_task,
    ai_memory_background,
    ai_memory_write,
    cross_scope,
    dashboard,
    llm_observe,
    memory_audit,
    policy,
    review_api,
    review_queue,
    schedule_plan,
    schedule_state,
    scheduler,
    secret_store,
)
from app import (
    ai_diagnostics as diag,
)
from app import (
    ai_memory_runtime as rt,
)
from app.activity import ActivityLog
from tests import marks
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = cross_scope._TASK._thread
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    monkeypatch.setattr(review_queue, "_held_cache", None)
    monkeypatch.setattr(cross_scope._TASK, "_busy", False)
    monkeypatch.setattr(cross_scope._TASK, "_thread", None)
    monkeypatch.setattr(
        cross_scope._TASK,
        "_last",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _mem(
    world: World,
    point_id: str,
    *,
    project: str = "p1",
    tags: list[str] | None = None,
    text: str = "决定把队列切到 Redis 并保留重试",
    category: str = "decision",
    **extra: Any,
) -> str:
    payload: dict[str, Any] = {
        "scope": "project",
        "project": project,
        "category": category,
        "tags": tags if tags is not None else ["redis", "queue"],
        "user_id": USER,
    }
    payload.update(extra)
    return world.add(point_id, text, **payload)


def _pair_world(world: World) -> tuple[dict[str, Any], dict[str, Any]]:
    _mem(world, "s1", project="p1", tags=["redis", "queue"], text="p1 决定用 Redis 做队列")
    _mem(world, "a1", project="p2", tags=["redis", "queue"], text="p2 也在评估队列方案")
    return (
        cross_scope._scan_memories(world.qdrant)[0][0],
        cross_scope._scan_memories(world.qdrant)[0][1],
    )


def _llm(*responses: str) -> FakeLLM:
    fake = FakeLLM()
    fake.responses = list(responses)
    return fake


class _AllLLM:
    """Answer every candidate with the same text so pair count never matters."""

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.calls: list[list[dict[str, str]]] = []

    def generate_response(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self.raw


def _suggest_llm(raw: str | None = None) -> _AllLLM:
    return _AllLLM(raw or _answer("suggest", "建议迁移"))


def _first_suggestion(result: dict[str, Any], source_id: str = "s1") -> str:
    match = next(
        item["suggestion_id"] for item in result["suggestions"] if item["source_id"] == source_id
    )
    return str(match)


def _answer(verdict: str, reason: str = "两项目有明确相同依据") -> str:
    return json.dumps({"verdict": verdict, "reason": reason}, ensure_ascii=False)


def test_skip_reason_covers_all_exclusions() -> None:
    base = {
        "scope": "project",
        "project": "p1",
        "category": "decision",
        "tags": ["redis"],
        "user_id": USER,
    }
    cases = (
        ({"invalid_at": "2020-01-01T00:00:00+00:00"}, "hidden"),
        ({"sensitivity": "private"}, "private"),
        ({"core": True}, "core"),
        ({"source": policy.SUMMARY_LAYER_SOURCE}, "summary"),
        ({"source": "document"}, "document"),
        ({"staging": True}, "staged"),
        ({"source": "cross_scope"}, "candidate"),
        ({"scope": "global"}, "scope"),
        ({"category": "other"}, "category"),
        ({"tags": []}, "untagged"),
    )
    for extra, expected in cases:
        assert cross_scope._skip_reason({**base, **extra}) == expected, expected
    assert cross_scope._skip_reason(base) == ""


def test_scan_memories_pages_and_handles_scroll_error(world: World) -> None:
    _mem(world, "s1", project="p1", tags=["Redis", "QUEUE", "redis"])
    _mem(world, "skip", project="", tags=["redis"])
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(cross_scope, "_SCAN_PAGE", 1)
        rows, inspected = cross_scope._scan_memories(world.qdrant)
        assert inspected == 2
        assert len(rows) == 1
        assert rows[0]["id"] == "s1"
        assert rows[0]["tags"] == ["redis", "queue"]
        assert rows[0]["hash"] == world.points["s1"]["norm_hash"]
        world.qdrant.fail_scroll = True
        assert cross_scope._scan_memories(world.qdrant) == ([], 0)
    finally:
        monkeypatch.undo()

    monkeypatch2 = pytest.MonkeyPatch()
    try:
        monkeypatch2.setattr(rt, "QDRANT_CLIENT", None)
        assert cross_scope.run() == {"ok": False, "error": "cross scope requires Qdrant"}
    finally:
        monkeypatch2.undo()


def test_candidate_pairs_jaccard_tiebreak_order_and_limit(world: World) -> None:
    _mem(world, "s1", project="p1", tags=["a", "b"], text="来源一")
    _mem(world, "s2", project="p1", tags=["a"], text="来源二")
    _mem(world, "a1", project="p2", tags=["a", "b"], text="锚点一")
    _mem(world, "a2", project="p2", tags=["a", "b", "c"], text="锚点二")
    _mem(world, "a3", project="p2", tags=["z", "y"], text="不相关")
    rows, _ = cross_scope._scan_memories(world.qdrant)
    pairs = cross_scope._candidate_pairs(rows, 10)
    assert pairs
    assert all(pair["source"]["project"] != pair["target_project"] for pair in pairs)
    assert all(pair["score"] >= 0.34 for pair in pairs)
    assert all(pair["shared_tags"] == sorted(pair["shared_tags"]) for pair in pairs)
    best = next(pair for pair in pairs if pair["source"]["id"] == "s1")
    assert best["anchor"]["id"] == "a1"
    assert best["score"] == 1.0
    assert best["shared_tags"] == ["a", "b"]
    assert pairs == sorted(
        pairs, key=lambda item: (-item["score"], item["source"]["id"], item["target_project"])
    )
    assert len(cross_scope._candidate_pairs(rows, 1)) == 1

    _mem(world, "low1", project="p3", tags=["a"], text="低分")
    low_rows, _ = cross_scope._scan_memories(world.qdrant)
    assert all(
        pair["score"] >= 0.34 for pair in cross_scope._candidate_pairs(low_rows, 100)
    )


def test_parse_answer_and_ask_one(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    assert cross_scope._parse_answer("```json\n" + _answer("suggest") + "\n```") == (
        "suggest",
        "两项目有明确相同依据",
    )
    assert cross_scope._parse_answer(_answer("ignore", "")) == ("ignore", "")
    assert cross_scope._parse_answer(_answer("suggest", "sk-abcdefghijklmnopqrstuvwxyz123456")) == (
        "suggest",
        "",
    )
    assert cross_scope._parse_answer('{"verdict": "maybe"}') is None
    assert cross_scope._parse_answer("[]") is None

    pair = {
        "source": {"id": "s1", "project": "p1", "category": "decision", "text": "来源"},
        "anchor": {"id": "a1", "project": "p2", "category": "fact", "text": "锚点"},
        "target_project": "p2",
        "score": 0.8,
        "shared_tags": ["redis"],
    }
    tasks: list[str] = []
    real_invoke = llm_observe.invoke

    def traced(llm: Any, messages: Any, *, task: str = "") -> str:
        tasks.append(task)
        return real_invoke(llm, messages, task=task)

    monkeypatch.setattr(llm_observe, "invoke", traced)
    assert cross_scope._ask_one(pair, _llm(_answer("suggest"))) == (
        "suggest",
        "两项目有明确相同依据",
        "",
    )
    assert tasks == ["cross_scope"]

    class _Broken:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            del messages
            raise RuntimeError("model down")

    assert cross_scope._ask_one(pair, _Broken()) == ("", "", "RuntimeError")
    assert cross_scope._ask_one(pair, _llm("not json")) == ("", "", "parse")


def test_run_seen_ignore_failures_limit_and_report(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 1)
    llm = _AllLLM(_answer("ignore"))
    first = cross_scope.run(llm=llm)
    assert first["ok"] is True
    assert first["meta"]["ignored"] == 2
    assert first["meta"]["suggested"] == 0
    assert first["suggestions"] == []
    assert len(llm.calls) == 2

    second = cross_scope.run(llm=_suggest_llm())
    assert second["meta"]["candidates"] == 0
    assert second["meta"]["suggested"] == 0

    sig = cross_scope._suggestion_id("s1", "p2")
    state = cross_scope._TASK.read_state()
    state["seen"].pop(sig, None)
    cross_scope._TASK.write_state(state)
    failed = cross_scope.run(llm=_AllLLM("not json"))
    assert failed["failures"] == [{"suggestion_id": sig, "error": "parse"}]
    assert sig not in cross_scope._TASK.read_state()["seen"]

    state = cross_scope._TASK.read_state()
    state["seen"].pop(sig, None)
    cross_scope._TASK.write_state(state)
    suggested = cross_scope.run(llm=_suggest_llm())
    assert suggested["meta"]["suggested"] == 1
    item = suggested["suggestions"][0]
    assert item["source_id"] == "s1"
    assert set(item) >= {
        "suggestion_id",
        "source_id",
        "source_project",
        "source_text",
        "source_hash",
        "target_project",
        "anchor_id",
        "shared_tags",
        "score",
        "reason",
        "signature",
    }
    stored = json.loads(cross_scope._suggestions_path().read_text(encoding="utf-8"))
    assert stored[item["suggestion_id"]] == item
    assert Path(suggested["report"]).parent == cross_scope.directory()
    assert cross_scope.latest_path().is_file()

    state = cross_scope._TASK.read_state()
    state["seen"].pop(sig, None)
    cross_scope._TASK.write_state(state)
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 1)
    _mem(world, "s2", project="p1", tags=["redis", "queue"], text="另一条来源")
    limited = cross_scope.run(llm=_suggest_llm())
    assert len(limited["suggestions"]) == 1


def test_snapshot_report_selection_and_meta(world: World) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    result = cross_scope.run(llm=_suggest_llm())
    snap = cross_scope.snapshot()
    for key in ("suggestions", "failures", "reports", "meta", "enabled", "interval", "limit"):
        assert key in snap
    assert snap["meta"]["suggested"] == 2
    assert {row["suggestion_id"] for row in snap["suggestions"]} == {
        row["suggestion_id"] for row in result["suggestions"]
    }
    archive = Path(result["report"])
    assert cross_scope.snapshot(archive.name)["suggestions"] == result["suggestions"]
    assert cross_scope.snapshot("../secrets.sqlite")["report_error"] == "没有这份报告"
    assert cross_scope.reports()[0]["suggestions"] == 2


def _install_decide_fakes(
    monkeypatch: pytest.MonkeyPatch, world: World, *, added: bool = True
) -> list[str]:
    calls: list[str] = []

    def fake_add(
        text: str, *, project: str | None, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append("add")
        assert kwargs["source"] == "cross_scope"
        assert kwargs["kind"] == "fact"
        assert kwargs["split"] is False and kwargs["dedupe"] is True
        assert kwargs["provenance_writer"] == "dashboard"
        assert kwargs["provenance_method"] == "cross_scope"
        assert kwargs["staged"] is True
        if not added:
            return {"ok": True, "added": []}
        world.add("cand1", text, user_id=USER, project=project or "", staging=True)
        return {"ok": True, "added": [{"id": "cand1"}], "project": project or ""}

    def fake_delete(memory_id: str) -> dict[str, Any]:
        calls.append("delete")
        world.points.pop(memory_id, None)
        return {"ok": True}

    monkeypatch.setattr(ai_memory_write, "memory_add", fake_add)
    monkeypatch.setattr(ai_memory_write, "memory_delete", fake_delete)
    return calls


def test_decide_accept_validation_and_success(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cross_scope.decide("x", "bad")["ok"] is False
    assert cross_scope.decide("", "accepted")["ok"] is False
    assert cross_scope.decide("missing", "accepted")["ok"] is False

    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    calls = _install_decide_fakes(monkeypatch, world)
    accepted = cross_scope.decide(sid, "accepted")
    assert accepted["ok"] is True
    assert accepted["applied"] is True
    assert accepted["suggestion"]["decision"]["undo"]["candidate_id"] == "cand1"
    assert calls == ["add"]
    assert world.points["cand1"]["staging"] is True
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "cand1")
    assert row is not None and row["tool"] == "cross_scope"
    assert any(
        row["action"] == "cross_scope_accepted" and row["tool"] == "cross_scope"
        for row in memory_audit.listing("cand1")["records"]
    )
    rows = cross_scope.snapshot()["suggestions"]
    assert next(row for row in rows if row["suggestion_id"] == sid)["decision"]["applied"] is True


def test_decide_accept_rejects_stale_or_missing_source(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    _install_decide_fakes(monkeypatch, world)
    world.points.pop("s1")
    assert cross_scope.decide(sid, "accepted")["error"] == "来源记忆不在库中"

    _mem(world, "s1", project="p1", tags=["redis", "queue"], text="正文已变更")
    assert "来源记忆已变化" in cross_scope.decide(sid, "accepted")["error"]

    world.points["s1"]["sensitivity"] = "private"
    assert "私密" in cross_scope.decide(sid, "accepted")["error"] or "失效" in cross_scope.decide(
        sid, "accepted"
    )["error"]


def test_decide_accept_dedupe_hit_and_dismiss(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    _install_decide_fakes(monkeypatch, world, added=False)
    assert cross_scope.decide(sid, "accepted")["ok"] is False
    assert "去重" in cross_scope.decide(sid, "accepted")["error"]

    dismissed = cross_scope.decide(sid, "dismissed")
    assert dismissed["ok"] is True and dismissed["applied"] is False
    assert "cand1" not in world.points
    assert any(
        row["action"] == "cross_scope_dismissed" for row in memory_audit.listing("s1")["records"]
    )
    assert cross_scope.decide("unknown", "dismissed")["ok"] is False


def test_decide_revoke_refuses_when_none_or_review_accepted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    assert cross_scope.decide(sid, "revoked")["error"] == "没有可撤回的确认"
    _install_decide_fakes(monkeypatch, world)
    cross_scope.decide(sid, "accepted")
    assert cross_scope.decide(sid, "dismissed")["ok"] is True
    cross_scope.decide(sid, "accepted")
    assert review_queue.set_status(rt.BACKUP_HISTORY_DB, "cand1", "accepted") is True
    blocked = cross_scope.decide(sid, "revoked")
    assert blocked["ok"] is False
    assert "记忆管理中处理" in blocked["error"]


def test_decide_revoke_deletes_candidate_and_rejects_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    calls = _install_decide_fakes(monkeypatch, world)
    cross_scope.decide(sid, "accepted")
    revoked = cross_scope.decide(sid, "revoked")
    assert revoked["ok"] is True and revoked["revoked"] is True, revoked
    assert "cand1" not in world.points
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "cand1")["status"] == "rejected"
    assert any(
        row["action"] == "cross_scope_revoked" for row in memory_audit.listing("s1")["records"]
    )
    assert calls.count("delete") == 1


def test_runtime_switches_scheduler_policy_and_secret_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env in (
        "AI_MEMORY_CROSS_SCOPE",
        "AI_MEMORY_CROSS_SCOPE_INTERVAL",
        "AI_MEMORY_CROSS_SCOPE_LIMIT",
    ):
        monkeypatch.delenv(env, raising=False)
        assert env in ai_memory_background._RUNTIME_HOT
    assert rt.CROSS_SCOPE is False
    assert rt.CROSS_SCOPE_INTERVAL == 86400
    assert rt.CROSS_SCOPE_LIMIT == 20
    monkeypatch.setenv("AI_MEMORY_CROSS_SCOPE", "true")
    monkeypatch.setenv("AI_MEMORY_CROSS_SCOPE_INTERVAL", "10")
    monkeypatch.setenv("AI_MEMORY_CROSS_SCOPE_LIMIT", "999")
    rt.reload_operator_switches()
    assert rt.CROSS_SCOPE is True
    assert rt.CROSS_SCOPE_INTERVAL == 3600
    assert rt.CROSS_SCOPE_LIMIT == 100
    assert "cross_scope" in rt.SMALL_LLM_TASK_NAMES
    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert {"cross_scope", "cross_scope_interval", "cross_scope_limit"} <= set(fields)

    assert "cross_scope" in schedule_plan.PRIORITY
    assert schedule_plan.stagger_seconds("cross_scope") == 13800.0
    assert any(
        name == "跨项目迁移建议" and group == "审核" for _, name, group in schedule_state.JOBS
    )
    calls: list[str] = []
    monkeypatch.setattr(cross_scope, "start", lambda: calls.append("start") or {"ok": True})
    monkeypatch.setattr(cross_scope, "maybe_due", lambda: calls.append("due"))
    job = scheduler.JOBS["cross_scope"]
    assert job.enabled() is True
    job.run(True)
    job.run(False)
    assert calls == ["start", "due"]

    assert "cross_scope" in policy.REVIEW_TOOLS
    status, bad = review_api.queue_listing({"tool": "nope"})
    assert status == 400 and "cross_scope" in bad["error"]
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="cross_scope",
        memory_id="cand1",
        user_id=USER,
        project="p2",
        enters_search=True,
    )
    assert "cand1" in review_queue.held_ids(rt.BACKUP_HISTORY_DB)


def test_dashboard_cross_scope_and_schedules_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: World
) -> None:
    assert dashboard.methods_for("/dashboard/cross-scope") == "GET, POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/cross-scope/decide") == "POST, OPTIONS"
    monkeypatch.setattr(rt, "CROSS_SCOPE", True)
    monkeypatch.setattr(rt, "CROSS_SCOPE_INTERVAL", 7200)
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 5)
    status, payload = dashboard.handle(
        "GET", "/dashboard/cross-scope", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and payload["ok"] is True
    assert "last" in payload and "suggestions" in payload

    calls: list[str] = []
    monkeypatch.setattr(cross_scope, "start", lambda: calls.append("run") or {"ok": True})
    status, started = dashboard.handle(
        "POST", "/dashboard/cross-scope", {}, {"action": "run"}, journal=_journal(tmp_path)
    )
    assert status == 200 and calls == ["run"]

    key = "wrapping-key-for-tests"
    (tmp_path / "secrets.key").write_text(key + "\n", encoding="utf-8")
    store = secret_store.SecretStore.open(tmp_path / "secrets.sqlite", key)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()
    status, saved = dashboard.handle(
        "POST",
        "/dashboard/cross-scope",
        {},
        {"action": "save", "values": {"cross_scope_interval": 9000, "cross_scope_limit": 12}},
        journal=_journal(tmp_path),
    )
    assert status == 200
    status, bad = dashboard.handle(
        "POST", "/dashboard/cross-scope", {}, {"action": "delete"}, journal=_journal(tmp_path)
    )
    assert status == 400

    status, missing = dashboard.handle(
        "POST", "/dashboard/cross-scope/decide", {}, {}, journal=_journal(tmp_path)
    )
    assert status == 400
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    sid = _first_suggestion(cross_scope.run(llm=_suggest_llm()))
    _install_decide_fakes(monkeypatch, world)
    status, decided = dashboard.handle(
        "POST",
        "/dashboard/cross-scope/decide",
        {},
        {"suggestion_id": sid, "decision": "accepted"},
        journal=_journal(tmp_path),
    )
    assert status == 200 and decided["decided"]["applied"] is True

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    row = next(item for item in schedules["jobs"] if item["key"] == "cross_scope")
    assert {field["name"] for field in row["fields"]} == {
        "cross_scope_interval",
        "cross_scope_limit",
    }
    assert row["switch"] == "cross_scope"
    assert row["cadence"] and "running" in row and "next_at" in row


def test_start_and_maybe_due(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        del llm
        entered.set()
        assert release.wait(10.0)
        return {"ok": True, "meta": {"scanned": 2}, "report": "", "suggestions": []}

    monkeypatch.setattr(cross_scope._TASK, "run_fn", slow_run)
    monkeypatch.setattr(rt, "CROSS_SCOPE", True)
    try:
        started = cross_scope.start()
        assert started["ok"] is True and started["text"] == "跨项目迁移建议已开始"
        assert entered.wait(5.0)
        assert cross_scope.running() is True
        assert cross_scope.start() == {"ok": False, "error": "跨项目迁移建议进行中"}
    finally:
        release.set()
        _join()
    assert cross_scope.running() is False


def test_frontend_contract_for_cross_scope() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(
        encoding="utf-8"
    )
    assert "{ value: 'cross-scope', label: '跨项目迁移' }" in page
    for token in ("loadCrossScope", "startCrossScope", "decideCrossScope"):
        assert token in page
    assert "{ value: 'cross_scope', label: '跨项目迁移' }" in (
        ROOT / "web" / "src" / "review.ts"
    ).read_text(encoding="utf-8")
    source_component = (ROOT / "web" / "src" / "components" / "ReviewSource.tsx").read_text(
        encoding="utf-8"
    )
    assert "reviewToolLabel" in source_component
    assert "cross_scope" in (ROOT / "web" / "src" / "types.ts").read_text(encoding="utf-8")
    assert advisory_task.now_text()


def test_auto_apply_cross_scope_accepts_high_score_and_writes_staging(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 1)
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    calls = _install_decide_fakes(monkeypatch, world)

    result = cross_scope.run(llm=_suggest_llm())

    assert result["ok"] is True
    assert result["meta"]["suggested"] == 1
    assert result["auto_apply"] == {"applied": 1, "failed": 0, "skipped": 0}
    assert calls == ["add"]
    assert world.points["cand1"]["staging"] is True
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "cand1")
    assert row is not None and row["tool"] == "cross_scope"
    suggestion_id = result["suggestions"][0]["suggestion_id"]
    assert cross_scope._read_decisions()[suggestion_id]["decision"] == "accepted"


def test_cross_scope_ignores_master_switch_when_class_switch_is_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE", False)
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 1)
    _mem(world, "s1", project="p1", tags=["redis", "queue"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    calls = _install_decide_fakes(monkeypatch, world)

    result = cross_scope.run(llm=_suggest_llm())

    assert result["meta"]["suggested"] == 1
    assert "auto_apply" not in result
    assert calls == []
    assert "cand1" not in world.points


def test_auto_apply_cross_scope_leaves_low_score_and_failed_decision_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE", True)
    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", 0.8)
    monkeypatch.setattr(rt, "CROSS_SCOPE_LIMIT", 1)
    _mem(world, "s1", project="p1", tags=["redis"])
    _mem(world, "a1", project="p2", tags=["redis", "queue"])
    calls = _install_decide_fakes(monkeypatch, world)

    low = cross_scope.run(llm=_suggest_llm())

    assert low["suggestions"][0]["score"] == 0.5
    assert low["auto_apply"]["applied"] == 0
    assert low["auto_apply"]["skipped"] == 1
    assert calls == []
    assert "cand1" not in world.points
    sid = low["suggestions"][0]["suggestion_id"]
    assert sid not in cross_scope._read_decisions()

    monkeypatch.setattr(rt, "AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", 0.4)
    monkeypatch.setattr(
        cross_scope,
        "decide",
        lambda sid, verdict: {"ok": False, "error": "staging failed"},
    )
    state = cross_scope._TASK.read_state()
    state["seen"].pop(sid, None)
    cross_scope._TASK.write_state(state)
    failed = cross_scope.run(llm=_suggest_llm())

    assert failed["auto_apply"] == {"applied": 0, "failed": 1, "skipped": 0}
    assert failed["suggestions"][0]["suggestion_id"] == sid
    assert sid not in cross_scope._read_decisions()
    assert cross_scope.snapshot()["suggestions"][0].get("decision") is None
