"""检索参数调优建议：单因子扫描、门禁推荐、应用与回滚、报告与后台任务。"""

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
    eval_recall,
    eval_regression,
    metrics,
    schedule_plan,
    schedule_state,
    scheduler,
    secret_store,
    tuning_suggest,
)
from app import ai_diagnostics as diag
from app import (
    ai_memory_runtime as rt,
)
from app.activity import ActivityLog

ROOT = Path(__file__).resolve().parents[1]
KEY = "wrapping-key-for-tests"


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = tuning_suggest._TASK._thread
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    before_env = {key: os.environ.get(key) for key in tuning_suggest._ENV_KEYS.values()}
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(eval_recall, "directory", lambda: tmp_path / "eval")
    monkeypatch.setattr(eval_recall, "_cli", lambda: _FakeCLI({}))
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    monkeypatch.setattr(tuning_suggest._TASK, "_busy", False)
    monkeypatch.setattr(tuning_suggest._TASK, "_thread", None)
    monkeypatch.setattr(
        tuning_suggest._TASK,
        "_last",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()
    for key, value in before_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _store(tmp_path: Path) -> None:
    (tmp_path / "secrets.key").write_text(KEY + "\n", encoding="utf-8")
    store = secret_store.SecretStore.open(tmp_path / "secrets.sqlite", KEY)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        store.save("retrieval", "default", {}, {}, select=True)
    finally:
        store.close()


def _questions(tmp_path: Path, body: str | None = None) -> Path:
    folder = eval_recall.directory()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "eval-questions.json"
    path.write_text(
        body
        if body is not None
        else json.dumps({"items": [{"question": "q1"}, {"question": "q2"}], "abstain": ["a1"]}),
        encoding="utf-8",
    )
    return path


def _row(
    *,
    recall: float = 0.8,
    top1: float = 0.5,
    p99_ms: float = 10.0,
    abstain_failed: int = 0,
    params: dict[str, Any] | None = None,
    name: str = "candidate",
) -> dict[str, Any]:
    return {
        "name": name,
        "params": dict(params or {}),
        "recall_at_5": recall,
        "top1": top1,
        "misses": 0,
        "median_ms": 5.0,
        "p99_ms": p99_ms,
        "abstain_empty": [],
        "abstain_failed": abstain_failed,
    }


class _FakeCLI:
    """Fake eval-recall script exposing the exact five-argument `_evaluate`."""

    def __init__(self, rows: dict[tuple[tuple[str, Any], ...], dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []
        self.searches: list[str] = []
        self._current: dict[str, Any] = _row()

    def _search(self, query: str, vector: Any, top_k: int, mode: str, params: Any = None) -> None:
        del vector, top_k, mode, params
        self.searches.append(query)

    def _evaluate(
        self,
        items: list[dict[str, Any]],
        abstain: list[str],
        top_k: int,
        mode: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[list[Any], list[float], list[str], list[str]]:
        del items, abstain, top_k, mode
        self.calls.append(dict(params or {}))
        key = tuple(sorted((params or {}).items()))
        self._current = self.rows.get(key, self.rows.get((), _row()))
        return (
            [],
            [5.0, 10.0],
            self._current.get("abstain_empty", []),
            [str(i) for i in range(self._current.get("abstain_failed", 0))],
        )

    def _metrics(
        self, hits: list[Any], latencies: list[float]
    ) -> tuple[list[dict[str, int]], float, float]:
        del hits, latencies
        answered = [{"rank": 1}, {"rank": 0}, {"rank": 0}]
        return answered, self._current["recall_at_5"], self._current["top1"]

    def _percentile(self, latencies: list[float], quantile: float) -> float:
        del latencies
        return float(self._current["p99_ms"]) if quantile >= 0.9 else 5.0


def _install_cli(
    monkeypatch: pytest.MonkeyPatch, rows: dict[tuple[tuple[str, Any], ...], dict[str, Any]]
) -> _FakeCLI:
    cli = _FakeCLI(rows)
    monkeypatch.setattr(eval_recall, "_cli", lambda: cli)
    return cli


def test_current_values_types() -> None:
    values = tuning_suggest._current_values()
    assert set(values) == set(tuning_suggest._ALLOWED_KEYS)
    assert isinstance(values["rrf_k"], int)
    for key in tuning_suggest._ALLOWED_KEYS:
        if key != "rrf_k":
            assert isinstance(values[key], float)


def test_sweep_values_excludes_current_and_orders_by_distance() -> None:
    current = tuning_suggest._current_values()
    dense = tuning_suggest._sweep_values("rrf_w_dense", current)
    assert current["rrf_w_dense"] not in dense
    base = current["rrf_w_dense"]
    distances = [abs(value - base) for value in dense]
    assert distances == sorted(distances)

    abstain = tuning_suggest._sweep_values(
        "abstain_cosine_min", {**current, "abstain_cosine_min": 0.98}
    )
    assert abstain == [1.0, 0.93]
    assert tuning_suggest._sweep_values(
        "abstain_cosine_min", {**current, "abstain_cosine_min": 0.02}
    ) == [0.0, 0.07]
    assert tuning_suggest._sweep_values("unknown", current) == []


def test_candidates_single_factor_interleaved_and_bounded() -> None:
    current = tuning_suggest._current_values()
    candidates = tuning_suggest._candidates(current, 12)
    assert len(candidates) <= 12
    assert len({name for name, _ in candidates}) == len(candidates)
    for name, params in candidates:
        assert len(params) == 1
        key = next(iter(params))
        assert key in tuning_suggest._ALLOWED_KEYS
        assert name == f"{key}={tuning_suggest._fmt(params[key])}"
        assert isinstance(params[key], int if key == "rrf_k" else float)
        per_key = sum(1 for _, other in candidates if next(iter(other)) == key)
        assert per_key <= len(tuning_suggest._sweep_values(key, current))
    assert len({next(iter(params)) for _, params in candidates}) >= 4
    assert tuning_suggest._candidates(current, 1) == candidates[:1]


def test_guard_issues_covers_regression_kinds() -> None:
    baseline = _row(recall=0.9, p99_ms=20.0, abstain_failed=0)
    assert tuning_suggest._guard_issues(_row(recall=0.88, p99_ms=20.0), baseline, 10) == []
    score = tuning_suggest._guard_issues(_row(recall=0.8), baseline, 10)
    assert [item["kind"] for item in score] == ["score_regression"]
    latency = tuning_suggest._guard_issues(_row(recall=0.9, p99_ms=150.0), baseline, 10)
    assert [item["kind"] for item in latency] == ["latency_regression"]
    abstain = tuning_suggest._guard_issues(_row(recall=0.9, abstain_failed=2), baseline, 10)
    assert [item["kind"] for item in abstain] == ["abstain_returned"]
    assert tuning_suggest._guard_issues(_row(recall=0.9, abstain_failed=5), baseline, 0) == []


def test_pick_prefers_best_passing_candidate_and_reports_reason() -> None:
    baseline = _row(recall=0.7, top1=0.5, name="baseline")
    worse, reason = tuning_suggest._pick(baseline, [_row(recall=0.75, top1=0.4)], 0)
    assert worse is None and reason
    tied, reason = tuning_suggest._pick(baseline, [_row(recall=0.7, top1=0.5)], 0)
    assert tied is None and reason

    blocked = _row(recall=0.95, top1=0.9, p99_ms=200.0, name="blocked")
    assert tuning_suggest._guard_issues(blocked, baseline, 10)
    best = _row(recall=0.85, top1=0.8, p99_ms=8.0, name="best")
    alt = _row(recall=0.84, top1=0.8, p99_ms=12.0, name="alt")
    chosen, reason = tuning_suggest._pick(baseline, [blocked, alt, best], 10)
    assert chosen is not None and chosen["name"] == "best" and reason == ""
    assert chosen["issues"] == []
    tied_recall, _ = tuning_suggest._pick(
        baseline, [_row(recall=0.8, top1=0.5)], 0
    )
    assert tied_recall is not None and tied_recall["recall_at_5"] == 0.8


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        ("no_qdrant", "tuning suggest requires Qdrant"),
        ("no_questions", "还没有题面，先造题"),
        ("bad_json", "题面文件无法读取"),
        ("empty_items", "题面文件里没有可用问题"),
        ("bad_cli", "评测脚本不可用"),
    ],
)
def test_run_failure_paths(
    setup: str,
    error: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    world: Any,
) -> None:
    if setup == "no_qdrant":
        monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
        _questions(tmp_path)
    elif setup == "no_questions":
        pass
    elif setup == "bad_json":
        _questions(tmp_path, "{broken")
    elif setup == "empty_items":
        _questions(tmp_path, json.dumps({"items": []}))
    else:
        _questions(tmp_path)
        monkeypatch.setattr(eval_recall, "_cli", lambda: (_ for _ in ()).throw(RuntimeError("no")))

    result = tuning_suggest.run()
    assert result == {"ok": False, "error": error}
    assert not tuning_suggest.latest_path().exists()


def test_run_sweeps_baseline_candidates_writes_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 2)
    cli = _install_cli(monkeypatch, {(): _row(recall=0.7, top1=0.5, name="baseline")})
    result = tuning_suggest.run()
    assert result["ok"] is True
    assert cli.searches == ["warmup one", "warmup two"]
    assert cli.calls[0] == {}
    candidates = tuning_suggest._candidates(tuning_suggest._current_values(), 2)
    assert cli.calls[1:] == [params for _, params in candidates]
    assert len(result["candidates"]) == 2
    assert result["meta"]["candidates"] == 2
    assert result["meta"]["questions"] == 2
    assert result["meta"]["abstain_queries"] == 1
    assert result["baseline"]["name"] == "baseline"
    assert result["failures"] == []
    assert "recommendation" in result and "reason" in result and "regressions" in result
    archive = Path(result["report"])
    assert archive.is_file() and archive.parent == tuning_suggest.directory()
    assert json.loads(tuning_suggest.latest_path().read_text(encoding="utf-8"))["candidates"] == (
        result["candidates"]
    )


def test_single_candidate_summary_failure_is_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 2)
    real_summary = tuning_suggest._summary

    def flaky_summary(
        cli: Any, items: Any, abstain: Any, params: Any, *, name: str
    ) -> dict[str, Any]:
        if params:
            raise RuntimeError("candidate boom")
        return real_summary(cli, items, abstain, params, name=name)

    monkeypatch.setattr(tuning_suggest, "_summary", flaky_summary)
    _install_cli(monkeypatch, {(): _row()})
    result = tuning_suggest.run()
    assert result["ok"] is True
    assert result["meta"]["failed"] == 2
    assert len(result["failures"]) == 2
    assert all(item["error"] == "RuntimeError" and item["name"] for item in result["failures"])
    assert result["candidates"] == []


def test_baseline_regression_records_metric(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 1)
    _install_cli(monkeypatch, {(): _row(recall=0.9, p99_ms=10.0)})
    first = tuning_suggest.run()
    assert first["regressions"] == []

    recorded: list[Any] = []
    monkeypatch.setattr(
        metrics, "record_eval_regression", lambda job, issues: recorded.append((job, issues))
    )
    _install_cli(monkeypatch, {(): _row(recall=0.5, p99_ms=10.0)})
    second = tuning_suggest.run()
    assert second["regressions"]
    assert second["regressions"][0]["kind"] == "score_regression"
    assert len(recorded) == 1 and recorded[0][0] == "tuning_suggest"


def test_apply_variant_rejects_baseline_and_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    assert tuning_suggest.apply_variant("")["ok"] is False
    assert tuning_suggest.apply_variant("baseline")["ok"] is False
    assert tuning_suggest.apply_variant("rrf_k=20")["ok"] is False
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 1)
    _install_cli(monkeypatch, {(): _row()})
    tuning_suggest.run()
    assert tuning_suggest.apply_variant("baseline")["ok"] is False


def test_apply_and_revert_persist_profile_and_decisions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 1)
    _install_cli(monkeypatch, {(): _row()})
    tuning_suggest.run()
    _store(tmp_path)
    name, params = tuning_suggest._candidates(tuning_suggest._current_values(), 1)[0]
    key = next(iter(params))
    before = tuning_suggest._current_values()[key]

    assert tuning_suggest.revert_applied()["ok"] is False
    applied = tuning_suggest.apply_variant(name)
    assert applied["ok"] is True, applied
    assert applied["applied"]["name"] == name
    assert applied["applied"]["outcome"] == "applied"
    assert applied["applied"]["previous"][key] == before
    assert tuning_suggest._current_values()[key] == params[key]

    store = secret_store.open_default()
    try:
        rows = store.list_public("retrieval")
        selected = next(row for row in rows if row.get("selected"))
        assert selected["public"][key] == params[key]
    finally:
        store.close()
    decisions = json.loads(tuning_suggest._decisions_path().read_text(encoding="utf-8"))
    assert decisions["applied"]["name"] == name
    assert len(decisions["history"]) == 1

    before_second = tuning_suggest._current_values()[key]
    again = tuning_suggest.apply_variant(name)
    assert again["ok"] is True
    decisions = json.loads(tuning_suggest._decisions_path().read_text(encoding="utf-8"))
    assert len(decisions["history"]) == 2
    assert decisions["applied"]["outcome"] == "applied"

    reverted = tuning_suggest.revert_applied()
    assert reverted["ok"] is True
    assert reverted["reverted"]["outcome"] == "reverted"
    decisions = json.loads(tuning_suggest._decisions_path().read_text(encoding="utf-8"))
    assert decisions["applied"] is None
    assert decisions["history"][-1]["outcome"] == "reverted"
    assert tuning_suggest._current_values()[key] == before_second
    assert tuning_suggest.revert_applied()["ok"] is False


def test_snapshot_report_selection_and_reports_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    _questions(tmp_path)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 1)
    _install_cli(monkeypatch, {(): _row()})
    result = tuning_suggest.run()
    snap = tuning_suggest.snapshot()
    for key in (
        "baseline",
        "recommendation",
        "reason",
        "regressions",
        "applied",
        "candidates",
        "reports",
        "meta",
        "enabled",
        "interval",
        "limit",
        "history",
    ):
        assert key in snap
    assert snap["candidates"] == result["candidates"]
    assert tuning_suggest.reports()[0]["candidates"] == 1
    archive = Path(result["report"])
    assert tuning_suggest.snapshot(archive.name)["selected_report"] == archive.name
    assert tuning_suggest.snapshot("..%2Fsecrets.sqlite")["report_error"] == "没有这份报告"
    assert advisory_task.read_json(archive).get("candidates") == result["candidates"]


def test_runtime_switches_scheduler_and_secret_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env in (
        "AI_MEMORY_TUNING_SUGGEST",
        "AI_MEMORY_TUNING_SUGGEST_INTERVAL",
        "AI_MEMORY_TUNING_SUGGEST_LIMIT",
    ):
        monkeypatch.delenv(env, raising=False)
    assert rt.TUNING_SUGGEST is False
    assert rt.TUNING_SUGGEST_INTERVAL == 86400
    assert rt.TUNING_SUGGEST_LIMIT == 8
    for env in (
        "AI_MEMORY_TUNING_SUGGEST",
        "AI_MEMORY_TUNING_SUGGEST_INTERVAL",
        "AI_MEMORY_TUNING_SUGGEST_LIMIT",
    ):
        assert env in ai_memory_background._RUNTIME_HOT
    monkeypatch.setenv("AI_MEMORY_TUNING_SUGGEST", "true")
    monkeypatch.setenv("AI_MEMORY_TUNING_SUGGEST_INTERVAL", "10")
    monkeypatch.setenv("AI_MEMORY_TUNING_SUGGEST_LIMIT", "999")
    rt.reload_operator_switches()
    assert rt.TUNING_SUGGEST is True
    assert rt.TUNING_SUGGEST_INTERVAL == 3600
    assert rt.TUNING_SUGGEST_LIMIT == 50

    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert {"tuning_suggest", "tuning_suggest_interval", "tuning_suggest_limit"} <= set(fields)
    assert "tuning_suggest" in schedule_plan.PRIORITY
    assert schedule_plan.stagger_seconds("tuning_suggest") == 9600.0
    assert any(
        name == "检索参数调优" and group == "测评" for _, name, group in schedule_state.JOBS
    )

    calls: list[str] = []
    monkeypatch.setattr(tuning_suggest, "start", lambda: calls.append("start") or {"ok": True})
    monkeypatch.setattr(tuning_suggest, "maybe_due", lambda: calls.append("due"))
    monkeypatch.setattr(rt, "TUNING_SUGGEST", True)
    job = scheduler.JOBS["tuning_suggest"]
    assert job.enabled() is True
    job.run(True)
    job.run(False)
    assert calls == ["start", "due"]


def test_dashboard_tuning_suggest_and_schedules_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: Any
) -> None:
    assert dashboard.methods_for("/dashboard/tuning-suggest") == "GET, POST, OPTIONS"
    monkeypatch.setattr(rt, "TUNING_SUGGEST", True)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_INTERVAL", 7200)
    monkeypatch.setattr(rt, "TUNING_SUGGEST_LIMIT", 4)
    status, payload = dashboard.handle(
        "GET", "/dashboard/tuning-suggest", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and payload["ok"] is True
    assert "last" in payload and "candidates" in payload

    calls: list[str] = []
    monkeypatch.setattr(tuning_suggest, "start", lambda: calls.append("run") or {"ok": True})
    status, started = dashboard.handle(
        "POST", "/dashboard/tuning-suggest", {}, {"action": "run"}, journal=_journal(tmp_path)
    )
    assert status == 200 and calls == ["run"]

    status, bad_apply = dashboard.handle(
        "POST", "/dashboard/tuning-suggest", {}, {"action": "apply"}, journal=_journal(tmp_path)
    )
    assert status == 400 and bad_apply["error"] == "name is required"

    _store(tmp_path)
    monkeypatch.setattr(
        tuning_suggest, "apply_variant", lambda name, report=None: {"ok": True, "name": name}
    )
    monkeypatch.setattr(
        tuning_suggest, "revert_applied", lambda: {"ok": True, "reverted": True}
    )
    status, applied = dashboard.handle(
        "POST",
        "/dashboard/tuning-suggest",
        {},
        {"action": "apply", "name": "rrf_k=20"},
        journal=_journal(tmp_path),
    )
    assert status == 200 and applied["decided"]["name"] == "rrf_k=20"
    assert "snapshot" not in applied["decided"]
    status, reverted = dashboard.handle(
        "POST",
        "/dashboard/tuning-suggest",
        {},
        {"action": "revert"},
        journal=_journal(tmp_path),
    )
    assert status == 200 and reverted["decided"]["reverted"] is True
    assert "snapshot" not in reverted["decided"]

    status, bad = dashboard.handle(
        "POST", "/dashboard/tuning-suggest", {}, {"action": "nope"}, journal=_journal(tmp_path)
    )
    assert status == 400
    status, schedules = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    row = next(item for item in schedules["jobs"] if item["key"] == "tuning_suggest")
    assert {field["name"] for field in row["fields"]} == {
        "tuning_suggest_interval",
        "tuning_suggest_limit",
    }
    assert row["switch"] == "tuning_suggest"
    assert row["cadence"] and "running" in row and "next_at" in row


def test_advisory_task_candidates_key_does_not_break_fact_audit(tmp_path: Path) -> None:
    task = advisory_task.AdvisoryTask(
        job="unit_tuning",
        directory_name="unit-tuning",
        report_prefix="unit",
        flag_attr="TUNING_SUGGEST",
        interval_attr="TUNING_SUGGEST_INTERVAL",
        limit_attr="TUNING_SUGGEST_LIMIT",
        run_fn=lambda: {"ok": True},
        record_fn=lambda result: None,
        failure_text="失败",
        started_text="已开始",
        busy_text="进行中",
        items_key="candidates",
    )
    task.write_report({"meta": {"ran_at": advisory_task.now_text()}, "candidates": [{"name": "a"}]})
    assert task.snapshot()["candidates"] == [{"name": "a"}]
    assert task.reports()[0]["candidates"] == 1

    from app import fact_audit

    assert fact_audit._TASK.items_key == "findings"
    assert tuning_suggest._TASK.items_key == "candidates"
    assert eval_regression.thresholds()["score_drop"] == pytest.approx(0.05)
