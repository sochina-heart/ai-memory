"""评测对齐、检索开关记录、回归门禁与四个评测入口接入。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import app.ai_memory_search as search_mod
from app import ai_memory_runtime as rt
from app import (
    brief_compress,
    brief_eval,
    conflict_review,
    eval_answer,
    eval_recall,
    eval_regression,
    graphiti_memory,
    health_report,
    metrics,
    onnx_status,
    onnx_support,
    query_rewrite,
    rewrite_eval,
    schedule_state,
    small_llm,
)
from tests.fakes import FakeLLM


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(tmp_path / "eval"))
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(rewrite_eval, "_BUSY", False)
    monkeypatch.setattr(rewrite_eval, "_THREAD", None)
    monkeypatch.setattr(
        rewrite_eval, "_LAST", {"running": False, "error": "", "report": "", "meta": {}}
    )
    monkeypatch.setattr(eval_recall, "_CLI", None)
    monkeypatch.setattr(eval_recall, "_BUSY", False)
    monkeypatch.setattr(eval_recall, "_THREAD", None)
    monkeypatch.setattr(metrics, "_eval_regressions", {})
    monkeypatch.setattr(metrics, "_alerter", None)
    monkeypatch.setattr(metrics, "_llm_requests", {})
    monkeypatch.setattr(metrics, "_llm_duration", {})
    monkeypatch.setattr(metrics, "_llm_tokens", {})
    monkeypatch.setattr(metrics, "_llm_fallbacks", {})
    monkeypatch.setattr(small_llm, "_PROVIDER", None)
    monkeypatch.setattr(small_llm, "_RUNNER", onnx_support.BoundedRunner("eval test"))
    monkeypatch.setattr(rt, "SMALL_LLM", False)
    yield
    thread = rewrite_eval._THREAD
    if thread is not None:
        thread.join(10.0)


def _question_file(items: int = 1, abstain: int = 0) -> Path:
    path = eval_recall.questions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "items": [{"id": f"m{i}", "question": f"q{i}", "project": "p"} for i in range(items)],
        "abstain": [f"a{i}" for i in range(abstain)],
    }
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return path


def _ok_payload(ids: list[str]) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "hybrid",
        "count": len(ids),
        "results": [{"id": item, "rrf_score": 1.0, "memory": item} for item in ids],
    }


def _baseline_payload(*, empty: bool = False, **extra: Any) -> dict[str, Any]:
    if empty:
        body: dict[str, Any] = {"ok": True, "mode": "hybrid", "count": 0, "results": []}
    else:
        body = _ok_payload(["m0"])
    body.update(extra)
    return body


_TEST_SWITCHES = {
    "query_rewrite": False,
    "query_rewrite_mode": "rewrite",
    "onnx_rerank": True,
    "rerank_provider": "dashscope",
}


def _switched(report: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    copy = dict(report)
    meta = dict(copy.get("meta") or {})
    meta.update({**_TEST_SWITCHES, **overrides})
    copy["meta"] = meta
    return copy


def _strategy(
    mode: str = "rewrite",
    *,
    baseline: dict[str, Any] | None = None,
    baseline_ids: list[str] | None = None,
) -> tuple[list[str], float, bool, str]:
    return rewrite_eval._strategy_ids(
        "q0",
        "p",
        mode=mode,
        top_k=5,
        count=1,
        timeout_ms=1000,
        baseline_ids=list(baseline_ids if baseline_ids is not None else ["m0"]),
        baseline_payload=baseline if baseline is not None else _baseline_payload(),
        baseline_ms=1.0,
    )


def test_non_triggered_baseline_skips_rewrite_and_keeps_baseline_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rewrite should not be called")

    monkeypatch.setattr(query_rewrite, "rewrite_queries", explode)
    ids, elapsed, applied, status = _strategy("rewrite")
    assert ids == ["m0"] and applied is False and status == "skipped"
    assert elapsed == 1.0

    dense_outage = _baseline_payload(empty=True, note="dense_unavailable")
    assert _strategy("rewrite", baseline=dense_outage)[3] == "skipped"


@pytest.mark.parametrize(
    "baseline",
    [
        _baseline_payload(empty=True),
        _baseline_payload(note="no_relevant_match"),
        {"ok": True, "mode": "hybrid", "count": 1, "results": [{"id": "m0", "rrf_score": 0.2}]},
        {"ok": True, "mode": "semantic", "count": 1, "results": [{"id": "m0", "score": 0.1}]},
    ],
)
def test_triggered_baseline_runs_rewrite_and_uses_rewritten_result(
    baseline: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "GAP_RRF_MIN", 0.5)
    monkeypatch.setattr(rt, "GAP_COSINE_MIN", 0.35)

    def fake_rewrite(query: str, *, mode: str = "rewrite", **kwargs: Any) -> Any:
        assert query == "q0" and mode == "rewrite"
        return query_rewrite.RewriteResult(mode, ("alt",), 1.0)

    def fake_search(query: str, project: str | None, top_k: int) -> tuple[dict[str, Any], float]:
        assert query == "alt" and project == "p" and top_k == 5
        return _ok_payload(["alt-hit"]), 2.0

    monkeypatch.setattr(query_rewrite, "rewrite_queries", fake_rewrite)
    monkeypatch.setattr(rewrite_eval, "_search", fake_search)
    ids, _elapsed, applied, status = _strategy("rewrite", baseline=baseline_or(baseline))
    assert ids == ["alt-hit"] and applied is True and status == "applied"


def baseline_or(baseline: dict[str, Any]) -> dict[str, Any]:
    return baseline


@pytest.mark.parametrize("mode", ["rewrite", "hyde"])
@pytest.mark.parametrize(
    "outcome",
    ["unavailable", "empty", "failed", "timeout"],
)
def test_rewrite_and_hyde_fall_back_to_baseline_on_empty_or_failed_rewrite(
    mode: str, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_rewrite(query: str, *, mode: str = "rewrite", **kwargs: Any) -> Any:
        if outcome == "unavailable":
            return None
        return query_rewrite.RewriteResult(mode, ("alt",), 1.0)

    def fake_search(query: str, *args: Any, **kwargs: Any) -> tuple[dict[str, Any], float]:
        if outcome == "empty":
            return {"ok": True, "results": []}, 1.0
        if outcome == "failed":
            return {"ok": False, "results": []}, 1.0
        if outcome == "timeout":
            raise TimeoutError("rewrite timeout")
        return _ok_payload(["alt"]), 1.0

    monkeypatch.setattr(query_rewrite, "rewrite_queries", fake_rewrite)
    if outcome == "timeout":
        monkeypatch.setattr(
            search_mod,
            "memory_search",
            lambda query, **kwargs: (_ for _ in ()).throw(TimeoutError("search timeout")),
        )
    else:
        monkeypatch.setattr(rewrite_eval, "_search", fake_search)
    ids, _elapsed, applied, status = _strategy(mode, baseline=_baseline_payload(empty=True))
    assert ids == ["m0"]
    assert applied is False and status == "fallback"


def test_multi_merges_successful_candidates_with_rrf_and_falls_back_when_all_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda query, *, mode="rewrite", **kwargs: query_rewrite.RewriteResult(
            "multi", ("alt1", "alt2"), 1.0
        ),
    )
    mapping = {
        "q0": {"ok": True, "results": []},
        "alt1": _ok_payload(["a", "b"]),
        "alt2": _ok_payload(["b", "c"]),
        "alt3": {"ok": False, "results": []},
    }

    def fake_search(query: str, *args: Any, **kwargs: Any) -> tuple[dict[str, Any], float]:
        return mapping[query], 1.0

    monkeypatch.setattr(rewrite_eval, "_search", fake_search)
    ids, _elapsed, applied, status = _strategy("multi", baseline=_baseline_payload(empty=True))
    assert status == "applied" and applied is True
    # Deterministic RRF ordering: shared hit b first, then a/c.
    assert ids[:2] == ["b", "a"]

    # One failed candidate still keeps the successful candidates.
    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda query, *, mode="rewrite", **kwargs: query_rewrite.RewriteResult(
            "multi", ("alt3", "alt2"), 1.0
        ),
    )
    ids2, _elapsed2, applied2, status2 = _strategy("multi", baseline=_baseline_payload(empty=True))
    assert (ids2, applied2, status2) == (["b", "c"], True, "applied")

    # All candidates empty or failed: return the original baseline page.
    mapping["alt2"] = {"ok": False, "results": []}
    ids3, _e3, applied3, status3 = _strategy("multi", baseline=_baseline_payload(empty=True))
    assert ids3 == ["m0"] and applied3 is False and status3 == "fallback"


def test_multi_truncates_to_top_k(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda query, *, mode="rewrite", **kwargs: query_rewrite.RewriteResult(
            "multi", ("alt1",), 1.0
        ),
    )
    monkeypatch.setattr(
        rewrite_eval,
        "_search",
        lambda query, *args, **kwargs: (
            {"ok": True, "results": [{"id": f"{query}-{i}"} for i in range(6)]},
            1.0,
        ),
    )
    ids, _e, applied, status = rewrite_eval._strategy_ids(
        "q",
        None,
        mode="multi",
        top_k=3,
        count=1,
        timeout_ms=1000,
        baseline_ids=[],
        baseline_payload=_baseline_payload(empty=True),
        baseline_ms=1.0,
    )
    assert len(ids) == 3 and applied is True and status == "applied"


def test_rewrite_eval_report_meta_records_live_switches_and_restores_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _question_file(1, 0)
    seen_flags: list[bool] = []

    def fake_search(query: str, **kwargs: Any) -> dict[str, Any]:
        seen_flags.append(bool(rt.QUERY_REWRITE))
        return _ok_payload(["m0"])

    monkeypatch.setattr(search_mod, "memory_search", fake_search)
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(rt, "QUERY_REWRITE_MODE", "hyde")
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "dashscope")
    result = rewrite_eval.run(modes=["rewrite"], limit=1)
    assert result["ok"] is True
    assert seen_flags and all(flag is False for flag in seen_flags)
    assert rt.QUERY_REWRITE is True
    meta = result["meta"]
    assert meta["query_rewrite"] is True
    assert meta["query_rewrite_mode"] == "hyde"
    assert meta["onnx_rerank"] is True
    assert meta["rerank_provider"] == "dashscope"
    saved = json.loads((rewrite_eval.directory() / "latest.json").read_text(encoding="utf-8"))[
        "meta"
    ]
    for key in ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider"):
        assert saved[key] == meta[key]
    assert rewrite_eval.snapshot()["meta"]["query_rewrite_mode"] == "hyde"


def test_limit_truncation_and_full_limit_keep_all_questions_and_abstain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _question_file(3, 12)
    monkeypatch.setattr(search_mod, "memory_search", lambda query, **kwargs: _ok_payload(["m0"]))
    partial = rewrite_eval.run(modes=["rewrite"], limit=2)
    assert partial["ok"] is True
    assert len(partial["results"]) == 2
    assert partial["summary"]["modes"]["rewrite"]["abstain_queries"] == 5

    whole = rewrite_eval.run(modes=["rewrite"], limit=200)
    assert whole["ok"] is True
    assert len(whole["results"]) == 3
    assert whole["summary"]["modes"]["rewrite"]["abstain_queries"] == 12
    assert rt.REWRITE_EVAL_LIMIT == 200


def test_report_keys_and_meta_switches_for_recall_answer_and_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider"):
        assert key in eval_recall._REPORT_KEYS
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(rt, "QUERY_REWRITE_MODE", "rewrite")
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "moark")

    # scripts/eval-recall.py writes the same switch fields at the top level.
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "eval-recall.py"
    spec = importlib.util.spec_from_file_location("eval_recall_script", script_path)
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    questions = _question_file(1, 1)
    report_path = questions.parent / "recall-report.json"
    monkeypatch.setattr(
        rt, "QDRANT_CLIENT", SimpleNamespace(count=lambda **kw: SimpleNamespace(count=3))
    )
    monkeypatch.setattr(
        search_mod,
        "memory_search",
        lambda query, **kwargs: _ok_payload(["m0"]),
    )
    assert script.run(questions, report_path, 5, "hybrid") == 0
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["query_rewrite"] is True
    assert saved["query_rewrite_mode"] == "rewrite"
    assert saved["onnx_rerank"] is True
    assert saved["rerank_provider"] == "moark"

    # eval_answer report meta records the switches active at run time.
    monkeypatch.setattr(eval_answer, "_health_flags", lambda: {})
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(
        search_mod,
        "memory_search",
        lambda query, **kwargs: _ok_payload(["m0"]),
    )
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"answer": "ok", "citations": ["m0"], "confidence": "high"}),
        json.dumps({"verdict": "correct", "reason": "ok"}),
    ]
    _question_file(1, 0)
    result = eval_answer.run(llm=llm)
    assert result["ok"] is True
    for key in ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider"):
        assert result["meta"][key] == getattr(
            rt,
            {
                "query_rewrite": "QUERY_REWRITE",
                "query_rewrite_mode": "QUERY_REWRITE_MODE",
                "onnx_rerank": "ONNX_RERANK",
                "rerank_provider": "RERANK_PROVIDER",
            }[key],
        )
    latest = json.loads(eval_answer.latest_path().read_text(encoding="utf-8"))
    assert {
        k: latest["meta"][k]
        for k in ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider")
    } == {
        k: result["meta"][k]
        for k in ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider")
    }


def test_regression_gate_without_reference_does_not_compare_or_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class Capture:
        def submit(self, name: str, **fields: Any) -> None:
            calls.append((name, fields))

    monkeypatch.setattr(metrics, "_alerter", Capture())
    current = _switched({"meta": {"ran_at": "now"}, "summary": {"recall_at_5": 0.1, "top1": 0.1}})
    result = eval_regression.check("eval_recall", current, {})
    assert result["ok"] is True
    assert result["compared"] is False and result["issues"] == []
    assert result["skip_reason"] == "no_reference"
    assert calls == []
    state = json.loads(eval_regression.state_path().read_text(encoding="utf-8"))
    assert state["kinds"]["eval_recall"]["compared"] is False

    # Saved baselines or explicit previous reports provide the reference.
    eval_regression.baselines_path().parent.mkdir(parents=True, exist_ok=True)
    eval_regression.baselines_path().write_text(
        json.dumps(
            {
                "eval_recall": _switched(
                    {
                        "meta": {"ran_at": "base"},
                        "summary": {"recall_at_5": 0.9, "top1": 0.9},
                    }
                )
            }
        ),
        encoding="utf-8",
    )
    compared = eval_regression.check("eval_recall", current)
    assert compared["ok"] is True and compared["compared"] is True
    assert compared["reference_ran_at"] == "base"
    assert compared["issues"]
    assert calls and calls[0][0] == "eval_regression:eval_recall"


def test_thresholds_issue_kinds_and_metrics_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AI_MEMORY_EVAL_GUARD_SCORE_DROP",
        "AI_MEMORY_EVAL_GUARD_LATENCY_RATIO",
        "AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS",
        "AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA",
    ):
        monkeypatch.delenv(name, raising=False)
    assert eval_regression.thresholds() == {
        "score_drop": 0.05,
        "latency_ratio": 1.5,
        "latency_delta_ms": 100.0,
        "abstain_delta": 0.10,
    }
    monkeypatch.setenv("AI_MEMORY_EVAL_GUARD_SCORE_DROP", "0.2")
    monkeypatch.setenv("AI_MEMORY_EVAL_GUARD_LATENCY_RATIO", "2.0")
    monkeypatch.setenv("AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS", "50")
    monkeypatch.setenv("AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA", "0.05")
    assert eval_regression.thresholds() == {
        "score_drop": 0.2,
        "latency_ratio": 2.0,
        "latency_delta_ms": 50.0,
        "abstain_delta": 0.05,
    }
    for name in (
        "AI_MEMORY_EVAL_GUARD_SCORE_DROP",
        "AI_MEMORY_EVAL_GUARD_LATENCY_RATIO",
        "AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS",
        "AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA",
    ):
        monkeypatch.delenv(name, raising=False)

    class Capture:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def submit(self, name: str, **fields: Any) -> None:
            self.calls.append((name, fields))

    capture = Capture()
    monkeypatch.setattr(metrics, "_alerter", capture)
    previous = {
        "meta": {"ran_at": "prev"},
        "summary": {
            "recall_at_5": 0.9,
            "top1": 0.8,
            "median_ms": 100.0,
            "p99_ms": 200.0,
            "abstain_queries": 10,
            "abstain_empty": 5,
        },
    }
    current = {
        "meta": {"ran_at": "cur"},
        "summary": {
            "recall_at_5": 0.8,
            "top1": 0.8,
            "median_ms": 260.0,
            "p99_ms": 260.0,
            "abstain_queries": 10,
            "abstain_empty": 1,
        },
    }
    previous = _switched(previous)
    current = _switched(current)
    record = eval_regression.check("eval_recall", current, previous)
    issues = record["issues"]
    kinds = {(item["kind"], item["metric"]) for item in issues}
    assert ("score_regression", "recall_at_5") in kinds
    assert ("latency_regression", "median_ms") in kinds
    assert ("abstain_returned", "returned_ratio") in kinds
    assert not any(metric == "p99_ms" for _kind, metric in kinds)
    assert not any(metric == "top1" for _kind, metric in kinds)
    score = next(item for item in issues if item["metric"] == "recall_at_5")
    assert score["previous"] == 0.9 and score["current"] == 0.8 and score["delta"] == -0.1

    assert capture.calls
    name, fields = capture.calls[0]
    assert name == "eval_regression:eval_recall"
    assert fields["evaluation"] == "eval_recall"
    assert fields["count"] == len(issues)
    assert fields["severity"] == "warning"
    allowed = {"kind", "metric", "previous", "current", "delta", "threshold"}
    assert all(set(item) <= allowed for item in fields["issues"])
    assert 'ai_memory_eval_regressions_total{eval="eval_recall"} 1' in metrics.render()

    brief_prev = {
        "meta": {"ran_at": "prev"},
        "summary": {
            "key_retention": 0.9,
            "compression_ratio": 0.8,
            "elapsed_ms": 10.0,
            "fallback": False,
            "core_unchanged": True,
        },
    }
    brief_cur = {
        "meta": {"ran_at": "cur"},
        "summary": {
            "key_retention": 0.7,
            "compression_ratio": 0.9,
            "elapsed_ms": 10.0,
            "fallback": True,
            "core_unchanged": False,
        },
    }
    brief = eval_regression.check("brief_eval", brief_cur, brief_prev)
    assert {(item["kind"], item["metric"]) for item in brief["issues"]} >= {
        ("score_regression", "key_retention"),
        ("score_regression", "compression_ratio"),
        ("fallback_regression", "fallback"),
        ("core_changed", "core_unchanged"),
    }


def test_answer_latency_uses_results_average_and_guards_idle_check() -> None:
    prev = {
        "meta": {"ran_at": "p"},
        "summary": {"accuracy": 0.5, "retrieval_recall": 0.5, "citation_accuracy": 0.5},
        "results": [{"search_ms": 100.0}],
    }
    cur = {
        "meta": {"ran_at": "c"},
        "summary": {"accuracy": 0.5, "retrieval_recall": 0.5, "citation_accuracy": 0.5},
        "results": [{"search_ms": 250.0}],
    }
    issues = eval_regression._compare("eval_answer", cur, prev)
    assert [(item["kind"], item["metric"]) for item in issues] == [
        ("latency_regression", "search_ms_avg")
    ]
    # Below ratio/delta thresholds produces no issue.
    near = {
        "meta": {"ran_at": "c"},
        "summary": {"accuracy": 0.5, "retrieval_recall": 0.5, "citation_accuracy": 0.5},
        "results": [{"search_ms": 120.0}],
    }
    assert eval_regression._compare("eval_answer", near, prev) == []


def test_health_report_exposes_eval_guard_summary_and_issues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eval_regression.check(
        "eval_recall",
        _switched(
            {
                "meta": {"ran_at": "cur"},
                "summary": {
                    "recall_at_5": 0.7,
                    "top1": 0.5,
                    "median_ms": 10,
                    "p99_ms": 20,
                    "abstain_queries": 10,
                    "abstain_empty": 4,
                },
            }
        ),
        _switched(
            {
                "meta": {"ran_at": "prev"},
                "summary": {
                    "recall_at_5": 0.9,
                    "top1": 0.5,
                    "median_ms": 10,
                    "p99_ms": 20,
                    "abstain_queries": 10,
                    "abstain_empty": 4,
                },
            }
        ),
    )
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    monkeypatch.setattr(graphiti_memory, "enabled", lambda: False)
    monkeypatch.setattr(conflict_review, "health_summary", lambda: {"enabled": False})
    monkeypatch.setattr(onnx_status, "health_payload", lambda: {"enabled": False})
    monkeypatch.setattr(small_llm, "status", lambda: {"enabled": False})
    report = health_report.build()
    guard = report["eval_guard"]
    assert guard["ok"] is True
    assert guard["issue_count"] >= 1
    assert guard["kinds"]["eval_recall"]["compared"] is True
    assert guard["issues"][0]["eval"] == "eval_recall"
    assert guard["issues"][0]["kind"] == "score_regression"


def test_four_evaluation_entries_call_guard_and_swallow_guard_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def broken_check(kind: str, current: dict[str, Any], previous: Any = None) -> dict[str, Any]:
        calls.append(kind)
        raise RuntimeError("guard down")

    monkeypatch.setattr(eval_regression, "check", broken_check)

    # rewrite_eval
    _question_file(1, 0)
    monkeypatch.setattr(search_mod, "memory_search", lambda q, **k: _ok_payload(["m0"]))
    rewrite = rewrite_eval.run(modes=["rewrite"], limit=1)
    assert rewrite["ok"] is True

    # eval_recall._run_score
    class Recalls:
        def run(self, questions: Path, report: Path, top_k: int, mode: str) -> int:
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                json.dumps(
                    {
                        "ran_at": "2026-12-21T00:00:00+08:00",
                        "recall_at_5": 1.0,
                        "top1": 1.0,
                        "misses": 0,
                        "queries": 1,
                        "p99_ms": 10.0,
                    }
                ),
                encoding="utf-8",
            )
            return 0

    from app import eval_archive, eval_feedback

    monkeypatch.setattr(eval_recall, "_CLI", Recalls())
    monkeypatch.setattr(eval_archive, "archive_run", lambda: None)
    monkeypatch.setattr(eval_feedback, "score", lambda: {})
    eval_recall._run_score()
    rows = schedule_state.snapshot()["eval_recall"]
    assert rows and rows[0]["ok"] is True

    # eval_answer
    monkeypatch.setattr(eval_answer, "_health_flags", lambda: {})
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    llm = FakeLLM()
    llm.responses = [
        json.dumps({"answer": "ok", "citations": ["m0"], "confidence": "high"}),
        json.dumps({"verdict": "correct", "reason": "ok"}),
    ]
    _question_file(1, 0)
    answer = eval_answer.run(llm=llm)
    assert answer["ok"] is True

    # brief_eval
    monkeypatch.setattr(brief_compress, "_RUNNER", onnx_support.BoundedRunner("brief test"))
    brief_compress.clear_cache()
    monkeypatch.setattr(
        search_mod,
        "_memory_brief_body",
        lambda **kwargs: (
            {
                "ok": True,
                "memories": [
                    {"id": "m1", "category": "fact", "memory": "port 6333 path /srv/data/foo"}
                ],
                "core": [{"id": "c1", "memory": "core stays"}],
            },
            "memory_brief",
        ),
    )
    monkeypatch.setattr(
        rt,
        "_llm_summary",
        lambda prompt, **kwargs: json.dumps({"items": [{"id": "m1", "summary": "port 6333"}]}),
    )
    brief = brief_eval.run(limit=1, report_path=Path(rt.ROOT) / "brief.json")
    assert brief["ok"] is True

    assert calls == ["rewrite_eval", "eval_recall", "eval_answer", "brief_eval"]


def test_all_four_eval_kinds_compare_previous_or_saved_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        "eval_recall": (
            {
                "meta": {"ran_at": "p"},
                "summary": {
                    "recall_at_5": 0.9,
                    "top1": 0.8,
                    "median_ms": 10,
                    "p99_ms": 20,
                    "abstain_queries": 10,
                    "abstain_empty": 2,
                },
            },
            {
                "meta": {"ran_at": "c"},
                "summary": {
                    "recall_at_5": 0.9,
                    "top1": 0.8,
                    "median_ms": 10,
                    "p99_ms": 20,
                    "abstain_queries": 10,
                    "abstain_empty": 2,
                },
            },
        ),
        "eval_answer": (
            {
                "meta": {"ran_at": "p"},
                "summary": {"accuracy": 0.5, "retrieval_recall": 0.5, "citation_accuracy": 0.5},
                "results": [{"search_ms": 10.0}],
            },
            {
                "meta": {"ran_at": "c"},
                "summary": {"accuracy": 0.5, "retrieval_recall": 0.5, "citation_accuracy": 0.5},
                "results": [{"search_ms": 10.0}],
            },
        ),
        "rewrite_eval": (
            {
                "meta": {"ran_at": "p"},
                "summary": {
                    "baseline": {
                        "recall_at_5": 0.8,
                        "top1": 0.6,
                        "latency_p50_ms": 10,
                        "latency_p95_ms": 20,
                    },
                    "modes": {
                        "rewrite": {
                            "recall_at_5": 0.7,
                            "top1": 0.6,
                            "latency_p50_ms": 10,
                            "latency_p95_ms": 20,
                            "abstain_queries": 10,
                            "abstain_returned": 2,
                        }
                    },
                },
            },
            {
                "meta": {"ran_at": "c"},
                "summary": {
                    "baseline": {
                        "recall_at_5": 0.8,
                        "top1": 0.6,
                        "latency_p50_ms": 10,
                        "latency_p95_ms": 20,
                    },
                    "modes": {
                        "rewrite": {
                            "recall_at_5": 0.7,
                            "top1": 0.6,
                            "latency_p50_ms": 10,
                            "latency_p95_ms": 20,
                            "abstain_queries": 10,
                            "abstain_returned": 2,
                        }
                    },
                },
            },
        ),
        "brief_eval": (
            {
                "meta": {"ran_at": "p"},
                "summary": {
                    "key_retention": 0.9,
                    "compression_ratio": 0.8,
                    "elapsed_ms": 10.0,
                    "fallback": False,
                    "core_unchanged": True,
                },
            },
            {
                "meta": {"ran_at": "c"},
                "summary": {
                    "key_retention": 0.9,
                    "compression_ratio": 0.8,
                    "elapsed_ms": 10.0,
                    "fallback": False,
                    "core_unchanged": True,
                },
            },
        ),
    }
    baselines: dict[str, Any] = {}
    for kind, (prev, cur) in pairs.items():
        if kind in {"eval_recall", "eval_answer", "rewrite_eval"}:
            prev, cur = _switched(prev), _switched(cur)
            pairs[kind] = (prev, cur)
        checked = eval_regression.check(kind, cur, prev)
        assert checked["ok"] is True and checked["compared"] is True
        assert checked["compatible"] is True and checked["skip_reason"] == ""
        assert checked["issues"] == []
        baselines[kind] = prev
    eval_regression.baselines_path().parent.mkdir(parents=True, exist_ok=True)
    eval_regression.baselines_path().write_text(
        json.dumps(baselines, ensure_ascii=False), encoding="utf-8"
    )
    for kind, (_prev, cur) in pairs.items():
        via_baseline = eval_regression.check(kind, cur, {})
        assert via_baseline["ok"] is True and via_baseline["compared"] is True
        assert via_baseline["issues"] == []
        assert via_baseline["reference_ran_at"] == "p"


def test_guard_skips_cross_config_and_missing_switch_comparisons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Capture:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def submit(self, name: str, **fields: Any) -> None:
            self.calls.append((name, fields))

    capture = Capture()
    monkeypatch.setattr(metrics, "_alerter", capture)

    def rewrite_report(ran_at: str, p50: float, p95: float, **switches: Any) -> dict[str, Any]:
        report = {
            "meta": {"ran_at": ran_at},
            "summary": {
                "queries": 200,
                "baseline": {
                    "recall_at_5": 0.9,
                    "top1": 0.7,
                    "latency_p50_ms": p50,
                    "latency_p95_ms": p95,
                    "abstain_queries": 30,
                    "abstain_returned": 5,
                },
                "modes": {},
            },
        }
        return _switched(report, **switches)

    old = rewrite_report("2026-12-21T01:40:48+08:00", 134.2, 177.6, onnx_rerank=False)
    current = rewrite_report("2026-12-21T20:37:59+08:00", 516.7, 749.0, onnx_rerank=True)

    # Same scores plus much slower latency would alert if configs were comparable.
    mismatch = eval_regression.check("rewrite_eval", current, old)
    assert mismatch["ok"] is True
    assert mismatch["compared"] is False
    assert mismatch["compatible"] is False
    assert mismatch["skip_reason"] == "config_mismatch"
    assert mismatch["issues"] == []
    assert capture.calls == []
    assert mismatch["reference_ran_at"] == "2026-12-21T01:40:48+08:00"
    assert mismatch["current_switches"]["onnx_rerank"] is True
    assert mismatch["reference_switches"]["onnx_rerank"] is False

    # Old reports without switch metadata cannot be compared with new reports.
    legacy = {"meta": {"ran_at": "legacy"}, "summary": current["summary"]}
    missing = eval_regression.check("rewrite_eval", current, legacy)
    assert missing["compared"] is False
    assert missing["compatible"] is False
    assert missing["skip_reason"] == "config_missing"
    assert missing["issues"] == []
    assert capture.calls == []

    reverse_missing = eval_regression.check("rewrite_eval", legacy, current)
    assert reverse_missing["compared"] is False
    assert reverse_missing["skip_reason"] == "config_missing"

    # Same retrieval switches compare normally, including identical self-comparison.
    same = eval_regression.check(
        "rewrite_eval",
        current,
        rewrite_report("2026-12-21T20:37:59+08:00", 516.7, 749.0, onnx_rerank=True),
    )
    assert same["compared"] is True and same["compatible"] is True
    assert same["issues"] == []
    assert eval_regression._compare("rewrite_eval", current, current) == []

    summary = eval_regression.summary()
    kind = summary["kinds"]["rewrite_eval"]
    assert kind["compatible"] is True and kind["skip_reason"] == ""


def test_guard_reads_flat_recall_switches_and_brief_eval_needs_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Capture:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def submit(self, name: str, **fields: Any) -> None:
            self.calls.append((name, fields))

    capture = Capture()
    monkeypatch.setattr(metrics, "_alerter", capture)
    switches = {
        "query_rewrite": False,
        "query_rewrite_mode": "rewrite",
        "onnx_rerank": True,
        "rerank_provider": "dashscope",
    }
    previous = {
        "ran_at": "prev",
        "recall_at_5": 0.9,
        "top1": 0.8,
        "median_ms": 100.0,
        "p99_ms": 200.0,
        "abstain_queries": 10,
        "abstain_empty": 2,
        **switches,
    }
    current = {**previous, "ran_at": "cur"}
    flat = eval_regression.check("eval_recall", current, previous)
    assert flat["compared"] is True and flat["compatible"] is True
    assert flat["issues"] == []

    changed = {**current, "onnx_rerank": False, "top1": 0.2, "median_ms": 900.0}
    mismatch = eval_regression.check("eval_recall", changed, previous)
    assert mismatch["compared"] is False
    assert mismatch["skip_reason"] == "config_mismatch"
    assert mismatch["issues"] == []
    assert capture.calls == []

    brief_prev = {
        "meta": {"ran_at": "p"},
        "summary": {
            "key_retention": 0.9,
            "compression_ratio": 0.8,
            "elapsed_ms": 10.0,
            "fallback": False,
            "core_unchanged": True,
        },
    }
    brief_cur = {
        "meta": {"ran_at": "c"},
        "summary": {**brief_prev["summary"], "key_retention": 0.7},
    }
    brief = eval_regression.check("brief_eval", brief_cur, brief_prev)
    assert brief["compared"] is True and brief["compatible"] is True
    assert brief["skip_reason"] == ""
    assert brief["issues"]
    assert capture.calls and capture.calls[0][0] == "eval_regression:brief_eval"


def test_guard_skips_mismatched_gold_ruler_and_compares_checked_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Capture:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def submit(self, name: str, **fields: Any) -> None:
            self.calls.append((name, fields))

    capture = Capture()
    monkeypatch.setattr(metrics, "_alerter", capture)

    def report(ran_at: str, recall: float, *, gold_checked: bool | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "meta": {"ran_at": ran_at},
            "summary": {"recall_at_5": recall, "top1": recall},
        }
        if gold_checked is not None:
            body["gold_checked"] = gold_checked
        return _switched(body)

    unchecked = report("2026-12-22T00:00:00+08:00", 0.9)
    checked = report("2026-12-24T00:00:00+08:00", 0.5, gold_checked=True)
    mismatch = eval_regression.check("eval_recall", checked, unchecked)
    assert mismatch["ok"] is True
    assert mismatch["compared"] is False and mismatch["compatible"] is False
    assert mismatch["skip_reason"] == "ruler_mismatch"
    assert mismatch["issues"] == []
    assert capture.calls == []

    checked_old = report("2026-12-22T00:00:00+08:00", 0.9, gold_checked=True)
    compared = eval_regression.check("eval_recall", checked, checked_old)
    assert compared["ok"] is True
    assert compared["compared"] is True and compared["compatible"] is True
    assert compared["skip_reason"] == ""
    assert {(item["kind"], item["metric"]) for item in compared["issues"]} == {
        ("score_regression", "recall_at_5"),
        ("score_regression", "top1"),
    }
    assert capture.calls and capture.calls[0][0] == "eval_regression:eval_recall"

    summary_report = {
        "meta": {"ran_at": "2026-12-24T01:00:00+08:00"},
        "summary": {"recall_at_5": 0.9, "top1": 0.9, "gold_checked": True},
    }
    via_summary = eval_regression.check("eval_recall", _switched(summary_report), checked_old)
    assert via_summary["compared"] is True and via_summary["issues"] == []
