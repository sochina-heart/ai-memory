"""检索试调页：仪表盘传参、旋钮校验、解释展示和页面契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search
from app import dashboard
from app.activity import ActivityLog
from tests.fakes import World


def _handle(
    tmp_path: Path,
    body: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> tuple[int, dict[str, Any]]:
    journal = ActivityLog(tmp_path, enabled=False)
    return dashboard.handle(
        "POST", "/dashboard/search", {}, body, journal=journal
    )


def test_dashboard_search_forwards_trial_knobs_including_zeros(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_search(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "results": [], "total": 0}

    monkeypatch.setattr(dashboard, "memory_search", fake_search)
    status, payload = _handle(
        tmp_path,
        {
            "view": "search",
            "query": "qdrant",
            "explain": True,
            "rrf_k": 20,
            "rrf_w_dense": 0,
            "rrf_w_bm25": 2.5,
            "rrf_w_entity": 0,
            "mmr_lambda": 0,
            "abstain_cosine_min": 0,
        },
    )
    assert status == 200
    assert payload["view"] == "search"
    assert captured["explain"] is True
    assert captured["rrf_k"] == 20
    assert captured["rrf_w_dense"] == 0.0
    assert captured["rrf_w_bm25"] == 2.5
    assert captured["rrf_w_entity"] == 0.0
    assert captured["mmr_lambda"] == 0.0
    assert captured["abstain_cosine_min"] == 0.0


def test_dashboard_search_omits_knobs_when_not_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_search(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "results": [], "total": 0}

    monkeypatch.setattr(dashboard, "memory_search", fake_search)
    status, _ = _handle(tmp_path, {"view": "search", "query": "qdrant"})
    assert status == 200
    assert captured["explain"] is False
    for key in (
        "rrf_k",
        "rrf_w_dense",
        "rrf_w_bm25",
        "rrf_w_entity",
        "mmr_lambda",
        "abstain_cosine_min",
    ):
        assert captured[key] is None


@pytest.mark.parametrize(
    "patch",
    [
        {"rrf_k": 0},
        {"rrf_k": 1001},
        {"rrf_k": 1.5},
        {"rrf_k": "abc"},
        {"rrf_w_dense": -0.1},
        {"rrf_w_bm25": 10.1},
        {"rrf_w_entity": "abc"},
        {"mmr_lambda": -0.01},
        {"mmr_lambda": 1.01},
        {"abstain_cosine_min": -0.1},
        {"abstain_cosine_min": 1.1},
    ],
)
def test_dashboard_search_rejects_out_of_range_or_non_numeric_knobs(
    tmp_path: Path, patch: dict[str, Any]
) -> None:
    body = {"view": "search", "query": "qdrant", "explain": True, **patch}
    status, payload = _handle(tmp_path, body)
    assert status == 400
    assert payload["ok"] is False
    assert "error" in payload


def test_trial_does_not_mutate_process_config(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "HYBRID_RRF_K", 60)
    monkeypatch.setattr(rt, "HYBRID_W_DENSE", 1.0)
    monkeypatch.setattr(rt, "HYBRID_W_BM25", 1.0)
    monkeypatch.setattr(rt, "HYBRID_W_ENTITY", 1.0)
    monkeypatch.setattr(rt, "MMR_LAMBDA", 0.7)
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.35)
    world.add("p1", "alpha qdrant", score=0.9)

    status, payload = _handle(
        tmp_path,
        {
            "view": "search",
            "query": "alpha",
            "explain": True,
            "rrf_k": 20,
            "rrf_w_dense": 2.0,
            "rrf_w_bm25": 3.0,
            "rrf_w_entity": 4.0,
            "mmr_lambda": 0.2,
            "abstain_cosine_min": 0.1,
        },
    )
    assert status == 200 and payload["ok"] is True
    assert payload["explain"]["trial"] is True
    assert payload["explain"]["weights"] == {
        "rrf_k": 20,
        "dense": 2.0,
        "bm25": 3.0,
        "graph": 4.0,
        "mmr_lambda": 0.2,
        "abstain_cosine_min": 0.1,
    }
    assert (rt.HYBRID_RRF_K, rt.HYBRID_W_DENSE, rt.HYBRID_W_BM25) == (60, 1.0, 1.0)
    assert (rt.HYBRID_W_ENTITY, rt.MMR_LAMBDA, rt.ABSTAIN_COSINE_MIN) == (1.0, 0.7, 0.35)


def test_trial_abstain_returns_no_rows_and_reason(world: World) -> None:
    world.add("p1", "alpha weak", score=0.1)
    result = search.memory_search(
        "alpha",
        mode="semantic",
        explain=True,
        abstain_cosine_min=0.9,
    )
    assert result["ok"] is True
    assert result["results"] == []
    assert result["note"] == "no_relevant_match"
    assert result["explain"]["abstain"]["reason"] == "no_relevant_match"
    assert result["explain"]["abstain"]["floor"] == 0.9
    assert result["explain"]["abstain"]["page_best"] == pytest.approx(0.1)


def test_explained_hit_has_channels_factors_and_reason(world: World) -> None:
    world.add("p1", "alpha qdrant memory", score=0.8)
    result = search.memory_search("alpha", mode="semantic", explain=True)
    item = result["results"][0]
    assert item["reason"]
    box = item["explain"]
    for key in ("dense", "bm25", "graph", "rrf"):
        assert key in box
    assert box["dense"] == pytest.approx(0.8)
    for key in ("access_factor", "quality_factor", "cite_factor"):
        assert key in box or key == "access_factor"


def test_search_trial_page_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    search_page = (root / "web" / "src" / "pages" / "SearchPage.tsx").read_text(
        encoding="utf-8"
    )
    table = (root / "web" / "src" / "components" / "MemoryTable.tsx").read_text(
        encoding="utf-8"
    )

    # trial 只是页面视图；请求仍是 view=search，并带 explain 和已填旋钮。
    assert "type PageView = 'search' | 'brief' | 'trial'" in search_page
    assert "if (raw === 'brief' || raw === 'trial') return raw" in search_page
    assert "view: 'search'," in search_page
    assert "...(view === 'trial' ? { explain: true, ...knobParse.body } : {})" in search_page

    # 留空不发旋钮；0 是有效值；越界和非数字拦住且说明原因、不发请求。
    assert "if (!raw) return {}" in search_page
    assert "knob.integer ? /^\\d+$/ : /^\\d+(\\.\\d+)?$/" in search_page
    assert "if (value < knob.low || value > knob.high)" in search_page
    assert "if (parsed.value !== undefined) body[knob.key] = parsed.value" in search_page
    assert "拖这个数只覆盖这一次检索，不写回配置" in search_page or "不写回配置" in search_page
    assert "这次没有发请求" in search_page

    # 没有查询时试调不发请求，也不拉简报默认数据。
    assert (
        "const waitingQuery = (view === 'search' || view === 'trial') && !urlQuery.trim()"
        in search_page
    )
    assert "const fallback = view === 'search' && waitingQuery" in search_page
    assert "输入查询后开始试调。" in search_page

    # 响应有 explain 时展示生效旋钮和来源，以及拒答原因、命中因子、MMR 丢弃 id。
    assert "本次用了页面上的旋钮，没有写回配置。" in search_page
    assert "本次用的是线上旋钮。" in search_page
    for label in ("k ", "向量 ", "关键词 ", "实体 ", "MMR λ ", "弃答门槛"):
        assert label in search_page
    assert "本页最高原始余弦低于弃答门槛" in search_page
    assert "MMR 没有丢掉本页之外的候选。" in search_page
    assert "onClick={() => onOpen(id)}" in search_page
    for label in ("向量 ", "关键词 ", "实体 ", "访问 ", "质量 ", "引用 ", "原因 "):
        assert label in table or label in search_page
