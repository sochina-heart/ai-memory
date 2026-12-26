"""缺口聚类草稿：人工生成候选、项目继承、去重、审核队列、撤回与接口契约。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_mcp, dashboard, gap_clusters, gap_log, memory_audit, review_queue
from app import ai_memory_runtime as rt
from app.activity import ActivityLog

ROOT = Path(__file__).resolve().parents[1]


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = gap_clusters._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", False)
    monkeypatch.setattr(gap_clusters, "_BUSY", False)
    monkeypatch.setattr(gap_clusters, "_THREAD", None)
    monkeypatch.setattr(
        gap_clusters,
        "_LAST",
        {"running": False, "error": "", "report": "", "meta": {}},
    )
    yield
    _join()


def _write_report(clusters: list[dict[str, Any]], sources: list[dict[str, Any]]) -> None:
    body = {
        "meta": {
            "ran_at": "2026-12-21T10:00:00+08:00",
            "source_count": len(sources),
            "cluster_count": len(clusters),
            "unclustered": 0,
            "fallback": False,
            "error": "",
            "model": "m",
            "elapsed_ms": 1.0,
            "input_digest": "d" * 32,
        },
        "clusters": clusters,
        "sources": sources,
    }
    path = gap_clusters.directory() / "latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def _cluster(
    label: str,
    suggestion: str,
    gap_ids: list[int],
    *,
    queries: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "label": label,
        "queries": queries or [f"查询{label}"],
        "gap_ids": gap_ids,
        "suggestion": suggestion,
        "count": len(gap_ids),
    }


def _source(gap_id: int, project: str | None = None) -> dict[str, Any]:
    return {
        "id": gap_id,
        "created_at": "2026-12-21T00:00:00+00:00",
        "kind": "empty",
        "mode": "hybrid",
        "project": project,
        "query_state": "stored",
    }


def _record_gap(query: str) -> int:
    gap_id = gap_log.record(
        rt.BACKUP_HISTORY_DB,
        gap_log.Gap(
            kind="empty",
            mode="hybrid",
            top_score=None,
            score_key="rrf_score",
            threshold=1.0,
        ),
        tool="memory_search",
        query=query,
        redacted=False,
        scopes=[("global", "global")],
        project=None,
        keep_days=3650,
        query_state="stored",
        query_len=len(query),
        query_flags="cjk",
        now=datetime.now(UTC),
    )
    assert gap_id is not None
    return gap_id


def test_default_off_refuses_draft_without_side_effects(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import secret_store

    fields = {item.name: item for item in secret_store.KINDS["runtime"].public}
    assert fields["gap_cluster_draft"].input == "bool"
    assert fields["gap_cluster_draft"].optional is True
    monkeypatch.setenv("AI_MEMORY_GAP_CLUSTER_DRAFT", "")
    assert rt._env_bool("AI_MEMORY_GAP_CLUSTER_DRAFT", False) is False
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", False)
    _write_report(
        [_cluster("端口", "补充端口映射记忆", [1])],
        [_source(1, "alpha")],
    )
    result = gap_clusters.draft(0)
    assert result == {"ok": False, "error": "缺口聚类草稿未开启"}
    assert world.memory.add_calls == []
    assert world.points == {}
    assert not gap_clusters._drafts_path().exists()
    assert review_queue.pending_count(rt.BACKUP_HISTORY_DB) == 0
    assert memory_audit.listing("srv1")["records"] == []


def test_run_never_generates_drafts_even_when_switch_is_on(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    gap_id = _record_gap("查询缺口")
    _write_report([_cluster("旧簇", "旧建议", [gap_id])], [_source(gap_id, "alpha")])
    gap_clusters._drafts_path().parent.mkdir(parents=True, exist_ok=True)
    gap_clusters._drafts_path().write_text('{"drafts": {}}\n', encoding="utf-8")
    # A fresh run with a model response still writes only the report.
    from tests.fakes import FakeLLM

    llm = FakeLLM()
    llm.responses = [
        json.dumps(
            {
                "clusters": [
                    {
                        "label": "端口",
                        "queries": ["查询缺口"],
                        "gap_ids": [gap_id],
                        "suggestion": "补充端口映射",
                    }
                ]
            },
            ensure_ascii=False,
        )
    ]
    result = gap_clusters.run(llm=llm)
    assert result["ok"] is True
    assert world.memory.add_calls == []
    assert json.loads(gap_clusters._drafts_path().read_text(encoding="utf-8")) == {"drafts": {}}
    assert review_queue.pending_count(rt.BACKUP_HISTORY_DB) == 0


def test_draft_inherits_same_project_and_creates_staged_candidate_and_review_row(
    world: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    _write_report(
        [
            _cluster("端口", "补充端口映射记录", [1, 2]),
            _cluster("混合", "补充混合项目记录", [3, 4]),
        ],
        [_source(1, "alpha"), _source(2, "alpha"), _source(3, "alpha"), _source(4, "beta")],
    )
    result = gap_clusters.draft(0)
    assert result["ok"] is True
    draft = result["draft"]
    memory_id = draft["memory_id"]
    assert draft["cluster_index"] == 0
    assert draft["label"] == "端口"
    assert draft["project"] == "alpha"
    assert draft["status"] == "draft"
    assert draft["created_at"]
    assert draft["review_id"]
    assert memory_id in world.points
    payload = world.points[memory_id]
    assert payload["source"] == "gap_cluster"
    assert payload["kind"] == "fact"
    assert payload["staging"] is True
    assert payload["staging_reason"] == "gap_cluster"
    assert payload["category"] == "fact"
    assert payload["data"] == "补充端口映射记录"
    assert payload["project"] == "alpha" or payload.get("scope") == "project"

    row = review_queue.get(rt.BACKUP_HISTORY_DB, memory_id)
    assert row is not None
    assert row["tool"] == "gap_cluster"
    assert row["status"] == "pending"
    assert row["enters_search"] is True
    assert row["project"] == draft["project"]
    audit = memory_audit.listing(memory_id)["records"]
    assert any(
        rec["action"] == "gap_cluster_draft" and rec["tool"] == "gap_cluster" for rec in audit
    )

    # Staged candidate stays out of default search and brief until accepted.
    searched = ai_memory_mcp.memory_search("补充端口映射记录", limit=5)
    assert memory_id not in [item["id"] for item in searched.get("results") or []]
    brief = ai_memory_mcp.memory_brief(limit=20)
    assert memory_id not in [item["id"] for item in brief.get("memories") or []]

    # Mixed project sources fall back to global scope.
    mixed = gap_clusters.draft(1)
    assert mixed["ok"] is True
    assert mixed["draft"]["project"] == ""
    mixed_payload = world.points[mixed["draft"]["memory_id"]]
    assert mixed_payload.get("project") in {None, ""}
    assert mixed_payload.get("staging") is True

    saved = json.loads(gap_clusters._drafts_path().read_text(encoding="utf-8"))
    assert set(saved["drafts"]) == {memory_id, mixed["draft"]["memory_id"]}


def test_duplicate_suggestion_skips_duplicate_draft_and_errors_are_clear(
    world: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    _write_report(
        [
            _cluster("端口", "补充端口映射记录", [1]),
            _cluster("空", "", [2]),
            _cluster("坏", "   ", [3]),
        ],
        [_source(1, "alpha"), _source(2, "alpha"), _source(3, "alpha")],
    )
    first = gap_clusters.draft(0)
    assert first["ok"] is True
    duplicate = gap_clusters.draft(0)
    assert duplicate["ok"] is False
    assert duplicate["error"] == "候选记忆已存在（去重命中）"
    assert len(world.memory.add_calls) == 1
    assert review_queue.pending_count(rt.BACKUP_HISTORY_DB) == 1

    for bad in (-1, 99, "bad", None):
        result = gap_clusters.draft(bad)
        assert result == {"ok": False, "error": "没有这个主题簇"}
    assert gap_clusters.draft(1) == {"ok": False, "error": "这个簇没有建议文本"}
    assert gap_clusters.draft(2) == {"ok": False, "error": "这个簇没有建议文本"}

    journal = _journal(tmp_path)
    status, payload = dashboard.handle(
        "POST", "/dashboard/gap-clusters/draft", {}, {"cluster_index": {}}, journal=journal
    )
    assert status == 400 and payload["ok"] is False
    status, payload = dashboard.handle(
        "POST",
        "/dashboard/gap-clusters",
        {},
        {"action": "draft", "cluster_index": 99},
        journal=journal,
    )
    assert status == 400 and payload["ok"] is False
    assert payload.get("error") is not None


def test_missing_report_returns_clear_error(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    result = gap_clusters.draft(0)
    assert result == {"ok": False, "error": "没有这个主题簇"}
    assert world.memory.add_calls == []


def test_get_exposes_draft_flag_and_drafts_list(
    world: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", False)
    _write_report([_cluster("端口", "补充端口映射记录", [1])], [_source(1, "alpha")])
    status, view = dashboard.handle(
        "GET", "/dashboard/gap-clusters", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert view["draft_enabled"] is False and view["drafts"] == []

    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    result = gap_clusters.draft(0)
    memory_id = result["draft"]["memory_id"]
    status, view = dashboard.handle(
        "GET", "/dashboard/gap-clusters", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert view["draft_enabled"] is True
    assert [item["memory_id"] for item in view["drafts"]] == [memory_id]
    assert view["drafts"][0]["status"] == "draft"


def test_revoke_draft_deletes_point_rejects_review_row_audits_and_refuses_accepted(
    world: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "GAP_CLUSTER_DRAFT", True)
    _write_report(
        [_cluster("端口", "补充端口映射记录", [1]), _cluster("第二", "补充第二条记录", [2])],
        [_source(1, "alpha"), _source(2, "alpha")],
    )
    first = gap_clusters.draft(0)["draft"]
    memory_id = first["memory_id"]
    journal = _journal(tmp_path)
    status, revoked = dashboard.handle(
        "POST", "/dashboard/gap-clusters/revoke", {}, {"memory_id": memory_id}, journal=journal
    )
    assert status == 200
    assert revoked["ok"] is True
    assert revoked["draft"]["status"] == "revoked"
    assert revoked["draft"]["revoked_at"]
    assert memory_id not in world.points
    row = review_queue.get(rt.BACKUP_HISTORY_DB, memory_id)
    assert row is not None and row["status"] == "rejected"
    audit = memory_audit.listing(memory_id)["records"]
    assert any(
        rec["action"] == "gap_cluster_revoke" and rec["tool"] == "gap_cluster" for rec in audit
    )
    status, view = dashboard.handle("GET", "/dashboard/gap-clusters", {}, None, journal=journal)
    assert view["drafts"][0]["status"] == "revoked"
    again = gap_clusters.revoke(memory_id)
    assert again == {"ok": False, "error": "草稿已撤回"}

    # Accepted draft cannot be revoked here; point and row stay intact.
    second = gap_clusters.draft(1)["draft"]
    second_id = second["memory_id"]
    assert review_queue.set_status(rt.BACKUP_HISTORY_DB, second_id, "accepted") is True
    refused = gap_clusters.revoke(second_id)
    assert refused == {"ok": False, "error": "已确认的记忆请在记忆管理中处理"}
    assert second_id in world.points
    assert review_queue.get(rt.BACKUP_HISTORY_DB, second_id)["status"] == "accepted"
    assert gap_clusters.revoke("nope") == {"ok": False, "error": "没有这条草稿"}
    assert gap_clusters.revoke("") == {"ok": False, "error": "memory_id is required"}

    status, bad = dashboard.handle(
        "POST", "/dashboard/gap-clusters/revoke", {}, {"memory_id": {}}, journal=journal
    )
    assert status == 400 and bad["ok"] is False
    status, bad = dashboard.handle(
        "POST",
        "/dashboard/gap-clusters",
        {},
        {"action": "revoke", "memory_id": "nope"},
        journal=journal,
    )
    assert status == 400 and bad["ok"] is False


def test_diagnostics_page_and_review_filter_contracts() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")
    for text in (
        "生成草稿",
        "待审核",
        "已撤回",
        "撤回",
        "draft_enabled",
        "view.drafts",
        "makeDraft(clusterPage.start + index)",
        "revokeDraft(item.memory_id)",
    ):
        assert text in page
    review = (ROOT / "web" / "src" / "review.ts").read_text(encoding="utf-8")
    assert "{ value: 'gap_cluster', label: '缺口聚类' }" in review
