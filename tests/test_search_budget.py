"""O4 检索硬预算与命中原因：预算截断、reason 枚举、仪表盘传参。"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search, dashboard
from app.dashboard import _search
from tests.fakes import World


def _item(memory: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"id": extra.pop("id", "p1"), "memory": memory}
    item.update(extra)
    return item


def _add_ranked(world: World, texts: list[str]) -> None:
    for index, text in enumerate(texts):
        world.add(f"p{index + 1}", text, score=1.0 - index * 0.1)


@pytest.fixture()
def stable_rank(monkeypatch: pytest.MonkeyPatch) -> None:
    """MMR 不重排，预算测试只关心既定的命中顺序。"""
    monkeypatch.setattr(rt, "MMR_LAMBDA", 1.0)


@pytest.fixture()
def no_brief_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)


# --- 预算：纯函数 ----------------------------------------------------------


def test_fit_text_budget_keeps_all_when_they_fit() -> None:
    items = [_item("abcd", id="p1"), _item("efgh", id="p2"), _item("ijkl", id="p3")]

    kept, truncated, omitted = ai_memory_search._fit_text_budget(items, 3)

    assert [item["id"] for item in kept] == ["p1", "p2", "p3"]
    assert truncated is False
    assert omitted == 0


def test_fit_text_budget_stops_before_the_item_that_would_exceed() -> None:
    items = [_item("abcd", id="p1"), _item("efghijkl", id="p2"), _item("mnop", id="p3")]

    kept, truncated, omitted = ai_memory_search._fit_text_budget(items, 1)

    assert [item["id"] for item in kept] == ["p1"]
    assert truncated is True
    assert omitted == 2


def test_fit_text_budget_keeps_the_first_item_even_when_it_alone_exceeds() -> None:
    items = [_item("abcdefgh", id="p1"), _item("ijkl", id="p2")]

    kept, truncated, omitted = ai_memory_search._fit_text_budget(items, 1)

    assert [item["id"] for item in kept] == ["p1"]
    assert truncated is True
    assert omitted == 1


def test_fit_text_budget_uses_char_div_four_and_empty_text_is_zero() -> None:
    items = [_item("", id="empty"), _item("abc", id="three"), _item("d", id="one")]

    kept, truncated, omitted = ai_memory_search._fit_text_budget(items, 1)

    # 0 字符算 0；累计 3 字符仍是 0；累计 4 字符才到 1。
    assert [item["id"] for item in kept] == ["empty", "three", "one"]
    assert truncated is False
    assert omitted == 0


@pytest.mark.parametrize(("value", "expected"), [(None, 1000), (1, 1), (1200, 1200)])
def test_parse_max_tokens_accepts_default_and_bounds(value: Any, expected: int) -> None:
    assert rt._parse_max_tokens(value) == (expected, None)


@pytest.mark.parametrize("value", [0, -1, 1201, 1.5, "5", True, False])
def test_parse_max_tokens_rejects_bad_values_without_clamping(value: Any) -> None:
    budget, error = rt._parse_max_tokens(value)

    assert budget is None
    assert error is not None
    assert "1 and 1200" in error


# --- 预算：工具端到端 ------------------------------------------------------


def test_search_without_max_tokens_uses_1000(world: World, stable_rank: None) -> None:
    _add_ranked(world, ["alpha " + "z" * 1994, "bravo " + "y" * 1994, "charlie " + "x" * 1994])

    result = ai_memory_search.memory_search("some unrelated topic", mode="semantic")

    assert result["ok"] is True
    assert result["count"] == 2  # 4000 // 4 == 1000，第三条会到 1500
    assert result["total"] == 3
    assert result["truncated"] is True
    assert result["omitted"] == 1


@pytest.mark.parametrize("bad", [1201, 0, 1.5, "5", True])
def test_search_rejects_bad_max_tokens(world: World, bad: Any) -> None:
    result = ai_memory_search.memory_search("qdrant", max_tokens=bad)

    assert result["ok"] is False
    assert "1 and 1200" in result["error"]


@pytest.mark.parametrize("bad", [1201, 0, 1.5, "5", True])
def test_brief_rejects_bad_max_tokens(world: World, no_brief_cache: None, bad: Any) -> None:
    result = ai_memory_search.memory_brief(max_tokens=bad)

    assert result["ok"] is False
    assert "1 and 1200" in result["error"]


def test_search_total_is_limit_bounded_count_before_truncation(
    world: World, stable_rank: None
) -> None:
    _add_ranked(world, ["abcd", "efghijkl", "mnop", "qrst"])

    result = ai_memory_search.memory_search(
        "unrelated prose", mode="semantic", limit=3, max_tokens=1
    )

    assert result["ok"] is True
    assert result["total"] == 3  # 套过 limit，截断之前
    assert result["count"] == 1
    assert result["truncated"] is True
    assert result["omitted"] == 2
    assert [item["id"] for item in result["results"]] == ["p1"]


def test_search_keeps_one_long_memory_and_marks_it_truncated(
    world: World, stable_rank: None
) -> None:
    world.add("p1", "abcdefgh", score=0.9)

    result = ai_memory_search.memory_search("some topic", mode="semantic", max_tokens=1)

    assert result["count"] == 1
    assert result["results"][0]["memory"] == "abcdefgh"
    assert result["truncated"] is True
    assert result["omitted"] == 0


def test_search_single_memory_at_exact_budget_is_not_truncated(
    world: World, stable_rank: None
) -> None:
    world.add("p1", "abcdefg", score=0.9)  # 7 // 4 == 1

    result = ai_memory_search.memory_search("some topic", mode="semantic", max_tokens=1)

    assert result["count"] == 1
    assert result["truncated"] is False
    assert result["omitted"] == 0


def test_brief_total_is_full_ranked_pool_while_count_is_page_after_cut(
    world: World, no_brief_cache: None, stable_rank: None
) -> None:
    _add_ranked(world, ["abcd", "efghijkl", "mnop", "qrst"])

    result = ai_memory_search.memory_brief(limit=2, max_tokens=1)

    assert result["ok"] is True
    assert result["total"] == 4  # 整份排序池，不是本页
    assert result["count"] == 1
    assert result["truncated"] is True
    assert result["omitted"] == 1
    assert [item["id"] for item in result["memories"]] == ["p1"]


def test_brief_core_text_ignores_max_tokens_while_memories_are_cut(
    world: World, no_brief_cache: None, stable_rank: None
) -> None:
    core_text = "身份 " + "甲" * 400
    world.add("core1", core_text, core=True, core_slot="who")
    _add_ranked(world, ["abcd", "efghijkl", "mnop"])

    result = ai_memory_search.memory_brief(limit=3, max_tokens=1)

    assert result["ok"] is True
    assert [item["memory"] for item in result["core"]] == [core_text]
    assert result["count"] == 1
    assert result["truncated"] is True
    assert result["omitted"] == 2
    assert [item["id"] for item in result["memories"]] == ["p1"]


# --- 命中原因 --------------------------------------------------------------


def test_search_reason_is_hybrid_rrf_for_both_channels(world: World, stable_rank: None) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "backup target is webdav", score=0.4)

    result = ai_memory_search.memory_search("qdrant 6333")

    assert result["ok"] is True
    top = result["results"][0]
    assert top["sources"] == ["bm25", "dense"]
    assert top["reason"] == "hybrid_rrf"


def test_search_reason_is_keyword_for_bm25_only(world: World) -> None:
    world.add("p1", "the ai-memory service listens on port 8765")

    result = ai_memory_search.memory_search("8765", mode="keyword")

    assert result["ok"] is True
    assert result["results"][0]["sources"] == ["bm25"]
    assert result["results"][0]["reason"] == "keyword"


def test_search_reason_is_dense_for_semantic_only(world: World, stable_rank: None) -> None:
    world.add("p1", "the backup target is webdav", score=0.9)

    result = ai_memory_search.memory_search("where do backups go", mode="semantic")

    assert result["ok"] is True
    # 纯语义路径没有 sources；reason 由 mode 兜底为 dense。
    assert "sources" not in result["results"][0]
    assert result["results"][0]["reason"] == "dense"


def test_search_reason_is_dense_when_hybrid_falls_back_to_dense_only(
    world: World, stable_rank: None
) -> None:
    world.add("p1", "the backup target is webdav", score=0.9)

    result = ai_memory_search.memory_search("where do backups go", mode="hybrid")

    assert result["ok"] is True
    assert result["results"][0]["sources"] == ["dense"]
    assert result["results"][0]["reason"] == "dense"


def test_reason_is_dense_for_pure_semantic_mode_without_sources() -> None:
    item = _item("the backup target is webdav")

    assert ai_memory_search._retrieval_reason(
        item, query="where do backups go", mode="semantic"
    ) == ("dense")


@pytest.mark.parametrize(
    ("query", "text"),
    [("QDRANT  ", "qdrant"), ("  qdrant 6333  ", "Qdrant  6333")],
)
def test_reason_keyword_exact_wins_over_channel_enumeration(query: str, text: str) -> None:
    item = _item(text, sources=["dense", "bm25"])

    assert ai_memory_search._retrieval_reason(item, query=query, mode="hybrid") == "keyword_exact"


def test_search_reason_keyword_exact_for_identical_normalized_text(
    world: World, stable_rank: None
) -> None:
    world.add("p1", "qdrant", score=0.9)

    result = ai_memory_search.memory_search("QDRANT", mode="semantic")

    assert result["results"][0]["reason"] == "keyword_exact"


def test_brief_core_reason_is_core_pinned_and_memories_have_no_reason(
    world: World, no_brief_cache: None, stable_rank: None
) -> None:
    world.add("core1", "the who slot", core=True, core_slot="who")
    _add_ranked(world, ["a plain memory"])

    result = ai_memory_search.memory_brief()

    assert result["ok"] is True
    assert result["core"][0]["reason"] == "core_pinned"
    assert "reason" not in result["memories"][0]


def test_confidence_is_null_and_valid_from_omitted_when_unset(
    world: World, stable_rank: None
) -> None:
    _add_ranked(world, ["a plain memory", "another plain memory"])

    result = ai_memory_search.memory_search("prose about things", mode="semantic")

    assert result["ok"] is True
    for item in result["results"]:
        assert item["confidence"] is None
        assert "valid_from" not in item


def test_confidence_and_valid_from_are_reported_when_present(
    world: World, stable_rank: None
) -> None:
    world.add(
        "p1",
        "alpha story",
        score=0.9,
        provenance_confidence=0.75,
        valid_from="2020-01-01",
    )

    result = ai_memory_search.memory_search("prose about things", mode="semantic")

    item = result["results"][0]
    assert item["confidence"] == pytest.approx(0.75)
    assert item["valid_from"] == "2020-01-01"


# --- 仪表盘 ----------------------------------------------------------------


def test_dashboard_search_views_pass_max_tokens_to_the_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    searches: list[dict[str, Any]] = []
    briefs: list[dict[str, Any]] = []

    def fake_search(**kwargs: Any) -> dict[str, Any]:
        searches.append(kwargs)
        return {"ok": True, "results": [], "count": 0, "total": 0, "truncated": False, "omitted": 0}

    def fake_brief(**kwargs: Any) -> dict[str, Any]:
        briefs.append(kwargs)
        return {
            "ok": True,
            "core": [],
            "memories": [],
            "count": 0,
            "total": 0,
            "truncated": False,
            "omitted": 0,
        }

    monkeypatch.setattr(dashboard, "memory_search", fake_search)
    monkeypatch.setattr(dashboard, "memory_brief", fake_brief)

    assert _search({"view": "search", "query": "q", "max_tokens": 777})[0] == 200
    assert searches[-1]["max_tokens"] == 777
    assert _search({"view": "brief", "max_tokens": 333})[0] == 200
    assert briefs[-1]["max_tokens"] == 333

    _search({"view": "search", "query": "q"})
    _search({"view": "brief"})
    assert searches[-1]["max_tokens"] == 1000
    assert briefs[-1]["max_tokens"] == 1000


@pytest.mark.parametrize("view", ["search", "brief"])
@pytest.mark.parametrize("bad", [1201, 0, 1.5, "5", True])
def test_dashboard_search_views_reject_bad_max_tokens(view: str, bad: Any) -> None:
    body: dict[str, Any] = {"view": view, "max_tokens": bad}
    if view == "search":
        body["query"] = "q"

    status, payload = _search(body)

    assert status == 400
    assert payload["ok"] is False
    assert "1 and 1200" in payload["error"]


def test_dashboard_reports_reason_from_the_tool_result(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_search(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "ok": True,
            "results": [{"id": "p1", "memory": "m", "reason": "hybrid_rrf"}],
            "count": 1,
            "total": 1,
            "truncated": False,
            "omitted": 0,
        }

    monkeypatch.setattr(dashboard, "memory_search", fake_search)

    status, payload = _search({"view": "search", "query": "q"})

    assert status == 200
    assert payload["view"] == "search"
    assert payload["results"][0]["reason"] == "hybrid_rrf"
