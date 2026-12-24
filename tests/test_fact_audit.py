"""事实一致性校验：子串核对、模型判定、疑点标记、审核采纳、报告与后台任务。"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any

import pytest

from app import (
    advisory_task,
    ai_memory_background,
    dashboard,
    fact_audit,
    memory_audit,
    policy,
    review_api,
    review_queue,
    schedule_plan,
    schedule_state,
    scheduler,
    secret_store,
)
from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests import marks
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")
GLOBAL = "global"
SOURCE_TEXT = "部署使用 Qdrant 作为向量库，端口 6333。"
FACT_TEXT = "部署使用 Qdrant 作为向量库"


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = fact_audit._TASK._thread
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
    monkeypatch.setattr(fact_audit._TASK, "_busy", False)
    monkeypatch.setattr(fact_audit._TASK, "_thread", None)
    monkeypatch.setattr(
        fact_audit._TASK,
        "_last",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _source(world: World, source_id: str = "ep1", text: str = SOURCE_TEXT) -> str:
    world.add(source_id, text, user_id=USER)
    return source_id


def _fact(
    world: World,
    memory_id: str,
    text: str = FACT_TEXT,
    *,
    episode_id: str | None = "ep1",
    **extra: Any,
) -> str:
    payload: dict[str, Any] = {
        "source": policy.FACT_LAYER_SOURCE,
        "kind": policy.FACT_LAYER_KIND,
        "user_id": USER,
    }
    if episode_id is not None:
        payload["episode_id"] = episode_id
    payload.update(extra)
    return world.add(memory_id, text, **payload)


def _llm(*responses: str) -> FakeLLM:
    fake = FakeLLM()
    fake.responses = list(responses)
    return fake


def _answer(verdict: str, score: float | None = None, reason: str = "核对结果") -> str:
    body: dict[str, Any] = {"verdict": verdict, "reason": reason}
    if score is not None:
        body["score"] = score
    return json.dumps(body, ensure_ascii=False)


def test_skip_reason_distinguishes_non_fact_hidden_and_private() -> None:
    plain = {"source": policy.FACT_LAYER_SOURCE, "kind": policy.FACT_LAYER_KIND}
    assert fact_audit._skip_reason({"source": "episode", "kind": "fact"}) == "not_fact"
    assert fact_audit._skip_reason({**plain, "invalid_at": "2020-01-01T00:00:00+00:00"}) == "hidden"
    assert fact_audit._skip_reason({**plain, "sensitivity": "private"}) == "private"
    assert fact_audit._skip_reason(plain) == ""


def test_verbatim_verdict_normalizes_whitespace_and_fullwidth() -> None:
    assert fact_audit._verbatim_verdict(SOURCE_TEXT, FACT_TEXT) == fact_audit.Verdict(
        "grounded", 1.0, "与来源原文一致"
    )
    compact_source = "部署使用Ｑｄｒａｎｔ作为向量库，端口 6333。"
    assert fact_audit._verbatim_verdict(compact_source, "部署使用 Qdrant 作为向量库") is not None
    assert fact_audit._verbatim_verdict(SOURCE_TEXT, "部署使用 Redis 作为向量库") is None


def test_parse_answer_handles_fences_defaults_clamping_and_invalid() -> None:
    fenced = "```json\n" + _answer("supported", 0.8, "原文支持") + "\n```"
    parsed = fact_audit._parse_answer(fenced)
    assert parsed is not None
    assert (parsed.verdict, parsed.score, parsed.reason) == ("supported", 0.8, "原文支持")

    assert fact_audit._parse_answer(_answer("supported")).score == 1.0
    assert fact_audit._parse_answer(_answer("partial")).score == 0.5
    assert fact_audit._parse_answer(_answer("unsupported")).score == 0.0
    clamped = fact_audit._parse_answer(_answer("supported", 4.2))
    assert clamped is not None and clamped.score == 1.0
    assert fact_audit._parse_answer(_answer("unsupported", -1.0)).score == 0.0
    nan = fact_audit._parse_answer('{"verdict": "partial", "score": NaN}')
    assert nan is not None and nan.score == 0.5
    assert math.isnan(float("nan"))
    assert fact_audit._parse_answer('{"verdict": "maybe", "score": 0.9}') is None
    assert fact_audit._parse_answer("[]") is None
    assert fact_audit._parse_answer("not json") is None


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (fact_audit.Verdict("supported", 0.9, ""), False),
        (fact_audit.Verdict("partial", 0.5, ""), False),
        (fact_audit.Verdict("partial", 0.49, ""), True),
        (fact_audit.Verdict("supported", 0.2, ""), True),
        (fact_audit.Verdict("unsupported", 0.9, ""), True),
        (fact_audit.Verdict("grounded", 1.0, ""), False),
    ],
)
def test_is_suspect(verdict: fact_audit.Verdict, expected: bool) -> None:
    assert fact_audit._is_suspect(verdict) is expected


def test_grounded_fact_skips_model_marker_and_review(world: World) -> None:
    _source(world)
    _fact(world, "m1")
    llm = _llm(_answer("unsupported"))

    result = fact_audit.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["grounded"] == 1
    assert result["meta"]["suspect"] == 0
    assert result["meta"]["queued"] == 0
    assert result["findings"] == []
    assert llm.calls == []
    assert "fact_audit" not in world.points["m1"]
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "m1") is None
    assert fact_audit._TASK.read_state()["seen"]["m1"] == world.points["m1"]["norm_hash"]


def test_model_supported_does_not_flag_and_unsupported_flags_and_queues(world: World) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    llm = _llm(_answer("supported", 0.8, "语义一致"))

    clean = fact_audit.run(llm=llm)
    assert clean["ok"] is True
    assert clean["meta"]["judged"] == 1
    assert clean["meta"]["suspect"] == 0
    assert "fact_audit" not in world.points["m1"]
    assert len(llm.calls) == 1

    world.points["m1"].pop("norm_hash", None)
    suspect_llm = _llm(_answer("unsupported", 0.2, "原文写的是 Qdrant"))
    result = fact_audit.run(llm=suspect_llm)

    assert result["ok"] is True
    payload = world.points["m1"]
    assert payload["fact_audit"] == "suspect"
    assert payload["fact_audit_score"] == 0.2
    assert payload["fact_audit_reason"] == "原文写的是 Qdrant"
    assert payload["fact_audit_at"]
    assert payload["data"] == "部署使用 Redis 作为缓存"
    row = review_queue.get(rt.BACKUP_HISTORY_DB, "m1")
    assert row is not None and row["tool"] == "fact_audit" and row["enters_search"] == 1
    finding = result["findings"][0]
    assert finding["memory_id"] == "m1"
    assert finding["source_id"] == "ep1"
    assert finding["text"] == "部署使用 Redis 作为缓存"
    assert finding["source_text"] == SOURCE_TEXT
    assert finding["verdict"] == "unsupported"
    assert finding["score"] == 0.2
    assert finding["queued"] is True
    assert result["meta"]["suspect"] == 1
    assert result["meta"]["queued"] == 1
    assert any(
        row["action"] == "fact_audit_flagged" and row["tool"] == "fact_audit"
        for row in memory_audit.listing("m1")["records"]
    )


def test_low_score_supported_also_flags(world: World) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    llm = _llm(_answer("supported", 0.2, "仅少量相符"))
    result = fact_audit.run(llm=llm)
    assert result["meta"]["suspect"] == 1
    assert world.points["m1"]["fact_audit"] == "suspect"


@pytest.mark.parametrize("episode_id", [None, "missing"])
def test_source_missing_flags_without_model(world: World, episode_id: str | None) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存", episode_id=episode_id)
    llm = _llm(_answer("supported", 0.9))
    result = fact_audit.run(llm=llm)
    assert llm.calls == []
    assert world.points["m1"]["fact_audit"] == "suspect"
    assert world.points["m1"]["fact_audit_score"] == 0.0
    assert result["findings"][0]["verdict"] == "source_missing"
    assert result["findings"][0]["source_text"] == ""


def test_source_with_empty_text_flags_without_model(world: World) -> None:
    _source(world, text="   ")
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    llm = _llm(_answer("supported", 0.9))
    result = fact_audit.run(llm=llm)
    assert llm.calls == []
    assert result["findings"][0]["verdict"] == "source_missing"
    assert world.points["m1"]["fact_audit"] == "suspect"


@pytest.mark.parametrize("response", ["not json", ""])
def test_parse_failure_records_failure_without_seen_or_marker(world: World, response: str) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    result = fact_audit.run(llm=_llm(response))
    assert result["meta"]["failed"] == 1
    assert result["failures"] == [{"memory_id": "m1", "error": "parse"}]
    assert "fact_audit" not in world.points["m1"]
    assert review_queue.get(rt.BACKUP_HISTORY_DB, "m1") is None
    assert "m1" not in fact_audit._TASK.read_state()["seen"]


def test_model_exception_records_failure_and_retries_next_round(world: World) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")

    class _BrokenLLM:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            del messages
            raise RuntimeError("model down")

    first = fact_audit.run(llm=_BrokenLLM())
    assert first["failures"] == [{"memory_id": "m1", "error": "RuntimeError"}]
    assert "m1" not in fact_audit._TASK.read_state()["seen"]

    second = fact_audit.run(llm=_llm(_answer("supported", 0.9)))
    assert second["meta"]["judged"] == 1
    assert "m1" in fact_audit._TASK.read_state()["seen"]


def test_recheck_passing_clears_earlier_suspect_fields(world: World) -> None:
    _source(world)
    _fact(
        world,
        "m1",
        "部署使用 Qdrant 作为向量库",
        fact_audit="suspect",
        fact_audit_score=0.1,
        fact_audit_reason="旧疑点",
        fact_audit_at="2026-01-01T00:00:00+00:00",
    )
    result = fact_audit.run(llm=_llm())
    assert result["meta"]["grounded"] == 1
    for key in fact_audit._AUDIT_KEYS:
        assert key not in world.points["m1"]


def test_limit_seen_trim_and_scroll_failure(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _source(world)
    for index in range(5):
        _fact(world, f"m{index}", f"事实文本 {index} 与来源不一致")
    monkeypatch.setattr(rt, "FACT_AUDIT_LIMIT", 2)
    llm = _llm(_answer("supported", 0.9), _answer("supported", 0.9))
    result = fact_audit.run(llm=llm)
    assert result["meta"]["scanned"] == 2
    assert len(llm.calls) == 2

    monkeypatch.setattr(fact_audit, "_SEEN_MAX", 2)
    state = fact_audit._TASK.read_state()
    state["seen"] = {"a": "1", "b": "2", "c": "3", "d": "4"}
    fact_audit._TASK.write_state(state)
    world.qdrant.fail_scroll = True
    failed = fact_audit.run(llm=llm)
    assert failed["failures"] == [{"memory_id": "", "error": "scroll"}]
    assert len(fact_audit._TASK.read_state()["seen"]) <= 2


def test_write_lock_contention_and_enqueue_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    monkeypatch.setattr(rt, "WRITE_LOCK_TIMEOUT", 0.01)
    assert rt.WRITE_LOCK.acquire() is True
    try:
        result = fact_audit.run(llm=_llm(_answer("unsupported", 0.1)))
    finally:
        rt.WRITE_LOCK.release()
    assert result["failures"] == [{"memory_id": "m1", "error": "mark"}]
    assert "m1" not in fact_audit._TASK.read_state()["seen"]
    assert "fact_audit" not in world.points["m1"]

    monkeypatch.setattr(rt, "WRITE_LOCK_TIMEOUT", 5.0)

    def bad_enqueue(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        return None

    monkeypatch.setattr(review_queue, "enqueue", bad_enqueue)
    second = fact_audit.run(llm=_llm(_answer("unsupported", 0.1)))
    assert second["failures"] == [{"memory_id": "m1", "error": "review enqueue"}]
    assert "m1" not in fact_audit._TASK.read_state()["seen"]
    assert world.points["m1"]["fact_audit"] == "suspect"


def test_report_archive_latest_snapshot_and_report_name(world: World) -> None:
    _source(world)
    _fact(world, "m1", "部署使用 Redis 作为缓存")
    result = fact_audit.run(llm=_llm(_answer("unsupported", 0.2, "不一致")))
    latest = Path(result["report"])
    assert latest.is_file()
    assert latest.parent == fact_audit.directory()
    assert latest.name == "latest.json"
    assert fact_audit.latest_path().is_file()
    assert (
        json.loads(fact_audit.latest_path().read_text(encoding="utf-8"))["findings"]
        == (result["findings"])
    )
    # History lives in a rolling archive, not one file per pass.
    assert not list(fact_audit.directory().glob("fact-audit-*.json"))
    assert list(fact_audit.directory().glob("fact-audit-*.jsonl"))

    snap = fact_audit.snapshot()
    assert snap["findings"] == result["findings"]
    assert snap["failures"] == []
    assert snap["meta"]["suspect"] == 1
    assert any(item["latest"] for item in snap["reports"])
    assert fact_audit.reports()[0]["findings"] == 1
    archived = [row for row in fact_audit.reports() if not row["latest"]]
    assert len(archived) == 1
    rid = archived[0]["name"]
    assert fact_audit.snapshot(rid)["selected_report"] == rid
    assert fact_audit.snapshot(rid)["findings"] == result["findings"]
    assert fact_audit.snapshot("../ai-memory.sqlite")["report_error"] == "没有这份报告"


def test_start_and_maybe_due_respect_flag_busy_and_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    assert fact_audit.start() == {"ok": False, "error": "fact_audit requires Qdrant"}

    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        del llm
        entered.set()
        assert release.wait(10.0)
        return {"ok": True, "meta": {"scanned": 1}, "report": "", "findings": []}

    monkeypatch.setattr(fact_audit._TASK, "run_fn", slow_run)
    monkeypatch.setattr(rt, "FACT_AUDIT", True)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    try:
        started = fact_audit.start()
        assert started["ok"] is True
        assert started["text"] == "事实校核已开始"
        assert entered.wait(5.0)
        assert fact_audit.running() is True
        assert fact_audit.start() == {"ok": False, "error": "事实校核进行中"}
        fact_audit.maybe_due()
    finally:
        release.set()
        _join()
    assert fact_audit.running() is False
    assert schedule_state.snapshot()["fact_audit"]

    state = fact_audit._TASK.read_state()
    state["last_finished"] = advisory_task.now_text()
    fact_audit._TASK.write_state(state)
    calls: list[str] = []
    monkeypatch.setattr(fact_audit._TASK, "start", lambda: calls.append("due") or {"ok": True})
    fact_audit.maybe_due()
    assert calls == []
    monkeypatch.setattr(rt, "FACT_AUDIT", False)
    state["last_finished"] = "2020-01-01T00:00:00+00:00"
    fact_audit._TASK.write_state(state)
    fact_audit.maybe_due()
    assert calls == []
    monkeypatch.setattr(rt, "FACT_AUDIT", True)
    fact_audit.maybe_due()
    assert calls == ["due"]
    assert tmp_path.is_dir()


def test_review_tools_held_ids_and_queue_filter(world: World, tmp_path: Path) -> None:
    assert "fact_audit" in policy.REVIEW_TOOLS
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="fact_audit",
        memory_id="m_fact",
        user_id=USER,
        project="",
        enters_search=True,
        refresh=True,
    )
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="pii",
        memory_id="m_pii",
        user_id=USER,
        project="",
        enters_search=True,
        refresh=True,
    )
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="distill",
        memory_id="m_distill",
        user_id=USER,
        project="",
        enters_search=True,
        refresh=True,
    )
    held = review_queue.held_ids(rt.BACKUP_HISTORY_DB)
    assert "m_fact" not in held
    assert "m_pii" not in held
    assert "m_distill" in held

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/review-queue",
        {"tool": "fact_audit"},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert [row["memory_id"] for row in payload["records"]] == ["m_fact"]
    status, bad = dashboard.handle(
        "GET",
        "/dashboard/review-queue",
        {"tool": "nope"},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 400
    assert "fact_audit" in bad["error"]


def test_review_decide_accept_clears_and_reject_keeps_marker(world: World) -> None:
    _source(world, text=SOURCE_TEXT)
    world.add("m1", "部署使用 Redis 作为缓存", user_id=GLOBAL)
    for key, value in {
        "fact_audit": "suspect",
        "fact_audit_score": 0.1,
        "fact_audit_reason": "不一致",
        "fact_audit_at": "2026-01-01T00:00:00+00:00",
    }.items():
        world.points["m1"][key] = value
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="fact_audit",
        memory_id="m1",
        user_id=GLOBAL,
        project="",
        enters_search=True,
        refresh=True,
    )

    status, accepted = review_api.decide_one("m1", "accept")
    assert status == 200 and accepted["status"] == "accepted"
    assert accepted["cleared"] is True
    for key in fact_audit._AUDIT_KEYS:
        assert key not in world.points["m1"]
    assert world.points["m1"]["cite_count"] == 1
    assert any(
        row["action"] == "fact_audit_accepted" and row["tool"] == "fact_audit"
        for row in memory_audit.listing("m1")["records"]
    )
    again = review_api.decide_one("m1", "accept")
    assert again[1]["unchanged"] is True
    assert world.points["m1"]["cite_count"] == 1

    world.points["m1"]["fact_audit"] = "suspect"
    world.points["m1"]["fact_audit_score"] = 0.2
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="fact_audit",
        memory_id="m1",
        user_id=GLOBAL,
        project="",
        enters_search=True,
        refresh=True,
    )
    status, rejected = review_api.decide_one("m1", "reject")
    assert status == 200 and rejected["status"] == "rejected"
    assert rejected["cleared"] is False
    assert world.points["m1"]["fact_audit"] == "suspect"
    assert world.points["m1"]["reject_count"] == 1
    assert any(
        row["action"] == "fact_audit_rejected" for row in memory_audit.listing("m1")["records"]
    )


def test_review_accept_missing_memory_returns_404(world: World) -> None:
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool="fact_audit",
        memory_id="gone",
        user_id=USER,
        project="",
        enters_search=True,
    )
    status, payload = review_api.decide_one("gone", "accept")
    assert status == 404
    assert payload["ok"] is False


def test_runtime_switches_scheduler_and_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT", raising=False)
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT_INTERVAL", raising=False)
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT_LIMIT", raising=False)
    assert rt.FACT_AUDIT is False
    assert rt.FACT_AUDIT_INTERVAL == 86400
    assert rt.FACT_AUDIT_LIMIT == 30
    assert "AI_MEMORY_FACT_AUDIT" in ai_memory_background._RUNTIME_HOT
    assert "AI_MEMORY_FACT_AUDIT_INTERVAL" in ai_memory_background._RUNTIME_HOT
    assert "AI_MEMORY_FACT_AUDIT_LIMIT" in ai_memory_background._RUNTIME_HOT
    assert "fact_audit" in rt.SMALL_LLM_TASK_NAMES

    monkeypatch.setenv("AI_MEMORY_FACT_AUDIT", "true")
    monkeypatch.setenv("AI_MEMORY_FACT_AUDIT_INTERVAL", "10")
    monkeypatch.setenv("AI_MEMORY_FACT_AUDIT_LIMIT", "999")
    rt.reload_operator_switches()
    assert rt.FACT_AUDIT is True
    assert rt.FACT_AUDIT_INTERVAL == 3600
    assert rt.FACT_AUDIT_LIMIT == 200
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT", raising=False)
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT_INTERVAL", raising=False)
    monkeypatch.delenv("AI_MEMORY_FACT_AUDIT_LIMIT", raising=False)

    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert {"fact_audit", "fact_audit_interval", "fact_audit_limit"} <= set(fields)
    assert fields["fact_audit"].group == "定时任务"

    assert "fact_audit" in schedule_plan.PRIORITY
    assert schedule_plan.stagger_seconds("fact_audit") == 8400.0
    assert any(
        name == "事实一致性校验" and group == "审核" for _, name, group in schedule_state.JOBS
    )

    calls: list[str] = []
    monkeypatch.setattr(fact_audit, "start", lambda: calls.append("start") or {"ok": True})
    monkeypatch.setattr(fact_audit, "maybe_due", lambda: calls.append("due"))
    monkeypatch.setattr(rt, "FACT_AUDIT", False)
    job = scheduler.JOBS["fact_audit"]
    assert job.enabled() is False
    monkeypatch.setattr(rt, "FACT_AUDIT", True)
    assert job.enabled() is True
    job.run(True)
    job.run(False)
    assert calls == ["start", "due"]


def test_dashboard_fact_audit_and_schedules_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert dashboard.methods_for("/dashboard/fact-audit") == "GET, POST, OPTIONS"
    monkeypatch.setattr(rt, "FACT_AUDIT", True)
    monkeypatch.setattr(rt, "FACT_AUDIT_INTERVAL", 7200)
    monkeypatch.setattr(rt, "FACT_AUDIT_LIMIT", 12)
    status, payload = dashboard.handle(
        "GET", "/dashboard/fact-audit", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["ok"] is True
    for key in (
        "findings",
        "failures",
        "meta",
        "reports",
        "enabled",
        "interval",
        "limit",
        "history",
    ):
        assert key in payload
    assert "last" in payload

    calls: list[Any] = []
    monkeypatch.setattr(fact_audit, "start", lambda: calls.append("run") or {"ok": True})
    status, started = dashboard.handle(
        "POST",
        "/dashboard/fact-audit",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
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
        "/dashboard/fact-audit",
        {},
        {"action": "save", "values": {"fact_audit_interval": 9000, "fact_audit_limit": 20}},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert "restart_required" in saved

    status, bad = dashboard.handle(
        "POST",
        "/dashboard/fact-audit",
        {},
        {"action": "delete"},
        journal=_journal(tmp_path),
    )
    assert status == 400

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    row = next(item for item in schedules["jobs"] if item["key"] == "fact_audit")
    assert {field["name"] for field in row["fields"]} == {
        "fact_audit_interval",
        "fact_audit_limit",
    }
    assert row["switch"] == "fact_audit"
    assert row["cadence"] and "running" in row and "next_at" in row


def test_advisory_task_shared_layer_and_existing_modules_unchanged(world: World) -> None:
    calls: list[dict[str, Any]] = []
    task = advisory_task.AdvisoryTask(
        job="unit_advisory",
        directory_name="unit-advisory",
        report_prefix="unit",
        flag_attr="FACT_AUDIT",
        interval_attr="FACT_AUDIT_INTERVAL",
        limit_attr="FACT_AUDIT_LIMIT",
        run_fn=lambda: {"ok": True},
        record_fn=calls.append,
        failure_text="失败",
        started_text="已开始",
        busy_text="进行中",
        items_key="candidates",
    )
    path = task.write_report(
        {
            "meta": {"ran_at": advisory_task.now_text()},
            "candidates": [{"name": "a"}],
            "failures": [],
        }
    )
    assert path is not None and task.latest_path().is_file()
    assert task.reports()[0]["candidates"] == 1
    assert task.report_path("bad/name.json") is None
    assert task.report_path(path.name) == path

    state = task.read_state()
    assert state["seen"] == {}
    state["seen"] = {"m1": "sig"}
    task.write_state(state)
    assert task.read_state()["seen"] == {"m1": "sig"}
    assert advisory_task.parse_stamp("not a date") is None
    assert advisory_task.parse_stamp("2026-01-01T00:00:00") is not None
    assert task.snapshot()["candidates"] == [{"name": "a"}]
    assert fact_audit._TASK.items_key == "findings"

    from app import entity_align, pii_suggest, tag_suggest

    for module, key in (
        (tag_suggest, "suggestions"),
        (entity_align, "suggestions"),
        (pii_suggest, "suggestions"),
    ):
        snap = module.snapshot()
        assert key in snap
        assert isinstance(snap["reports"], list)
    assert review_queue.held_ids(Path("/nonexistent/path/queue.sqlite")) == frozenset()
