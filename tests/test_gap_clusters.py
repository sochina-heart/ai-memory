"""检索缺口聚类：缺口取样、模型聚类与回退、接口、定时任务和页面契约。"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import dashboard, gap_clusters, gap_log
from app.activity import ActivityLog
from tests.fakes import FakeLLM

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _record_gap(
    query: str,
    *,
    days_ago: int = 0,
    query_state: str = "stored",
    redacted: bool = False,
    kind: str = "empty",
    mode: str = "hybrid",
) -> int:
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    gap_id = gap_log.record(
        rt.BACKUP_HISTORY_DB,
        gap_log.Gap(
            kind=kind,
            mode=mode,
            top_score=None,
            score_key="rrf_score",
            threshold=1.0,
        ),
        tool="memory_search",
        query=query,
        redacted=redacted,
        scopes=[("global", "global")],
        project=None,
        keep_days=3650,
        query_state=query_state,
        query_len=len(query),
        query_flags="cjk",
        now=moment,
    )
    assert gap_id is not None
    return gap_id


def _join() -> None:
    thread = gap_clusters._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(diag, "directory", lambda name: tmp_path / "data" / name)
    monkeypatch.setattr(gap_clusters, "_BUSY", False)
    monkeypatch.setattr(gap_clusters, "_THREAD", None)
    monkeypatch.setattr(
        gap_clusters,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def test_recent_filters_by_days_query_state_and_limit_newest_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _record_gap("四十天前的问题", days_ago=40)
    four_id = _record_gap("四天前的问题", days_ago=4)
    two_id = _record_gap("两天前的问题", days_ago=2, query_state="redacted", redacted=True)
    today_id = _record_gap("今天的问题", days_ago=0)
    _record_gap("被拒绝的问题", days_ago=0, query_state="rejected", redacted=True)
    _record_gap("", days_ago=0)

    all_rows = gap_log.recent(rt.BACKUP_HISTORY_DB, days=7, limit=10)
    assert [row["id"] for row in all_rows] == [today_id, two_id, four_id]
    assert all_rows[1]["query_state"] == "redacted"
    limited = gap_log.recent(rt.BACKUP_HISTORY_DB, days=7, limit=2)
    assert [row["id"] for row in limited] == [today_id, two_id]
    assert all(row["query"] for row in limited)

    assert gap_log.recent(tmp_path / "missing.sqlite", days=7, limit=10) == []

    def locked(_path: Path) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(gap_log.audit_log, "connect", locked)
    assert gap_log.recent(rt.BACKUP_HISTORY_DB, days=7, limit=10) == []


def test_run_keeps_only_valid_gap_ids_and_reports_counts() -> None:
    ids = [
        _record_gap("查询一", days_ago=3),
        _record_gap("查询二", days_ago=2),
        _record_gap("查询三", days_ago=1),
        _record_gap("查询四", days_ago=0),
    ]
    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {
                "clusters": [
                    {
                        "label": "主题甲",
                        "queries": ["查询一", "查询二"],
                        "gap_ids": [ids[0], ids[1], 999999, "bad", ids[0]],
                        "suggestion": "补充甲类记忆",
                    },
                    {
                        "label": "主题乙",
                        "queries": ["查询三"],
                        "gap_ids": [ids[1], ids[2]],
                        "suggestion": "补充乙类记忆",
                    },
                    {"label": "空簇", "queries": [], "gap_ids": [], "suggestion": "无"},
                ]
            },
            ensure_ascii=False,
        )
    ]

    result = gap_clusters.run(llm=llm)

    assert result["ok"] is True
    assert len(llm.calls) == 1
    meta = result["meta"]
    assert meta["source_count"] == 4
    assert meta["cluster_count"] == 2
    assert meta["unclustered"] == 1
    assert meta["fallback"] is False
    assert meta["error"] == ""
    assert len(meta["input_digest"]) == 32
    clusters = result["clusters"]
    assigned = [gap_id for cluster in clusters for gap_id in cluster["gap_ids"]]
    assert assigned == [ids[0], ids[1], ids[2]]
    assert len(assigned) == len(set(assigned))
    assert clusters[0]["label"] == "主题甲"
    assert clusters[0]["queries"] == ["查询一", "查询二"]
    assert clusters[0]["suggestion"] == "补充甲类记忆"
    assert clusters[0]["count"] == 2
    assert clusters[1]["gap_ids"] == [ids[2]]
    report = Path(result["report"])
    assert report.is_file()
    assert report.parent == gap_clusters.directory()
    assert gap_clusters.latest_path().is_file()
    body = json.loads(gap_clusters.latest_path().read_text(encoding="utf-8"))
    assert body["clusters"] == clusters
    assert body["meta"]["source_count"] == 4
    assert body["meta"]["input_digest"] == meta["input_digest"]
    assert len(body["sources"]) == 4
    assert {source["id"] for source in body["sources"]} == set(ids)
    assert all("query" not in source for source in body["sources"])


class _RaisingLLM:
    def generate_response(self, messages: list[dict[str, str]]) -> str:
        raise RuntimeError("模型不可用")


@pytest.mark.parametrize(
    ("llm_factory", "expected_error"),
    [
        (_RaisingLLM, "RuntimeError"),
        (lambda: _scripted_llm("不是 JSON"), "parse"),
        (
            lambda: _scripted_llm(json.dumps({"clusters": [{"label": "空", "gap_ids": [999999]}]})),
            "parse",
        ),
    ],
)
def test_run_falls_back_to_rule_groups_when_model_fails_or_has_no_cluster(
    llm_factory: Any, expected_error: str
) -> None:
    first = _record_gap("重复查询", days_ago=1)
    second = _record_gap("重复查询", days_ago=2)
    other = _record_gap("另一个查询", days_ago=0)
    llm = llm_factory()

    result = gap_clusters.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["fallback"] is True
    assert result["meta"]["error"] == expected_error
    assert result["meta"]["source_count"] == 3
    by_ids = {frozenset(cluster["gap_ids"]): cluster for cluster in result["clusters"]}
    assert frozenset({first, second}) in by_ids
    assert by_ids[frozenset({first, second})]["count"] == 2
    assert by_ids[frozenset({first, second})]["label"] == "重复查询"
    assert by_ids[frozenset({other})]["count"] == 1


def _scripted_llm(response: str) -> FakeLLM:
    llm = FakeLLM()
    llm.responses = [response]
    return llm


def test_run_filters_noise_queries_before_model_and_reports_empty_error() -> None:
    good = _record_gap("这个项目的部署目录在哪里", days_ago=1)
    _record_gap("soft", days_ago=0)
    _record_gap("You are running as a local coding agent for a workspace", days_ago=0)
    llm = FakeLLM()
    llm.responses = ["", ""]

    result = gap_clusters.run(llm=llm)

    assert result["meta"]["source_count"] == 1
    assert result["meta"]["fallback"] is True
    assert result["meta"]["error"] == "empty"
    assigned = [gap_id for cluster in result["clusters"] for gap_id in cluster["gap_ids"]]
    assert assigned == [good]
    assert len(llm.calls) == 2


def test_repeat_run_same_input_keeps_the_same_input_digest() -> None:
    _record_gap("同一个查询", days_ago=1)
    _record_gap("另一个查询", days_ago=0)

    first = gap_clusters.run(llm=_scripted_llm("bad json"))
    second = gap_clusters.run(llm=_scripted_llm("bad json"))

    assert first["meta"]["input_digest"]
    assert first["meta"]["input_digest"] == second["meta"]["input_digest"]


def test_run_without_gaps_does_not_call_model_and_writes_empty_report() -> None:
    llm = FakeLLM()

    result = gap_clusters.run(llm=llm)

    assert result["ok"] is True
    assert result["meta"]["source_count"] == 0
    assert result["meta"]["cluster_count"] == 0
    assert result["meta"]["unclustered"] == 0
    assert result["meta"]["fallback"] is False
    assert result["clusters"] == []
    assert llm.calls == []
    assert Path(result["report"]).is_file()
    body = json.loads(gap_clusters.latest_path().read_text(encoding="utf-8"))
    assert body["clusters"] == []
    assert body["sources"] == []
    assert body["meta"]["source_count"] == 0


def test_gap_clusters_route_returns_structure_and_maps_run_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_record_gap("缺口一", days_ago=1)]
    gap_clusters.run(
        llm=_scripted_llm(
            json.dumps(
                {
                    "clusters": [
                        {
                            "label": "簇",
                            "queries": ["缺口一"],
                            "gap_ids": ids,
                            "suggestion": "补一条",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        )
    )

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/gap-clusters",
        {},
        None,
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert payload["ok"] is True
    for key in (
        "clusters",
        "sources",
        "meta",
        "running",
        "enabled",
        "interval",
        "days",
        "limit",
        "history",
    ):
        assert key in payload
    assert payload["clusters"][0]["gap_ids"] == ids
    assert payload["meta"]["source_count"] == 1

    monkeypatch.setattr(gap_clusters, "start", lambda: {"ok": True, "text": "缺口聚类已开始"})
    status, started = dashboard.handle(
        "POST",
        "/dashboard/gap-clusters",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 200
    assert started["ok"] is True
    assert started["text"] == "缺口聚类已开始"

    monkeypatch.setattr(gap_clusters, "start", lambda: {"ok": False, "error": "缺口聚类进行中"})
    status, refused = dashboard.handle(
        "POST",
        "/dashboard/gap-clusters",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 409
    assert refused["ok"] is False
    assert refused["error"] == "缺口聚类进行中"


def test_maybe_due_respects_off_interval_and_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER", False)
    started: list[bool] = []
    monkeypatch.setattr(gap_clusters, "start", lambda: started.append(True) or {"ok": True})
    gap_clusters.maybe_due()
    assert started == []

    monkeypatch.setattr(rt, "GAP_CLUSTER", True)
    monkeypatch.setattr(rt, "GAP_CLUSTER_INTERVAL", 3600)
    state_path = gap_clusters._state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_finished": gap_clusters._now()}) + "\n",
        encoding="utf-8",
    )
    gap_clusters.maybe_due()
    assert started == []

    state_path.write_text(
        json.dumps({"last_finished": "2020-01-01T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(gap_clusters, "_BUSY", True)
    gap_clusters.maybe_due()
    assert started == []

    monkeypatch.setattr(gap_clusters, "_BUSY", False)
    gap_clusters.maybe_due()
    assert started == [True]


def test_worker_writes_gap_cluster_log_and_schedules_marks_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_run(*, llm: Any = None) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台聚类"
        return {
            "ok": True,
            "meta": {
                "source_count": 2,
                "cluster_count": 1,
                "unclustered": 0,
                "fallback": False,
                "model": "m",
                "elapsed_ms": 1.5,
            },
            "clusters": [],
            "report": "",
        }

    monkeypatch.setattr(gap_clusters, "run", slow_run)
    try:
        started = gap_clusters.start()
        assert started["ok"] is True
        assert started["text"] == "缺口聚类已开始"
        assert entered.wait(5.0)
        status, payload = dashboard.handle(
            "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
        )
        assert status == 200
        job = next(item for item in payload["jobs"] if item["key"] == "gap_cluster")
        assert job["running"] is True
    finally:
        release.set()
        _join()

    log_path = rt.BACKUP_HISTORY_DB.parent / "gap_cluster" / "1.json"
    assert log_path.is_file()
    record = json.loads(log_path.read_text(encoding="utf-8"))
    assert record["job"] == "gap_cluster"
    assert record["ok"] is True
    assert record["text"] == "缺口 2 条 · 聚成 1 簇"
    assert record["stats"]["source_count"] == 2
    assert record["stats"]["cluster_count"] == 1
    _status, after = dashboard.handle(
        "GET", "/dashboard/schedules", {}, None, journal=_journal(tmp_path)
    )
    job = next(item for item in after["jobs"] if item["key"] == "gap_cluster")
    assert job["running"] is False


def test_diagnostics_page_contract_for_gap_panel() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")

    assert "{ value: 'gaps', label: '缺口聚类' }" in page
    for label in ("取样缺口", "主题簇", "未归类", "回退"):
        assert f"label: '{label}'" in page
    assert "view.meta.fallback === true ? '是' : '否'" in page
    assert "cluster.label" in page
    assert "clusterDetail.gap_ids.join(', ')" in page
    assert "cluster.queries.join(' / ')" in page
    assert "cluster.suggestion" in page
    assert "loadGapClusters(token, controller.signal)" in page
    assert "startGapClusters(token)" in page
    assert "memory_add" not in page
    assert "addMemory" not in page
    assert "写入记忆" not in page
