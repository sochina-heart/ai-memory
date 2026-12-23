"""查询改写评测：共享 runner、报告、页面接口、定时任务与前端契约。"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search_mod
from app import (
    dashboard,
    eval_recall,
    query_rewrite,
    rewrite_eval,
    schedule_plan,
    schedule_state,
    scheduler,
)
from app.activity import ActivityLog


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(tmp_path))
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(rewrite_eval, "_BUSY", False)
    monkeypatch.setattr(rewrite_eval, "_THREAD", None)
    monkeypatch.setattr(
        rewrite_eval, "_LAST", {"running": False, "error": "", "report": "", "meta": {}}
    )
    yield
    thread = rewrite_eval._THREAD
    if thread is not None:
        thread.join(10)
    rewrite_eval._BUSY = False
    rewrite_eval._LAST = {"running": False, "error": "", "report": "", "meta": {}}


def _questions(items: int = 1, abstain: int = 0, *, question: str = "q") -> Path:
    path = eval_recall.questions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "items": [
            {"id": f"m{i}", "question": f"{question}{i}", "project": "p"} for i in range(items)
        ],
        "abstain": [f"a{i}" for i in range(abstain)],
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _stub_search(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]) -> list[str]:
    calls: list[str] = []

    def fake(query: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(query)
        ids = mapping.get(query, [])
        return {"ok": True, "results": [{"id": item, "memory": item} for item in ids]}

    monkeypatch.setattr(search_mod, "memory_search", fake)
    return calls


def _stub_rewrite(monkeypatch: pytest.MonkeyPatch, by_mode: dict[str, Any] | None = None) -> None:
    def fake(query: str, *, mode: str = "rewrite", **kwargs: Any) -> Any:
        if by_mode is not None:
            value = by_mode.get(mode)
            if isinstance(value, Exception):
                raise value
            return value
        queries = ("alt",) if mode != "multi" else ("alt1", "alt2")
        return query_rewrite.RewriteResult(mode, queries, 1.0)

    monkeypatch.setattr(query_rewrite, "rewrite_queries", fake)


def test_run_missing_questions_and_full_ablation_forces_product_rewrite_off(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing_calls: list[str] = []
    monkeypatch.setattr(
        search_mod, "memory_search", lambda *a, **k: missing_calls.append("x") or {}
    )
    assert rewrite_eval.run(tmp_path / "none.json") == {"ok": False, "error": "没有可用题面"}
    assert missing_calls == []
    empty = tmp_path / "empty.json"
    empty.write_text(
        json.dumps({"items": [{"id": "", "question": ""}], "abstain": []}), encoding="utf-8"
    )
    assert rewrite_eval.run(empty)["ok"] is False
    assert missing_calls == []

    _questions(2)
    _stub_rewrite(monkeypatch)
    rt.QUERY_REWRITE = True
    seen_flag: list[bool] = []

    def fake(query: str, **kwargs: Any) -> dict[str, Any]:
        seen_flag.append(bool(rt.QUERY_REWRITE))
        if query.startswith("q"):
            index = query[1:]
            return {"ok": True, "results": [{"id": f"m{index}", "memory": "x"}]}
        return {"ok": True, "results": [{"id": "m0", "memory": "x"}]}

    monkeypatch.setattr(search_mod, "memory_search", fake)
    result = rewrite_eval.run(
        eval_recall.questions_path(), modes=["rewrite", "hyde", "multi"], limit=2
    )
    assert rt.QUERY_REWRITE is True
    assert result["ok"] is True
    assert result["meta"]["collection"] == rt.COLLECTION
    assert result["summary"]["queries"] == 2
    assert "baseline" in result["summary"] and set(result["summary"]["modes"]) == {
        "rewrite",
        "hyde",
        "multi",
    }
    assert seen_flag and all(flag is False for flag in seen_flag)
    row = result["results"][0]
    assert row["baseline_rank"] == 1
    assert set(row["modes"]["rewrite"]) == {"ids", "rank", "ms", "rewrite_applied"}
    assert row["modes"]["rewrite"]["rank"] == 1
    assert Path(result["report"]).is_file()
    assert (rewrite_eval.directory() / "latest.json").is_file()
    assert rewrite_eval.snapshot()["has_report"] is True
    assert "elapsed_ms" not in result["results"]


def test_limit_truncates_items_and_caps_abstain_and_filters_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _questions(3, abstain=8)
    _stub_search(monkeypatch, {})
    _stub_rewrite(monkeypatch)
    result = rewrite_eval.run(eval_recall.questions_path(), modes=["hyde"], limit=2)
    assert result["ok"] is True
    assert len(result["results"]) == 2
    assert set(result["summary"]["modes"]) == {"hyde"}
    assert result["summary"]["modes"]["hyde"]["abstain_queries"] == 5
    assert result["summary"]["modes"]["hyde"]["abstain_returned"] == 0


def test_rewrite_fallbacks_negative_delta_and_single_failure_continue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _questions(2)
    _stub_search(monkeypatch, {"q0": ["m0"], "q1": ["m1"]})

    def fake_rewrite(query: str, *, mode: str = "rewrite", **kwargs: Any) -> Any:
        if query == "q0":
            return None
        return query_rewrite.RewriteResult(mode, ("alt",), 1.0)

    monkeypatch.setattr(query_rewrite, "rewrite_queries", fake_rewrite)
    result = rewrite_eval.run(eval_recall.questions_path(), modes=["rewrite"])
    assert result["ok"] is True
    summary = result["summary"]
    assert summary["baseline"]["recall_at_5"] == 1.0
    assert summary["baseline"]["top1"] == 1.0
    mode = summary["modes"]["rewrite"]
    # 改写后检索为空会回退原查询结果（包括命中），所以两条都仍命中。
    assert mode["recall_at_5"] == 1.0 and mode["recall_delta"] == 0.0
    assert mode["top1"] == 1.0 and mode["top1_delta"] == 0.0
    assert mode["rewrite_fallbacks"] == 2 and mode["misses"] == 0
    assert result["results"][0]["modes"]["rewrite"]["rewrite_applied"] is False
    assert result["results"][1]["modes"]["rewrite"]["rank"] == 1
    assert result["results"][1]["modes"]["rewrite"]["rewrite_applied"] is False


def test_worker_writes_state_record_and_maybe_due_without_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _questions(1)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())

    def fake_run(**kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "report": "",
            "meta": {"ran_at": "now"},
            "summary": {
                "queries": 1,
                "baseline": {"top1": 1.0},
                "modes": {"rewrite": {"top1": 1.0}},
            },
            "results": [],
        }

    monkeypatch.setattr(rewrite_eval, "run", fake_run)
    assert rewrite_eval.start()["ok"] is True
    thread = rewrite_eval._THREAD
    assert thread is not None
    thread.join(5)
    assert rewrite_eval._LAST["running"] is False and rewrite_eval._LAST["error"] == ""
    assert rewrite_eval.state_path().is_file()
    assert "last_finished" in json.loads(rewrite_eval.state_path().read_text())
    rows = schedule_state.snapshot()["rewrite_eval"]
    assert rows and rows[0]["ok"] is True and "改写评测" in rows[0]["text"]

    eval_recall.questions_path().unlink()
    rewrite_eval.state_path().unlink()
    monkeypatch.setattr(rt, "REWRITE_EVAL", True)
    rewrite_eval.maybe_due()
    rows = schedule_state.snapshot()["rewrite_eval"]
    assert rows[0]["ok"] is False and "还没有题面" in rows[0]["text"]
    assert json.loads(rewrite_eval.state_path().read_text())["last_finished"]
    assert rewrite_eval.snapshot()["enabled"] is True


def test_dashboard_routes_scheduler_wiring_and_page_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _questions(1)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    started = threading.Event()
    release = threading.Event()

    def slow_run(**kwargs: Any) -> dict[str, Any]:
        started.set()
        release.wait(2)
        return {"ok": True, "report": "", "meta": {}, "summary": {}, "results": []}

    monkeypatch.setattr(rewrite_eval, "run", slow_run)
    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle(
        "POST", "/dashboard/rewrite-eval", {}, {"action": "run"}, journal=journal
    )
    assert status == 200 and payload["ok"] is True
    assert started.wait(1)
    status, conflict = dashboard.handle(
        "POST", "/dashboard/rewrite-eval", {}, {"action": "run"}, journal=journal
    )
    assert status == 409 and conflict["ok"] is False
    release.set()
    rewrite_eval._THREAD.join(5)
    status, view = dashboard.handle("GET", "/dashboard/rewrite-eval", {}, None, journal=journal)
    assert status == 200
    for key in (
        "running",
        "error",
        "report",
        "meta",
        "summary",
        "results",
        "enabled",
        "interval",
        "limit",
        "modes",
        "reports",
        "history",
    ):
        assert key in view
    assert dashboard._rewrite_eval_post({"action": "bogus"})[0] == 400
    assert "rewrite_eval" in scheduler.JOBS
    assert "rewrite_eval" in schedule_state._JOB_KEYS
    assert any(job["key"] == "rewrite_eval" for job in dashboard._SCHEDULE_JOBS)
    assert schedule_plan.stagger_seconds("rewrite_eval") == 10800.0
    monkeypatch.setattr(rewrite_eval, "start", lambda: {"ok": True, "text": "已开始"})
    assert scheduler._rewrite_eval(True).text == "已开始"
    page = (Path(__file__).resolve().parents[1] / "web/src/pages/DiagnosticsPage.tsx").read_text(
        encoding="utf-8"
    )
    for text in (
        "改写评测",
        "消融结果",
        "弃答误返回",
        "回退",
        "p50 / p95",
        "还没有报告。点击「运行改写评测」或运行 scripts/eval-rewrite.py。",
        "view.running ? '评测中…' : '运行改写评测'",
        "usePoll(view?.running",
    ):
        assert text in page
    assert (
        "memory_add"
        not in page[
            page.index("function RewriteEvalPanel") : page.index("function BriefCompressPanel")
        ]
    )
