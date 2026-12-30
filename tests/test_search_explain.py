"""检索解释： trials、通道贡献、页级旋钮、门槛与仪表盘传参（2026-12-15 待生成清单）。

默认检索不带 explain；纯函数与 fake world 覆盖，不连真 Qdrant，不调模型。
"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search
from app import dashboard
from tests.fakes import World

# --- 五、检索解释：trial 与校验 -------------------------------------------


def test_no_knobs_no_explain_returns_none() -> None:
    trial, error = search._search_trial(False, None, None, None, None, None, None)
    assert trial is None and error is None


@pytest.mark.parametrize("bad", [0, 1001, True, "5", 1.5])
def test_rrf_k_must_be_int_1_to_1000(bad: Any) -> None:
    trial, error = search._search_trial(True, bad, None, None, None, None, None)
    assert trial is None and error and "rrf_k" in error


@pytest.mark.parametrize("bad", [-0.1, 11, True, "2"])
@pytest.mark.parametrize("name", ["rrf_w_dense", "rrf_w_bm25", "rrf_w_entity"])
def test_weights_must_be_0_to_10(name: str, bad: Any) -> None:
    values = {"rrf_w_dense": None, "rrf_w_bm25": None, "rrf_w_entity": None}
    values[name] = bad
    trial, error = search._search_trial(
        True, None, values["rrf_w_dense"], values["rrf_w_bm25"], values["rrf_w_entity"], None, None
    )
    assert trial is None and error and name in error


@pytest.mark.parametrize("bad", [-0.01, 1.01, True, "0.5"])
@pytest.mark.parametrize("name", ["mmr_lambda", "abstain_cosine_min"])
def test_unit_knobs_must_be_0_to_1(name: str, bad: Any) -> None:
    mmr, floor = (bad, None) if name == "mmr_lambda" else (None, bad)
    trial, error = search._search_trial(True, None, None, None, None, mmr, floor)
    assert trial is None and error and name in error


def test_explain_flag_must_be_bool() -> None:
    trial, error = search._search_trial("true", None, None, None, None, None, None)  # type: ignore[arg-type]
    assert trial is None and error and "explain" in error


def test_trial_falls_back_to_live_knobs_and_overrides_only_given_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "HYBRID_RRF_K", 10)
    monkeypatch.setattr(rt, "HYBRID_W_DENSE", 1.0)
    monkeypatch.setattr(rt, "HYBRID_W_BM25", 2.0)
    monkeypatch.setattr(rt, "HYBRID_W_ENTITY", 3.0)
    monkeypatch.setattr(rt, "MMR_LAMBDA", 0.7)
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.55)

    plain, _ = search._search_trial(True, None, None, None, None, None, None)
    assert plain is not None and plain.overrides is False
    assert (plain.k(), plain.dense(), plain.bm25(), plain.entity()) == (10, 1.0, 2.0, 3.0)
    assert plain.mmr() == 0.7 and plain.floor() == 0.55

    override, _ = search._search_trial(True, 20, 4.0, None, None, 0.9, 0.2)
    assert override is not None and override.overrides is True
    assert (override.k(), override.dense(), override.bm25()) == (20, 4.0, 2.0)
    assert (override.entity(), override.mmr(), override.floor()) == (3.0, 0.9, 0.2)


# --- 命中/页级 explain ----------------------------------------------------


def test_hit_explain_reports_channels_factors_and_score() -> None:
    item: dict[str, Any] = {
        "_channels": {"dense": 0.090909, "bm25": 0.045455, "graph": 0.030303},
        "_rrf_raw": 0.166667,
        "_layer": 1.12,
        "rrf_score": 0.22,
        "access_factor": 1.2,
        "quality_factor": 1.1,
        "cite_factor": 1.05,
    }
    out = search._hit_explain(item)
    assert out["dense"] == pytest.approx(0.090909)
    assert out["bm25"] == pytest.approx(0.045455)
    assert out["graph"] == pytest.approx(0.030303)
    assert out["rrf"] == pytest.approx(0.166667)
    assert out["layer"] == pytest.approx(1.12)
    assert out["score"] == pytest.approx(0.22)
    assert (out["access_factor"], out["quality_factor"], out["cite_factor"]) == (1.2, 1.1, 1.05)


def test_hit_explain_defaults_missing_channels_to_zero() -> None:
    out = search._hit_explain({"id": "a", "score": 0.8})
    assert (out["dense"], out["bm25"], out["graph"], out["rrf"]) == (0, 0, 0, None)
    assert out["score"] == pytest.approx(0.8)


def test_attach_explain_weights_trial_and_abstain() -> None:
    trial, _ = search._search_trial(True, 20, 3.0, 2.0, 1.0, 0.9, 0.4)
    assert trial is not None
    payload: dict[str, Any] = {"note": "no_relevant_match"}
    search._attach_explain(
        payload, trial, page_best=0.31, mmr_out={"lambda": 0.9, "dropped": ["b", "c"]}
    )
    box = payload["explain"]
    assert box["trial"] is True
    assert box["weights"] == {
        "rrf_k": 20,
        "dense": 3.0,
        "bm25": 2.0,
        "graph": 1.0,
        "mmr_lambda": 0.9,
        "abstain_cosine_min": 0.4,
    }
    assert box["abstain"] == {
        "floor": 0.4,
        "page_best": pytest.approx(0.31),
        "reason": "no_relevant_match",
    }
    assert box["mmr_dropped"] == ["b", "c"]


def test_attach_explain_without_knobs_marks_trial_false() -> None:
    trial, _ = search._search_trial(True, None, None, None, None, None, None)
    payload: dict[str, Any] = {}
    search._attach_explain(payload, trial, page_best=0.9, mmr_out={})
    assert payload["explain"]["trial"] is False
    assert payload["explain"]["abstain"]["reason"] is None


def test_abstain_zero_floor_never_rejects() -> None:
    results, note = search._cut_weak_page(
        [{"id": "a", "memory": "x", "score": 0.01, "sources": ["dense"]}],
        0.01,
        dense_failed=False,
        query="anything",
        floor=0.0,
    )
    assert len(results) == 1 and note is None


def test_mmr_dropped_capped_and_lambda_one_keeps_relevance_order() -> None:
    items = [{"id": f"p{i}", "memory": f"text {i}", "score": 1.0 - i / 100} for i in range(30)]
    out: dict[str, Any] = {}
    kept = search._take_diverse(items, 7, lam=1.0, mmr_out=out)
    assert [item["id"] for item in kept] == [f"p{i}" for i in range(7)]
    assert out["lambda"] == 1.0
    # 候选池是 count*4=28，丢掉 21 个，截到最多 20。
    assert len(out["dropped"]) == 20


def test_rrf_fuse_explain_channels_are_pre_rescore_contributions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 屏蔽重打分与层偏置，只看融合前的 RRF 贡献。
    monkeypatch.setattr(rt, "_rescore", lambda _item, _key: None)
    monkeypatch.setattr(search, "_layer_bias", lambda _items, _query: None)
    trial, _ = search._search_trial(True, 10, 1.0, 1.0, 1.0, None, None)
    assert trial is not None
    dense = [
        {"id": "a", "memory": "alpha", "score": 0.9},
        {"id": "b", "memory": "beta", "score": 0.8},
    ]
    out: dict[str, Any] = {}
    fused = search._rrf_fuse(
        dense,
        {"a": 5.0},
        3,
        query="",
        entity_hits=[(0, {"id": "a", "memory": "alpha"}, 1.0)],
        trial=trial,
        mmr_out=out,
    )
    by_id = {item["id"]: item for item in fused}
    hit = search._hit_explain(by_id["a"])
    gain = 1.0 / (10 + 0 + 1)
    assert hit["dense"] == pytest.approx(gain)
    assert hit["bm25"] == pytest.approx(gain)
    assert hit["graph"] == pytest.approx(gain)
    assert hit["rrf"] == pytest.approx(3 * gain)  # 三路之和，早于重打分
    assert by_id["b"]["_channels"]["graph"] == 0


# --- 端到端：memory_search -----------------------------------------------


def test_default_search_has_no_explain_fields(world: World) -> None:
    world.add("p1", "alpha memory", score=0.9)
    result = search.memory_search("alpha", mode="semantic")
    assert result["ok"] is True
    assert "explain" not in result
    assert all("explain" not in item for item in result["results"])


def test_explain_true_adds_per_hit_and_page_explain(world: World) -> None:
    world.add("p1", "alpha memory", score=0.9)
    result = search.memory_search("alpha", mode="semantic", explain=True)
    assert result["ok"] is True
    assert result["explain"]["trial"] is False
    hit = result["results"][0]["explain"]
    assert hit["dense"] == pytest.approx(0.9)  # 语义模式：原始余弦
    assert hit["bm25"] == 0 and hit["graph"] == 0 and hit["rrf"] is None


def test_knobs_enable_explain_without_mutating_process_globals(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "MMR_LAMBDA", 0.7)
    monkeypatch.setattr(rt, "HYBRID_RRF_K", 10)
    world.add("p1", "alpha memory", score=0.9)
    result = search.memory_search("alpha", mode="semantic", rrf_k=20, mmr_lambda=1.0)
    assert result["ok"] is True
    assert result["explain"]["trial"] is True
    assert result["explain"]["weights"]["rrf_k"] == 20
    assert result["explain"]["weights"]["mmr_lambda"] == 1.0
    assert rt.MMR_LAMBDA == 0.7 and rt.HYBRID_RRF_K == 10  # 不写回进程


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rrf_k": 0},
        {"rrf_w_dense": True},
        {"mmr_lambda": 1.5},
        {"abstain_cosine_min": "0.5"},
    ],
)
def test_invalid_knobs_return_ok_false_without_searching(
    world: World, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any]
) -> None:
    called: list[Any] = []

    def count(*_args: Any, **_kw: Any) -> tuple[list[Any], bool]:
        called.append(1)
        return [], False

    monkeypatch.setattr(search, "_dense_search", count)
    result = search.memory_search("alpha", mode="semantic", **kwargs)
    assert result["ok"] is False
    assert called == []


def test_keyword_explain_puts_raw_bm25_in_bm25_channel(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(search, "_bm25_scores", lambda *_a, **_kw: {"a": 3.0})
    monkeypatch.setattr(
        search,
        "_points_items",
        lambda *_a, **_kw: {"a": {"id": "a", "memory": "alpha"}},
    )
    monkeypatch.setattr(rt, "_rescore", lambda _item, _key: None)
    monkeypatch.setattr(search, "_layer_bias", lambda _items, _query: None)
    monkeypatch.setattr(search, "_take_diverse", lambda items, _count, **_kw: list(items))
    trial, _ = search._search_trial(True, None, None, None, None, None, None)
    results, note = search._keyword_search(
        [("global", "global")], "alpha", 3, trial=trial, mmr_out={}
    )
    assert note is None and len(results) == 1
    hit = search._hit_explain(results[0])
    assert hit["bm25"] == pytest.approx(3.0)
    assert hit["dense"] == 0 and hit["graph"] == 0 and hit["rrf"] is None


# --- 仪表盘 ---------------------------------------------------------------


def test_dashboard_search_passes_explain_and_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_search(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"ok": True, "count": 0, "results": []}

    monkeypatch.setattr(dashboard, "memory_search", fake_search)
    status, payload = dashboard._search(
        {
            "query": "alpha",
            "explain": True,
            "rrf_k": 20,
            "rrf_w_dense": 1.5,
            "mmr_lambda": 0.9,
            "abstain_cosine_min": 0.3,
        }
    )
    assert status == 200 and payload["ok"] is True
    assert seen["explain"] is True and seen["rrf_k"] == 20
    assert seen["rrf_w_dense"] == 1.5 and seen["mmr_lambda"] == 0.9
    assert seen["abstain_cosine_min"] == 0.3


@pytest.mark.parametrize("view", ["brief", "graph"])
def test_dashboard_brief_and_graph_reject_knobs(view: str) -> None:
    for key in ("explain", "rrf_k", "mmr_lambda", "abstain_cosine_min"):
        status, payload = dashboard._search({"view": view, key: True})
        assert status == 400 and payload["ok"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"query": "x", "rrf_k": 0},
        {"query": "x", "rrf_w_dense": 11},
        {"query": "x", "mmr_lambda": -1},
        {"query": "x", "abstain_cosine_min": True},
    ],
)
def test_dashboard_rejects_invalid_numbers(body: dict[str, Any]) -> None:
    status, payload = dashboard._search(body)
    assert status == 400 and payload["ok"] is False


def test_rescore_neutralizes_history_factors_under_quiet_read() -> None:
    item = {
        "rrf_score": 0.5,
        "last_accessed_at": "2020-01-01T00:00:00+00:00",
        "cite_count": 9,
        "confidence": 0.2,
        "created_at": "2020-01-01T00:00:00+00:00",
        "category": "fact",
    }
    token = rt.QUIET_READ.set(True)
    try:
        rt._rescore(item, "rrf_score")
    finally:
        rt.QUIET_READ.reset(token)
    assert item["rrf_score"] == 0.5
    assert item["access_factor"] == 1.0
    assert item["quality_factor"] == 1.0
    assert item["cite_factor"] == 1.0

    live = dict(item)
    rt._rescore(live, "rrf_score")
    assert live["rrf_score"] != 0.5
