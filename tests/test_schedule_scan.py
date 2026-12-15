"""补蒸馏与自动复查的滚动范围。

每轮维护只读几页，凑满就停在页首，空页就往后推；自动复查先看没有 `evolved_on`
的事实，翻空后才按时间游标读已盖章的。这里只覆盖滚动边界，不调模型、不连真
Qdrant。
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime
from tests import marks
from tests.fakes import World

ALICE = marks.test_user("alice")
BOB = marks.test_user("bob")


def _fact(world: World, point_id: str, text: str, user_id: str = ALICE, **extra: Any) -> str:
    return world.add(point_id, text, user_id=user_id, kind="fact", category="fact", **extra)


# --- 补蒸馏 ---------------------------------------------------------------


def test_backfill_skips_a_thousand_facts_in_one_page(world: World) -> None:
    """事实来源在服务端就被滤掉，不该让每轮维护把它们捞回来再丢。"""
    for index in range(1000):
        _fact(world, f"fact{index}", f"distilled fact {index}", source="distilled_fact")
    world.add("ep1", "raw episode waiting for distill", user_id=ALICE, kind="episode")

    assert bg._backfill_ids(1) == [(ALICE, "ep1")]
    assert world.qdrant.scrolls == 1


def test_backfill_returns_only_the_unstamped_episode(world: World) -> None:
    world.add(
        "done1",
        "already distilled once",
        user_id=ALICE,
        kind="episode",
        distilled_on="2026-01-01T00:00:00+00:00",
    )
    world.add("open1", "still raw episode", user_id=ALICE, kind="episode")
    world.add(
        "done2",
        "already distilled twice",
        user_id=ALICE,
        kind="episode",
        distilled_on="2026-01-02T00:00:00+00:00",
    )

    assert bg._backfill_ids(10) == [(ALICE, "open1")]
    assert world.qdrant.scrolls == 1


def test_backfill_advances_past_a_page_of_uppercase_workflow(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """大写 W 过得了 Qdrant 过滤，过不了 Python 的类别判断；空页要继续往后看。"""
    monkeypatch.setattr(bg, "_MAINTENANCE_PAGE", 2)
    monkeypatch.setattr(bg, "_BACKFILL_SCROLL_PAGES", 1)
    world.add("wf1", "workflow step one", user_id=ALICE, kind="episode", category="Workflow")
    world.add("wf2", "workflow step two", user_id=ALICE, kind="episode", category="Workflow")
    world.add("ep1", "plain episode after the workflows", user_id=ALICE, kind="episode")

    assert bg._backfill_ids(4) == []
    assert ai_memory_runtime._BACKFILL_SCROLL_OFFSET is not None

    assert bg._backfill_ids(4) == [(ALICE, "ep1")]


def test_backfill_keeps_the_page_start_when_the_limit_is_filled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一页上有两条待蒸馏时，下一轮要在这页开头重看刚盖过章的那条。"""
    monkeypatch.setattr(bg, "_MAINTENANCE_PAGE", 2)
    monkeypatch.setattr(bg, "_BACKFILL_SCROLL_PAGES", 1)
    world.add("ep1", "first raw episode", user_id=ALICE, kind="episode")
    world.add("ep2", "second raw episode", user_id=ALICE, kind="episode")

    assert bg._backfill_ids(1) == [(ALICE, "ep1")]
    assert ai_memory_runtime._BACKFILL_SCROLL_OFFSET is None
    world.points["ep1"]["distilled_on"] = "2026-01-01T00:00:00+00:00"

    assert bg._backfill_ids(1) == [(ALICE, "ep2")]


def test_backfill_keeps_the_offset_when_scroll_fails(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(ai_memory_runtime, "_BACKFILL_SCROLL_OFFSET", 5)
    world.qdrant.fail_scroll = True
    caplog.set_level(logging.DEBUG, logger=ai_memory_runtime.logger.name)

    assert bg._backfill_ids(1) == []
    assert ai_memory_runtime._BACKFILL_SCROLL_OFFSET == 5
    assert "backfill scroll failed" in caplog.text


# --- 自动复查 -------------------------------------------------------------


def test_evolve_reads_stamped_facts_oldest_first(world: World) -> None:
    _fact(
        world,
        "recent",
        "recent fact",
        ALICE,
        source="distilled_fact",
        evolved_on="2024-01-01T00:00:00+00:00",
    )
    _fact(
        world,
        "older",
        "older fact",
        BOB,
        source="distilled_fact",
        evolved_on="2020-01-01T00:00:00+00:00",
    )

    assert bg._evolution_batch(1) == [(BOB, "older")]
    assert world.qdrant.scrolls == 2


def test_evolve_prefers_unstamped_facts(world: World) -> None:
    _fact(world, "fresh", "never reviewed fact", ALICE)
    _fact(world, "stamped", "reviewed long ago", ALICE, evolved_on="2010-01-01T00:00:00+00:00")

    assert bg._evolution_batch(1) == [(ALICE, "fresh")]
    assert world.qdrant.scrolls == 1


def test_evolve_takes_a_full_limit_from_one_unstamped_page(world: World) -> None:
    for index in range(1000):
        _fact(world, f"fact{index}", f"never reviewed fact {index}")

    result = bg._evolution_batch(4)

    assert [memory_id for _user, memory_id in result] == ["fact0", "fact1", "fact2", "fact3"]
    assert world.qdrant.scrolls == 1


def test_evolve_breaks_ties_by_scroll_order(world: World) -> None:
    stamp = "2020-01-01T00:00:00+00:00"
    _fact(world, "first", "alice fact", ALICE, evolved_on=stamp)
    _fact(world, "second", "bob fact", BOB, evolved_on=stamp)

    assert bg._evolution_batch(1) == [(ALICE, "first")]


def test_evolve_falls_back_to_a_full_scan_when_order_by_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fact(world, "older", "alice old fact", ALICE, evolved_on="2020-01-01T00:00:00+00:00")
    _fact(world, "newer", "bob new fact", BOB, evolved_on="2024-01-01T00:00:00+00:00")
    original = world.qdrant.scroll

    def scroll(**kwargs: Any) -> Any:
        if kwargs.get("order_by") is not None:
            raise RuntimeError("no datetime index")
        return original(**kwargs)

    monkeypatch.setattr(world.qdrant, "scroll", scroll)

    assert bg._evolution_batch(1) == [(ALICE, "older")]
    assert bg._evolve_order_broken is True


def test_evolve_does_not_scan_stamped_facts_while_unstamped_remain(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """隐藏的待复查事实也占页；这一轮只翻完未盖章集合，不碰已盖章集合。"""
    monkeypatch.setattr(bg, "_MAINTENANCE_PAGE", 2)
    monkeypatch.setattr(bg, "_EVOLVE_SCROLL_PAGES", 1)
    _fact(world, "gone1", "superseded fact one", ALICE, superseded_by="live")
    _fact(world, "gone2", "superseded fact two", ALICE, superseded_by="live")
    _fact(world, "live", "still active fact", ALICE)

    assert bg._evolution_batch(4) == []
    assert world.qdrant.scrolls == 1

    assert bg._evolution_batch(4) == [(ALICE, "live")]


def test_evolve_resumes_stamped_facts_from_the_last_seen_stamp(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bg, "_MAINTENANCE_PAGE", 2)
    monkeypatch.setattr(bg, "_EVOLVE_SCROLL_PAGES", 1)
    _fact(
        world,
        "gone1",
        "superseded fact one",
        ALICE,
        evolved_on="2020-01-01T00:00:00+00:00",
        superseded_by="live",
    )
    _fact(
        world,
        "gone2",
        "superseded fact two",
        ALICE,
        evolved_on="2021-01-01T00:00:00+00:00",
        superseded_by="live",
    )
    _fact(world, "live", "still active fact", ALICE, evolved_on="2022-01-01T00:00:00+00:00")

    assert bg._evolution_batch(4) == []
    assert ai_memory_runtime._EVOLVE_STAMPED_AFTER == "2021-01-01T00:00:00+00:00"

    assert bg._evolution_batch(4) == [(ALICE, "live")]
    assert ai_memory_runtime._EVOLVE_STAMPED_AFTER is None
