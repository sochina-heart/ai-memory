"""缺口驱动主动提问：簇取样、模型与模板回退、缓存脱敏、报告与后台任务。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from app import (
    advisory_task,
    ai_memory_background,
    dashboard,
    fact_audit,
    gap_clusters,
    gap_questions,
    llm_observe,
    schedule_plan,
    schedule_state,
    scheduler,
    secret_store,
    tuning_suggest,
)
from app import (
    ai_diagnostics as diag,
)
from app import (
    ai_memory_runtime as rt,
)
from app.activity import ActivityLog
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = gap_questions._TASK._thread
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
    monkeypatch.setattr(gap_questions._TASK, "_busy", False)
    monkeypatch.setattr(gap_questions._TASK, "_thread", None)
    monkeypatch.setattr(
        gap_questions._TASK,
        "_last",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _clusters(
    clusters: list[dict[str, Any]],
    *,
    meta: dict[str, Any] | None = None,
) -> Path:
    path = gap_clusters.latest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "meta": meta or {"input_digest": "digest-1"},
        "clusters": clusters,
    }
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return path


def _cluster(
    label: str = "部署",
    count: int = 3,
    queries: list[str] | None = None,
    gap_ids: list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "label": label,
        "count": count,
        "queries": queries if queries is not None else ["Qdrant 端口是多少"],
        "gap_ids": gap_ids if gap_ids is not None else [1, 2],
        "suggestion": "补充部署依据",
    }


def _llm(*responses: str) -> FakeLLM:
    fake = FakeLLM()
    fake.responses = list(responses)
    return fake


def _answer(questions: list[Any], reason: str = "这些主题缺少记忆") -> str:
    return json.dumps({"questions": questions, "reason": reason}, ensure_ascii=False)


def test_cluster_text_cleans_ids_label_and_count() -> None:
    cleaned = gap_questions._cluster_text(
        _cluster(
            label="",
            count=0,
            queries=["  q1  ", "", "q2"],
            gap_ids=["3", 3, "x", None, True, 1],
        )
    )
    assert cleaned["label"] == "未命名主题"
    assert cleaned["queries"] == ["q1", "q2"]
    assert cleaned["gap_ids"] == [3, 1]
    assert cleaned["count"] == 2
    assert cleaned["suggestion"] == "补充部署依据"
    assert gap_questions._cluster_text({"label": "A", "count": 7})["count"] == 7


def test_safe_text_drops_secrets_and_pii_and_caps_length() -> None:
    assert gap_questions._safe_text("sk-abcdefghijklmnopqrstuvwxyz123456", 120) == ""
    assert gap_questions._safe_text("Bearer abcdefghijklmnopqrstuvwxyz", 120) == ""
    assert gap_questions._safe_text("联系 alice@example.com", 120) == ""
    assert gap_questions._safe_text("手机 13800138000", 120) == ""
    assert gap_questions._safe_text("x" * 300, 40) == "x" * 40
    assert gap_questions._safe_text("Qdrant 端口是多少", 120) == "Qdrant 端口是多少"


def test_parse_answer_filters_invalid_and_sensitive_questions() -> None:
    raw = (
        "```json\n"
        + _answer(
            ["问题一", "问题一", "邮箱 alice@example.com", "sk-abcdefghijklmnopqrstuvwxyz123456"],
            reason="补充依据",
        )
        + "\n```"
    )
    parsed = gap_questions._parse_answer(raw)
    assert parsed == (["问题一"], "补充依据")
    assert gap_questions._parse_answer(_answer(["a", "b", "c", "d"]))[0] == ["a", "b", "c"]
    unsafe_reason = gap_questions._parse_answer(
        _answer(["问题一"], reason="sk-abcdefghijklmnopqrstuvwxyz123456")
    )
    assert unsafe_reason == (["问题一"], "")
    assert gap_questions._parse_answer(_answer([], reason="reason")) is None
    assert gap_questions._parse_answer("[]") is None


def test_fallback_questions_use_first_query_or_generic_template() -> None:
    with_query, reason = gap_questions._fallback_questions(
        {"label": "部署", "queries": ["Qdrant 端口是多少"]}
    )
    assert reason == "规则模板"
    assert "Qdrant 端口是多少" in with_query[0]
    generic, _ = gap_questions._fallback_questions({"label": "部署"})
    assert "相关记忆" in generic[0]
    unsafe, _ = gap_questions._fallback_questions(
        {"label": "邮箱 alice@example.com", "queries": []}
    )
    assert unsafe == []


def test_ask_cluster_passes_task_name_and_handles_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    real_invoke = llm_observe.invoke

    def traced_invoke(llm: Any, messages: Any, *, task: str = "") -> Any:
        seen.append(task)
        return real_invoke(llm, messages, task=task)

    monkeypatch.setattr(llm_observe, "invoke", traced_invoke)
    cluster = gap_questions._cluster_text(_cluster())
    questions, reason, source, error = gap_questions._ask_cluster(
        cluster, _llm(_answer(["询问端口配置"], "缺少部署信息"))
    )
    assert (questions, reason, source, error) == (["询问端口配置"], "缺少部署信息", "llm", "")
    assert seen == ["gap_questions"]

    class _BrokenLLM:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            del messages
            raise RuntimeError("model down")

    assert gap_questions._ask_cluster(cluster, _BrokenLLM()) == ([], "", "fallback", "RuntimeError")
    assert gap_questions._ask_cluster(cluster, _llm("not json")) == ([], "", "fallback", "parse")

    summary_calls: list[str] = []
    monkeypatch.setattr(
        rt,
        "_llm_summary",
        lambda prompt, system, *, task="": summary_calls.append(task)
        or _answer(["默认模型问题"]),
    )
    assert gap_questions._ask_cluster(cluster, None)[0] == ["默认模型问题"]
    assert summary_calls == ["gap_questions"]


def test_run_without_cluster_report_returns_error(tmp_path: Path) -> None:
    result = gap_questions.run(llm=_llm())
    assert result == {"ok": False, "error": "还没有缺口聚类报告，先运行缺口聚类"}
    assert not gap_questions.latest_path().exists()

    _clusters([])
    assert gap_questions.run(llm=_llm())["ok"] is False
    assert not gap_questions.latest_path().exists()
    assert tmp_path.is_dir()


def test_run_orders_by_count_and_writes_report(monkeypatch: pytest.MonkeyPatch) -> None:
    _clusters(
        [
            _cluster("小簇", count=1, queries=["小问题"], gap_ids=[9]),
            _cluster("大簇", count=8, queries=["大问题"], gap_ids=[1, 2]),
            _cluster("中簇", count=4, queries=["中问题"], gap_ids=[3]),
            _cluster("空簇", count=0, queries=[], gap_ids=[]),
        ]
    )
    monkeypatch.setattr(rt, "GAP_QUESTIONS_LIMIT", 2)
    llm = _llm(
        _answer(["大问题一", "大问题二"], "大簇理由"),
        _answer(["中问题一"], "中簇理由"),
    )
    result = gap_questions.run(llm=llm)
    assert result["ok"] is True
    assert [item["label"] for item in result["questions"]] == ["大簇", "大簇", "中簇"]
    assert result["meta"]["clusters"] == 2
    assert result["meta"]["questions"] == 3
    assert result["meta"]["failed"] == 0
    assert result["meta"]["limit"] == 2
    assert result["meta"]["source_digest"] == "digest-1"
    first = result["questions"][0]
    assert set(first) == {
        "question_id",
        "question",
        "label",
        "queries",
        "gap_ids",
        "suggestion",
        "reason",
        "source",
    }
    assert first["source"] == "llm"
    expected_cluster = gap_questions._cluster_text(
        _cluster("大簇", 8, ["大问题"], [1, 2])
    )
    assert first["question_id"].startswith(gap_questions._signature(expected_cluster))
    archive = Path(result["report"])
    assert archive.parent == gap_questions.directory()
    assert json.loads(gap_questions.latest_path().read_text(encoding="utf-8"))["questions"] == (
        result["questions"]
    )


def test_cache_hits_on_second_run_and_trims_to_500(monkeypatch: pytest.MonkeyPatch) -> None:
    _clusters([_cluster()])
    llm = _llm(_answer(["缓存问题"], "缓存理由"))
    first = gap_questions.run(llm=llm)
    assert first["questions"][0]["source"] == "llm"
    assert gap_questions._cache_path().is_file()

    second = gap_questions.run(llm=_llm(_answer(["不应调用"], "x")))
    assert second["questions"][0]["source"] == "cache"
    assert second["questions"][0]["question"] == "缓存问题"
    assert second["questions"][0]["question_id"] == first["questions"][0]["question_id"]
    assert len(llm.calls) == 1

    monkeypatch.setattr(gap_questions, "_CACHE_MAX", 3)
    cache = {f"sig{i}": {"questions": [f"q{i}"], "reason": ""} for i in range(5)}
    gap_questions._write_cache(cache)
    _clusters([_cluster("新簇", count=9, queries=["新问题"], gap_ids=[8])])
    gap_questions.run(llm=_llm(_answer(["新生成"], "理由")))
    assert len(gap_questions._read_cache()) <= 3
    assert os.environ.get("AI_MEMORY_ORIGIN") == "test"


def test_failed_cluster_falls_back_without_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    _clusters([_cluster("坏簇"), _cluster("好簇", count=2, queries=["好问题"], gap_ids=[5])])
    monkeypatch.setattr(rt, "GAP_QUESTIONS_LIMIT", 2)
    llm = _llm("not json", _answer(["好问题一"], "好理由"))
    result = gap_questions.run(llm=llm)
    assert result["meta"]["failed"] == 1
    assert result["failures"] == [{"label": "坏簇", "error": "parse"}]
    by_label = {item["label"]: item for item in result["questions"]}
    assert by_label["坏簇"]["source"] == "fallback"
    assert "Qdrant 端口是多少" in by_label["坏簇"]["question"]
    assert by_label["好簇"]["source"] == "llm"
    cache = gap_questions._read_cache()
    assert all("坏簇" not in json.dumps(value, ensure_ascii=False) for value in cache.values())


def test_sensitive_model_output_is_dropped_and_replaced_by_template() -> None:
    _clusters([_cluster()])
    llm = _llm(_answer(["邮箱 alice@example.com", "sk-abcdefghijklmnopqrstuvwxyz123456"]))
    result = gap_questions.run(llm=llm)
    assert result["failures"] == [{"label": "部署", "error": "parse"}]
    assert result["questions"][0]["source"] == "fallback"
    assert "alice@example.com" not in result["report"]
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in result["report"]
    assert "alice@example.com" not in gap_questions.snapshot()["export"]


def test_needs_qdrant_false_while_fact_audit_and_tuning_require_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    assert gap_questions._TASK.needs_qdrant is False
    _clusters([_cluster()])
    assert gap_questions.start()["ok"] is True
    _join()
    assert fact_audit._TASK.needs_qdrant is True
    assert tuning_suggest._TASK.needs_qdrant is True
    assert fact_audit.start() == {"ok": False, "error": "fact_audit requires Qdrant"}
    assert tuning_suggest.start() == {"ok": False, "error": "tuning_suggest requires Qdrant"}


def test_snapshot_export_report_selection_and_counts() -> None:
    _clusters([_cluster()])
    result = gap_questions.run(llm=_llm(_answer(["询问端口"], "缺少信息")))
    snap = gap_questions.snapshot()
    for key in (
        "questions",
        "failures",
        "export",
        "reports",
        "meta",
        "enabled",
        "interval",
        "limit",
    ):
        assert key in snap
    assert "- [ ] " in snap["export"]
    assert "询问端口" in snap["export"] and "主题：部署" in snap["export"]
    assert "缺口 id：1,2" in snap["export"]
    assert gap_questions.reports()[0]["questions"] == 1
    archive = Path(result["report"])
    assert gap_questions.snapshot(archive.name)["selected_report"] == archive.name
    assert gap_questions.snapshot("../secrets.sqlite")["report_error"] == "没有这份报告"
    assert gap_questions.snapshot()["export"] != ""
    assert gap_questions._export_text([]) == ""
    assert gap_questions._export_text([{"question": "", "label": "空"}]) == ""
    assert gap_questions._export_text([{"question": "有问题", "label": ""}]) == (
        "# 待补充问题\n\n- [ ] 有问题（主题：未分类；缺口 id：—）\n"
    )


def test_runtime_switches_scheduler_and_secret_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env in (
        "AI_MEMORY_GAP_QUESTIONS",
        "AI_MEMORY_GAP_QUESTIONS_INTERVAL",
        "AI_MEMORY_GAP_QUESTIONS_LIMIT",
    ):
        monkeypatch.delenv(env, raising=False)
    assert rt.GAP_QUESTIONS is False
    assert rt.GAP_QUESTIONS_INTERVAL == 86400
    assert rt.GAP_QUESTIONS_LIMIT == 10
    for env in (
        "AI_MEMORY_GAP_QUESTIONS",
        "AI_MEMORY_GAP_QUESTIONS_INTERVAL",
        "AI_MEMORY_GAP_QUESTIONS_LIMIT",
    ):
        assert env in ai_memory_background._RUNTIME_HOT
    monkeypatch.setenv("AI_MEMORY_GAP_QUESTIONS", "true")
    monkeypatch.setenv("AI_MEMORY_GAP_QUESTIONS_INTERVAL", "10")
    monkeypatch.setenv("AI_MEMORY_GAP_QUESTIONS_LIMIT", "999")
    rt.reload_operator_switches()
    assert rt.GAP_QUESTIONS is True
    assert rt.GAP_QUESTIONS_INTERVAL == 3600
    assert rt.GAP_QUESTIONS_LIMIT == 50
    assert "gap_questions" in rt.SMALL_LLM_TASK_NAMES

    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert {"gap_questions", "gap_questions_interval", "gap_questions_limit"} <= set(fields)
    assert "gap_questions" in schedule_plan.PRIORITY
    assert schedule_plan.stagger_seconds("gap_questions") == 12600.0
    assert any(name == "缺口主动提问" and group == "测评" for _, name, group in schedule_state.JOBS)

    calls: list[str] = []
    monkeypatch.setattr(gap_questions, "start", lambda: calls.append("start") or {"ok": True})
    monkeypatch.setattr(gap_questions, "maybe_due", lambda: calls.append("due"))
    monkeypatch.setattr(rt, "GAP_QUESTIONS", True)
    job = scheduler.JOBS["gap_questions"]
    assert job.enabled() is True
    job.run(True)
    job.run(False)
    assert calls == ["start", "due"]


def test_dashboard_gap_questions_and_schedules_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert dashboard.methods_for("/dashboard/gap-questions") == "GET, POST, OPTIONS"
    monkeypatch.setattr(rt, "GAP_QUESTIONS", True)
    monkeypatch.setattr(rt, "GAP_QUESTIONS_INTERVAL", 7200)
    monkeypatch.setattr(rt, "GAP_QUESTIONS_LIMIT", 5)
    status, payload = dashboard.handle(
        "GET", "/dashboard/gap-questions", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and payload["ok"] is True
    assert "last" in payload and "export" in payload and "questions" in payload

    calls: list[str] = []
    monkeypatch.setattr(gap_questions, "start", lambda: calls.append("run") or {"ok": True})
    status, started = dashboard.handle(
        "POST", "/dashboard/gap-questions", {}, {"action": "run"}, journal=_journal(tmp_path)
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
        "/dashboard/gap-questions",
        {},
        {"action": "save", "values": {"gap_questions_interval": 9000, "gap_questions_limit": 12}},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert "restart_required" in saved
    status, bad = dashboard.handle(
        "POST", "/dashboard/gap-questions", {}, {"action": "delete"}, journal=_journal(tmp_path)
    )
    assert status == 400

    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    row = next(item for item in schedules["jobs"] if item["key"] == "gap_questions")
    assert {field["name"] for field in row["fields"]} == {
        "gap_questions_interval",
        "gap_questions_limit",
    }
    assert row["switch"] == "gap_questions"
    assert row["cadence"] and "running" in row and "next_at" in row


def test_advisory_task_questions_key_and_mock_fixture(world: World) -> None:
    task = advisory_task.AdvisoryTask(
        job="unit_gap",
        directory_name="unit-gap",
        report_prefix="unit",
        flag_attr="GAP_QUESTIONS",
        interval_attr="GAP_QUESTIONS_INTERVAL",
        limit_attr="GAP_QUESTIONS_LIMIT",
        run_fn=lambda: {"ok": True},
        record_fn=lambda result: None,
        failure_text="失败",
        started_text="已开始",
        busy_text="进行中",
        items_key="questions",
        needs_qdrant=False,
    )
    task.write_report(
        {"meta": {"ran_at": advisory_task.now_text()}, "questions": [{"question": "q"}]}
    )
    assert task.snapshot()["questions"] == [{"question": "q"}]
    assert task.reports()[0]["questions"] == 1
    assert gap_questions._export_text([]) == ""
    assert world.qdrant.scrolls == 0
