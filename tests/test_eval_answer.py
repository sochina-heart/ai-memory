"""答案级评测：作答与裁判、诊断、报告、接口、定时任务和页面契约。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

import app.ai_memory_search as search_mod
from app import ai_memory_runtime as rt
from app import dashboard, eval_answer, health_report, secret_store
from app.activity import ActivityLog
from tests.fakes import FakeLLM, World

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _write_questions(items: list[dict[str, Any]]) -> Path:
    path = eval_answer.eval_questions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"items": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _stub_search(
    monkeypatch: pytest.MonkeyPatch, responses: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake(query: str, **kwargs: Any) -> Any:
        calls.append((query, dict(kwargs)))
        value = responses.get(query)
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value()
        return value

    monkeypatch.setattr(search_mod, "memory_search", fake)
    return calls


def _join() -> None:
    thread = eval_answer._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(tmp_path))
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(eval_answer, "_BUSY", False)
    monkeypatch.setattr(eval_answer, "_THREAD", None)
    monkeypatch.setattr(
        eval_answer,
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


def test_run_writes_report_and_summary_matches_results(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "标准记忆一")
    world.add("m2", "另一条记忆")
    world.add("m3", "标准记忆三")
    _write_questions(
        [
            {"id": "m1", "question": "问题一", "project": "proj"},
            {"id": "m3", "question": "问题二", "project": "proj"},
        ]
    )
    calls = _stub_search(
        monkeypatch,
        {
            "问题一": {
                "ok": True,
                "results": [
                    {"id": "m1", "memory": "标准记忆一", "confidence": 0.9},
                    {"id": "m2", "memory": "另一条记忆", "confidence": 0.8},
                ],
            },
            "问题二": {
                "ok": True,
                "results": [{"id": "m2", "memory": "另一条记忆", "confidence": 0.8}],
            },
        },
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"answer": "答案一", "citations": ["m1", "ghost"], "confidence": "high"},
            ensure_ascii=False,
        ),
        json.dumps({"verdict": "correct", "reason": "与标准一致"}, ensure_ascii=False),
        json.dumps(
            {"answer": "答案二", "citations": ["m2"], "confidence": "low"},
            ensure_ascii=False,
        ),
        json.dumps({"verdict": "wrong", "reason": "与标准矛盾"}, ensure_ascii=False),
    ]

    result = eval_answer.run(llm=llm)

    assert result["ok"] is True
    assert calls[0][0] == "问题一"
    assert calls[0][1]["project"] == "proj"
    assert calls[0][1]["limit"] == int(rt.EVAL_ANSWER_TOP_K)
    assert calls[0][1]["mode"] == "hybrid"
    results = result["results"]
    assert [row["verdict"] for row in results] == ["correct", "wrong"]
    assert results[0]["rank"] == 1
    assert results[0]["citations"] == ["m1"]
    assert results[1]["rank"] == 0
    assert results[1]["citations"] == ["m2"]
    summary = result["summary"]
    assert summary["queries"] == len(results) == 2
    assert summary["retrieved"] == sum(1 for row in results if row["rank"] > 0) == 1
    assert summary["correct"] == 1
    assert summary["partial"] == 0
    assert summary["wrong"] == 1
    assert summary["retrieval_recall"] == 0.5
    assert summary["accuracy"] == 0.5
    assert summary["citation_accuracy"] == 1.0
    assert summary["review"] == 0
    assert summary["failed"] == 0
    assert result["diagnosis"] == [
        {
            "kind": "retrieval_miss",
            "memory_ids": ["m3"],
            "question": "问题二",
        }
    ]
    report_path = Path(result["report"])
    assert report_path.is_file()
    assert report_path.parent == eval_answer.directory()
    assert report_path.name.startswith("answer-")
    assert eval_answer.latest_path().is_file()
    latest = json.loads(eval_answer.latest_path().read_text(encoding="utf-8"))
    assert latest["summary"] == summary
    assert latest["results"] == results
    assert latest["diagnosis"] == result["diagnosis"]
    assert latest["meta"]["top_k"] == int(rt.EVAL_ANSWER_TOP_K)


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "{not json",
        json.dumps({"items": []}),
        json.dumps({"items": [{"id": "m1"}, {"question": "只有问题"}]}),
    ],
)
def test_run_without_usable_questions_returns_clear_error_without_model_call(
    world: World, body: str | None
) -> None:
    path = eval_answer.eval_questions_path()
    if body is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    llm = FakeLLM()

    result = eval_answer.run(llm=llm)

    assert result == {"ok": False, "error": "还没有题面，先造题"}
    assert llm.calls == []


@pytest.mark.parametrize("failure", ["raise", "empty"])
def test_search_failure_or_empty_page_is_a_retrieval_miss_and_others_continue(
    world: World, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    world.add("m1", "标准记忆一")
    world.add("m2", "标准记忆二")
    _write_questions(
        [
            {"id": "m1", "question": "问题一"},
            {"id": "m2", "question": "问题二"},
        ]
    )
    first: Any = (
        RuntimeError("search exploded") if failure == "raise" else {"ok": True, "results": []}
    )
    _stub_search(
        monkeypatch,
        {
            "问题一": first,
            "问题二": {
                "ok": True,
                "results": [{"id": "m2", "memory": "标准记忆二", "confidence": 0.9}],
            },
        },
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"answer": "答案二", "citations": ["m2"], "confidence": "high"}, ensure_ascii=False
        ),
        json.dumps({"verdict": "correct", "reason": "一致"}, ensure_ascii=False),
    ]

    result = eval_answer.run(llm=llm)

    assert result["ok"] is True
    first_row, second_row = result["results"]
    assert first_row["rank"] == 0
    assert first_row["answer"] == "材料不足"
    assert first_row["verdict"] == "missing"
    assert first_row["citations"] == []
    assert second_row["verdict"] == "correct"
    assert result["summary"]["queries"] == 2
    assert result["summary"]["retrieval_recall"] == 0.5
    assert result["summary"]["missing"] == 1
    assert result["summary"]["correct"] == 1
    assert len(llm.calls) == 2


def test_answer_accepts_numeric_and_bracket_citation_indices() -> None:
    results = [{"id": "m1", "memory": "材料一"}, {"id": "m2", "memory": "材料二"}]
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {
                "answer": "回答",
                "citations": [1, "[2]", "2", " m1 ", " [ 1 ] ", "0", "3", "ghost"],
                "confidence": "high",
            },
            ensure_ascii=False,
        )
    ]
    parsed = eval_answer._answer(llm, "问题", results)
    assert parsed["answer"] == "回答"
    assert parsed["citations"] == ["m1", "m2"]
    assert "error" not in parsed

    assert eval_answer._citations("1", results) == []
    assert eval_answer._citations(["0", "2", "[02]", "99"], results) == ["m2"]


def test_run_numeric_citations_raise_citation_accuracy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_questions([{"id": "m1", "question": "问题一", "project": "proj"}])
    _stub_search(
        monkeypatch,
        {
            "问题一": {
                "ok": True,
                "results": [
                    {"id": "m1", "memory": "标准记忆一", "confidence": 0.9},
                    {"id": "m2", "memory": "材料二", "confidence": 0.8},
                ],
            }
        },
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"answer": "答案一", "citations": [1, "[2]"], "confidence": "high"}),
        json.dumps({"verdict": "correct", "reason": "与标准一致"}),
    ]

    result = eval_answer.run(llm=llm)

    row = result["results"][0]
    assert row["citations"] == ["m1", "m2"]
    assert row["verdict"] == "correct"
    assert result["summary"]["retrieved"] == 1
    assert result["summary"]["citation_accuracy"] == 1.0


def test_answer_parses_fenced_and_prose_json() -> None:
    results = [{"id": "m1", "memory": "材料一"}, {"id": "m2", "memory": "材料二"}]
    llm = FakeLLM()
    llm.responses = [
        "```json\n"
        + json.dumps(
            {"answer": "围栏里的回答", "citations": ["m1", "ghost"], "confidence": "high"},
            ensure_ascii=False,
        )
        + "\n```"
    ]
    first = eval_answer._answer(llm, "问题", results)
    assert first["answer"] == "围栏里的回答"
    assert first["citations"] == ["m1"]
    assert first["confidence"] == "high"
    assert "error" not in first

    llm = FakeLLM()
    llm.responses = [
        "先说明："
        + json.dumps(
            {"answer": "前后有说明的回答", "citations": ["m2"], "confidence": "medium"},
            ensure_ascii=False,
        )
        + " 完。"
    ]
    second = eval_answer._answer(llm, "问题", results)
    assert second["answer"] == "前后有说明的回答"
    assert second["citations"] == ["m2"]
    assert "error" not in second


def test_answer_invalid_or_missing_answer_keeps_raw_and_marks_parse() -> None:
    results = [{"id": "m1", "memory": "材料一"}]
    raw = "x" * 900
    llm = FakeLLM()
    llm.responses = [raw]
    bad = eval_answer._answer(llm, "问题", results)
    assert bad["answer"] == "x" * 600
    assert bad["error"] == "parse"
    assert bad["citations"] == []

    missing = json.dumps({"citations": ["m1"], "confidence": "high"})
    llm = FakeLLM()
    llm.responses = [missing]
    parsed_without_answer = eval_answer._answer(llm, "问题", results)
    assert parsed_without_answer["answer"] == missing
    assert parsed_without_answer["error"] == "parse"
    assert parsed_without_answer["citations"] == []


def test_judge_invalid_json_falls_back_to_review_without_raising(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "标准记忆一")
    _write_questions([{"id": "m1", "question": "问题一"}])
    _stub_search(
        monkeypatch,
        {
            "问题一": {
                "ok": True,
                "results": [{"id": "m1", "memory": "标准记忆一", "confidence": 0.9}],
            }
        },
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"answer": "答案", "citations": ["m1"], "confidence": "high"}, ensure_ascii=False
        ),
        "裁判不是 JSON",
    ]

    result = eval_answer.run(llm=llm)

    row = result["results"][0]
    assert row["verdict"] == "review"
    assert row["score"] is None
    assert row["error"] == "parse"
    assert result["summary"]["review"] == 1
    assert result["summary"]["failed"] == 1
    assert result["summary"]["accuracy"] == 0.0


def test_missing_gold_falls_back_to_review_and_filters_unknown_citations(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_questions([{"id": "m9", "question": "问题一"}])
    _stub_search(
        monkeypatch,
        {
            "问题一": {
                "ok": True,
                "results": [{"id": "m2", "memory": "别的记忆", "confidence": 0.8}],
            }
        },
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {"answer": "回答", "citations": ["m2", "ghost", "m2"], "confidence": "high"},
            ensure_ascii=False,
        )
    ]

    result = eval_answer.run(llm=llm)

    row = result["results"][0]
    assert row["citations"] == ["m2"]
    assert row["verdict"] == "review"
    assert row["error"] == "missing_gold"
    assert len(llm.calls) == 1
    assert result["summary"]["review"] == 1
    assert result["summary"]["failed"] == 1


def test_diagnosis_marks_misses_answer_gaps_low_confidence_and_health_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        health_report,
        "stored",
        lambda: {
            "items": [
                {"id": "g1", "kind": "cold"},
                {"id": "g1", "kind": "cold"},
                {"id": "g2", "kind": "orphan_fact"},
                {"id": "h1", "kind": "expired"},
                {"id": "h1", "kind": "expired"},
                {"id": "g4", "kind": "cold"},
            ]
        },
    )
    health = eval_answer._health_flags()
    rows = [
        {
            "id": "g1",
            "question": "q1",
            "rank": 0,
            "verdict": "missing",
            "retrieved": [],
            "context": [],
            "judge_reason": "",
        },
        {
            "id": "g2",
            "question": "q2",
            "rank": 1,
            "verdict": "wrong",
            "retrieved": ["g2", "h1"],
            "context": [
                {"id": "h1", "confidence": 0.2},
                {"id": "h1", "confidence": 0.3},
            ],
            "judge_reason": "答错",
        },
        {
            "id": "g3",
            "question": "q3",
            "rank": 2,
            "verdict": "partial",
            "retrieved": ["g3"],
            "context": [{"id": "g3", "confidence": "0.9"}],
            "judge_reason": "漏了条件",
        },
        {
            "id": "g4",
            "question": "q4",
            "rank": 1,
            "verdict": "correct",
            "retrieved": ["g4"],
            "context": [{"id": "g4", "confidence": 0.3}],
            "judge_reason": "",
        },
    ]

    diagnosis = eval_answer._diagnosis(rows, health)

    keys = [(item["kind"], tuple(item["memory_ids"])) for item in diagnosis]
    assert len(keys) == len(set(keys))
    by_kind: dict[str, list[tuple[str, ...]]] = {}
    for item in diagnosis:
        by_kind.setdefault(item["kind"], []).append(tuple(item["memory_ids"]))
    assert by_kind["retrieval_miss"] == [("g1",)]
    assert by_kind["answer_gap"] == [("g2",), ("g3",)]
    assert by_kind["low_confidence"] == [("h1",), ("g4",)]
    assert by_kind["health_flag"] == [("g1",), ("g2",), ("h1",), ("g4",)]
    gap = next(item for item in diagnosis if item["kind"] == "answer_gap")
    assert gap["verdict"] in {"wrong", "partial"}
    low = next(item for item in diagnosis if item["kind"] == "low_confidence")
    assert "confidence" in low
    health_item = next(item for item in diagnosis if item["kind"] == "health_flag")
    assert health_item["health"] in {"cold", "orphan_fact", "expired"}


def test_start_runs_in_background_and_snapshot_exposes_contract_fields(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_questions([{"id": "m1", "question": "问题一"}])
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台评测"
        return {
            "ok": True,
            "meta": {"ran_at": "2026-12-20T10:00:00+08:00"},
            "report": "",
        }

    monkeypatch.setattr(eval_answer, "run", slow_run)
    try:
        started = eval_answer.start()
        assert started["ok"] is True
        assert started["text"] == "答案评测已开始"
        assert entered.wait(5.0)
        assert eval_answer._LAST["running"] is True
        view = eval_answer.snapshot()
        for key in (
            "running",
            "summary",
            "results",
            "diagnosis",
            "enabled",
            "interval",
            "limit",
            "top_k",
            "history",
        ):
            assert key in view
        assert view["running"] is True
        assert view["enabled"] is bool(rt.EVAL_ANSWER)
        assert view["interval"] == int(rt.EVAL_ANSWER_INTERVAL)
        assert view["limit"] == int(rt.EVAL_ANSWER_LIMIT)
        assert view["top_k"] == int(rt.EVAL_ANSWER_TOP_K)
        assert isinstance(view["history"], list)
    finally:
        release.set()
        _join()
    assert eval_answer.snapshot()["running"] is False


def test_eval_answer_route_get_and_run_conflict(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, before = dashboard.handle(
        "GET", "/dashboard/eval-answer", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and before["ok"] is True
    for key in (
        "running",
        "summary",
        "results",
        "diagnosis",
        "enabled",
        "interval",
        "limit",
        "top_k",
        "history",
    ):
        assert key in before

    _write_questions([{"id": "m1", "question": "问题一"}])
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台评测"
        return {"ok": True, "meta": {}, "report": ""}

    monkeypatch.setattr(eval_answer, "run", slow_run)
    try:
        status, started = dashboard.handle(
            "POST",
            "/dashboard/eval-answer",
            {},
            {"action": "run"},
            journal=_journal(tmp_path),
        )
        assert status == 200
        assert started["ok"] is True
        assert started["text"] == "答案评测已开始"
        assert entered.wait(5.0)
        assert started["running"] is True
        status, again = dashboard.handle(
            "POST",
            "/dashboard/eval-answer",
            {},
            {"action": "run"},
            journal=_journal(tmp_path),
        )
        assert status == 409
        assert again["ok"] is False
        assert again["error"] == "答案评测进行中"
    finally:
        release.set()
        _join()


def test_eval_answer_route_save_goes_through_schedules_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, saved = dashboard.handle(
        "POST",
        "/dashboard/eval-answer",
        {},
        {
            "action": "save",
            "values": {
                "eval_answer": True,
                "eval_answer_interval": 7200,
                "eval_answer_limit": 40,
                "eval_answer_top_k": 3,
            },
        },
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert saved["restart_required"] is False
    assert "apply_error" not in saved
    assert rt.EVAL_ANSWER is True
    assert rt.EVAL_ANSWER_INTERVAL == 7200
    assert rt.EVAL_ANSWER_LIMIT == 40
    assert rt.EVAL_ANSWER_TOP_K == 3

    monkeypatch.setattr(dashboard, "_apply_live", lambda kind: (False, "热加载失败"))
    status, failed = dashboard.handle(
        "POST",
        "/dashboard/eval-answer",
        {},
        {"action": "save", "values": {"eval_answer_interval": 3600}},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert failed["restart_required"] is True
    assert failed["apply_error"] == "热加载失败"


def test_maybe_due_respects_off_interval_busy_and_records_missing_questions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "EVAL_ANSWER", False)
    started: list[bool] = []
    monkeypatch.setattr(eval_answer, "start", lambda: started.append(True) or {"ok": True})

    eval_answer.maybe_due()
    assert started == []

    monkeypatch.setattr(rt, "EVAL_ANSWER", True)
    monkeypatch.setattr(rt, "EVAL_ANSWER_INTERVAL", 3600)
    state_path = eval_answer._state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_finished": eval_answer._now()}) + "\n",
        encoding="utf-8",
    )
    eval_answer.maybe_due()
    assert started == []
    assert not (tmp_path_log_dir := state_path.parent.parent / "eval_answer").exists()

    state_path.write_text(
        json.dumps({"last_finished": "2020-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(eval_answer, "_BUSY", True)
    eval_answer.maybe_due()
    assert started == []
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_finished"].startswith("2020")

    monkeypatch.setattr(eval_answer, "_BUSY", False)
    eval_answer.maybe_due()
    assert started == []
    stamp = json.loads(state_path.read_text(encoding="utf-8"))["last_finished"]
    assert not stamp.startswith("2020")
    log_path = rt.BACKUP_HISTORY_DB.parent / "eval_answer" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["ok"] is False
    assert record["text"] == "还没有题面，先造题"

    eval_answer.maybe_due()
    assert not (rt.BACKUP_HISTORY_DB.parent / "eval_answer" / "2.json").exists()
    assert tmp_path_log_dir is not None


def test_eval_answer_snapshot_enabled_matches_env_switch(
    monkeypatch: pytest.MonkeyPatch, live_runtime: None
) -> None:
    for key in (
        "AI_MEMORY_EVAL_ANSWER",
        "AI_MEMORY_EVAL_ANSWER_INTERVAL",
        "AI_MEMORY_EVAL_ANSWER_LIMIT",
        "AI_MEMORY_EVAL_ANSWER_TOP_K",
    ):
        monkeypatch.delenv(key, raising=False)
    rt.reload_operator_switches()
    view = eval_answer.snapshot()
    assert view["enabled"] is False
    assert view["interval"] == 86400
    assert view["limit"] == 30
    assert view["top_k"] == 5

    monkeypatch.setenv("AI_MEMORY_EVAL_ANSWER", "true")
    monkeypatch.setenv("AI_MEMORY_EVAL_ANSWER_INTERVAL", "7200")
    monkeypatch.setenv("AI_MEMORY_EVAL_ANSWER_LIMIT", "7")
    monkeypatch.setenv("AI_MEMORY_EVAL_ANSWER_TOP_K", "3")
    rt.reload_operator_switches()
    view = eval_answer.snapshot()
    assert view["enabled"] is True
    assert view["interval"] == 7200
    assert view["limit"] == 7
    assert view["top_k"] == 3


def test_record_result_reports_retrieval_misses_from_queries_and_retrieved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import schedule_state

    rows: list[tuple[str, str, bool, dict[str, Any]]] = []

    def record(job: str, text: str, *, ok: bool = True, stats: Any = None, **kwargs: Any) -> None:
        rows.append((job, text, ok, dict(stats or {})))

    monkeypatch.setattr(schedule_state, "record", record)
    eval_answer._record_result(
        {
            "ok": True,
            "summary": {
                "queries": 30,
                "retrieved": 24,
                "correct": 25,
                "partial": 1,
                "wrong": 1,
                "model": "m",
            },
        }
    )

    assert rows[0][0] == "eval_answer"
    assert "未命中 6" in rows[0][1]
    assert rows[0][3]["retrieval_misses"] == 6
    assert rows[0][3]["retrieved"] == 24


def test_diagnostics_page_contract_for_answer_panel() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")

    assert "{ value: 'answer', label: '答案评测' }" in page
    for label in ("题数", "正确", "部分", "错误", "检索未命中", "答案准确率"):
        assert f"<span>{label}</span>" in page
    assert "逐题结果" in page
    assert 'title="诊断"' in page or "诊断" in page
    assert "disabled={busy || view.running}" in page
    assert "usePoll(view?.running, refresh)" in page
    assert "window.setInterval(refresh, 5000)" in page
    assert "loadEvalAnswer(token, controller.signal)" in page
    assert "startEvalAnswer(token)" in page
    assert "报告落在 data/ 目录，不改变召回标尺。" in page
    assert "memory_add" not in page
    assert "addMemory" not in page
    assert "writeMemory" not in page
