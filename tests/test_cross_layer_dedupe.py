"""O2 跨层去重与单一事实源：写入时的跨层查重、摘要覆盖与 fact 层检索。

只用 `tests/fakes.py` 的 `World` / `FakeQdrant`：不连 Qdrant，不调嵌入、回答或裁判
模型，语料是编出来的短句。本文件是中断草稿，覆盖以 `tests/test_cross_layer_o2.py` 为准。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_search, ai_memory_write
from app import consolidate as consolidate_lib
from tests.fakes import World

# --- 写入时带上键与跨层查重 ------------------------------------------------


def test_store_fact_reuses_an_existing_fact_without_a_supersedes_link(world: World) -> None:
    """同一 scope 已有同一归一化正文的未隐藏 fact：不新增，返回原 id，不写 supersedes。"""
    world.add("old", "qdrant listens on 6333", kind="fact", source="distilled_fact")

    stored = bg._store_fact(
        "global",
        "global",
        None,
        consolidate_lib.Action("add", "fact", "QDRANT   listens on 6333"),
        "ep1",
        sources=("qdrant listens on 6333",),
    )

    assert stored == "old"
    assert world.memory.add_calls == []
    assert "supersedes" not in world.points["old"]
    assert "superseded_by" not in world.points["old"]
    assert "invalid_at" not in world.points["old"]


def test_store_fact_still_writes_when_only_a_core_slot_has_the_text(world: World) -> None:
    """核心槽拥有同一正文时 fact 照写，核心槽不被标失效。"""
    world.add(
        "core1",
        "use redis for the queue",
        user_id="global",
        core=True,
        core_slot="who",
        source="core",
        kind="episode",
    )

    stored = bg._store_fact(
        "global",
        "global",
        None,
        consolidate_lib.Action("add", "fact", "use redis for the queue"),
        "ep2",
        sources=("use redis for the queue",),
    )

    assert stored
    assert stored != "core1"
    assert world.points[stored]["kind"] == consolidate_lib.KIND_FACT
    assert "invalid_at" not in world.points["core1"]
    assert "superseded_by" not in world.points["core1"]


def test_store_fact_still_writes_when_only_a_daily_summary_has_the_text(world: World) -> None:
    """日终摘要拥有同一正文时 fact 照写，摘要不被标失效。"""
    world.add(
        "sum1",
        "the queue moved to redis",
        user_id="global",
        source="daily_summary",
        category="summary",
        kind="episode",
        summary_date="2026-12-07",
    )

    stored = bg._store_fact(
        "global",
        "global",
        None,
        consolidate_lib.Action("add", "fact", "the queue moved to redis"),
        "ep3",
        sources=("the queue moved to redis",),
    )

    assert stored
    assert stored != "sum1"
    assert world.points[stored]["kind"] == consolidate_lib.KIND_FACT
    assert "invalid_at" not in world.points["sum1"]


def test_store_fact_ignores_a_document_point_with_the_same_text(world: World) -> None:
    """`source=document` 的同文点既阻止不了 fact 写入，也不会被标失效。"""
    world.add(
        "doc1",
        "the runbook says restart the service",
        user_id="global",
        source="document",
        kind="episode",
        document_path="docs/runbook.md",
    )

    stored = bg._store_fact(
        "global",
        "global",
        None,
        consolidate_lib.Action("add", "fact", "the runbook says restart the service"),
        "ep4",
        sources=("the runbook says restart the service",),
    )

    assert stored
    assert stored != "doc1"
    assert world.points[stored]["kind"] == consolidate_lib.KIND_FACT
    assert "invalid_at" not in world.points["doc1"]
    assert "superseded_by" not in world.points["doc1"]


def test_daily_summary_overwrites_the_same_day_without_superseding_a_fact(world: World) -> None:
    """日终摘要仍按 summary_date 覆盖当天那条，不取代 fact，也不取代核心槽。"""
    world.add(
        "sum1",
        "yesterday digest",
        user_id="global",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
        kind="episode",
    )
    world.add("fact1", "a fact about the digest", kind="fact", source="distilled_fact")
    world.add("core1", "identity pin", core=True, core_slot="who", source="core")
    batch = {"user_id": "global", "label": "global", "existing_id": "sum1", "items": []}

    stored = bg._store_summary(batch, "today digest", date(2026, 12, 7))

    assert stored == "sum1"
    assert world.memory.add_calls == []
    assert [call["memory_id"] for call in world.memory.update_calls] == ["sum1"]
    assert world.points["sum1"]["summary_date"] == "2026-12-07"
    for untouched in ("fact1", "core1"):
        assert "invalid_at" not in world.points[untouched]
        assert "superseded_by" not in world.points[untouched]


def test_store_fact_without_a_vector_skips_cosine_and_embeds_nothing(world: World) -> None:
    """没有向量就不做余弦比较，也不新增嵌入调用；0.92 的近重阈值不变。"""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a missing vector must not reach the cosine path")

    embeds: list[str] = []
    world.memory.vector_store.search = refuse  # type: ignore[method-assign]
    world.qdrant.retrieve = refuse  # type: ignore[method-assign]
    world.memory.embedding_model.embed = (  # type: ignore[method-assign]
        lambda text, action: embeds.append(text) or [0.1] * rt.EMBED_DIMS
    )

    stored = bg._store_fact(
        "global",
        "global",
        None,
        consolidate_lib.Action("add", "fact", "tls certs live in certs"),
        "ep5",
        sources=("tls certs live in certs",),
    )

    assert stored
    assert embeds == []
    assert world.points[stored]["norm_hash"] == rt._text_digest("tls certs live in certs")
    assert rt.DEDUPE_COSINE == 0.92
    assert ai_memory_write._find_near_duplicate(["global"], None) is None


# --- 检索只排 fact 层 ------------------------------------------------------
# 过滤核心槽与摘要的那一步在 live 代码里还没有（`_skip_for_retrieval` 不带这条例外，
# `memory_search` 也不在排序截断前丢弃这两层）。下面几条测的是清单要求保留的行为：
# 显式 category=summary 仍返回摘要、memory_list 仍列这两层、图的 related 本次不改。


def test_summary_category_search_still_returns_a_daily_summary(world: World) -> None:
    world.add(
        "sum1",
        "the digest mentions qdrant",
        user_id="global",
        source="daily_summary",
        category="summary",
        kind="episode",
        summary_date="2026-12-07",
        score=0.9,
    )

    result = ai_memory_search.memory_search("digest", mode="semantic", category="summary", limit=10)

    assert [item["id"] for item in result["results"]] == ["sum1"]


def test_memory_list_still_lists_core_slots_and_daily_summaries(world: World) -> None:
    world.add(
        "core1",
        "always answer in Chinese",
        user_id="global",
        core=True,
        core_slot="who",
        source="core",
        kind="episode",
    )
    world.add(
        "sum1",
        "the digest mentions qdrant",
        user_id="global",
        source="daily_summary",
        category="summary",
        kind="episode",
        summary_date="2026-12-07",
    )
    world.add("fact1", "qdrant listens on 6333", kind="fact", source="distilled_fact")

    listed = ai_memory_search.memory_list(limit=10)

    assert {"core1", "sum1", "fact1"}.issubset({item["id"] for item in listed["results"]})


def test_graph_related_is_unchanged_and_a_graph_core_still_reaches_search(world: World) -> None:
    """图的 `related` 本次不改：图来源的核心槽和摘要仍按现有规则出现在 related 里。"""
    world.add("p1", "qdrant listens on 6333", kind="fact", source="distilled_fact", score=0.9)
    world.add("core1", "identity pin", core=True, core_slot="who", source="core")
    world.add(
        "sum1",
        "digest text",
        user_id="global",
        source="daily_summary",
        category="summary",
        summary_date="2026-12-07",
    )
    world.graph.related = ["core1", "sum1"]

    result = ai_memory_search.memory_search("qdrant", mode="semantic")

    assert [item["id"] for item in result["related"]] == ["core1", "sum1"]
    assert all(item["sources"] == ["graph"] for item in result["related"])
    assert [item["id"] for item in result["results"]] == ["p1"]


# --- brief 返回前折叠 ------------------------------------------------------
# 折叠（同键 fact 移入 folded_ids、余弦 0.94 合并、按折叠后数量报 total）在 live
# 代码里还没有实现。下面几条断言的是清单同一节里现在已经成立、且不能被折叠改坏的部分。


def test_brief_keeps_each_fact_text_once_next_to_the_core_slot(world: World) -> None:
    """同一条响应里同一事实的正文只出现一次（这里是核心槽那一份）。"""
    world.add(
        "core1",
        "always answer in Chinese",
        user_id="global",
        core=True,
        core_slot="who",
        source="core",
        category="preference",
    )
    world.add(
        "f1",
        "always answer in Chinese",
        kind="fact",
        source="distilled_fact",
        category="preference",
    )

    brief = ai_memory_search.memory_brief(limit=10)
    texts = [item["memory"] for item in brief["core"]]
    texts.extend(item["memory"] for item in brief["memories"])

    assert texts.count("always answer in Chinese") == 1


def test_brief_memories_exclude_daily_summaries(world: World) -> None:
    """`memories` 不含 `daily_summary`；`memory_list` 仍读得到它。"""
    world.add(
        "sum1",
        "the digest mentions qdrant",
        user_id="global",
        source="daily_summary",
        category="summary",
        kind="episode",
        summary_date="2026-12-07",
    )
    world.add("fact1", "qdrant listens on 6333", kind="fact", source="distilled_fact")

    brief = ai_memory_search.memory_brief(limit=10)

    assert "sum1" not in {item["id"] for item in brief["memories"]}
    assert "sum1" in {item["id"] for item in ai_memory_search.memory_list(limit=10)["results"]}


def test_brief_without_qdrant_still_returns_the_key_core_slot(world: World) -> None:
    """没有 Qdrant 时 brief 仍正常返回核心槽，只是没有普通记忆。"""
    world.add(
        "core1",
        "always answer in Chinese",
        user_id="global",
        core=True,
        core_slot="who",
        source="core",
    )
    world.add("fact1", "qdrant listens on 6333", kind="fact", source="distilled_fact")
    rt.QDRANT_CLIENT = None

    brief = ai_memory_search.memory_brief(limit=10)

    assert brief["ok"] is True
    assert [item["id"] for item in brief["core"]] == ["core1"]
    assert brief["memories"] == []
    assert brief["total"] == 0
