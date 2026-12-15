"""保护标记：冷藏/蒸馏/进化/清除都跳过受保护点，写入与公开字段带标记（2026-12-15 待生成清单）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from app import policy
from tests.fakes import World

# --- is_protected 取值 ----------------------------------------------------


@pytest.mark.parametrize("value", [True, "true", "yes", "1", " True ", "TRUE "])
def test_is_protected_truthy_values(value: Any) -> None:
    assert policy.is_protected({"protected": value}) is True


@pytest.mark.parametrize("value", [False, None, "false", "no", "0", "", 1, "nope"])
def test_is_protected_falsy_values(value: Any) -> None:
    assert policy.is_protected({"protected": value}) is False


def test_is_protected_missing_field() -> None:
    assert policy.is_protected({}) is False


# --- should_cold / _purge_candidate --------------------------------------


def test_should_cold_ignores_protected_even_when_old() -> None:
    old = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    base = {"updated_at": old}
    assert policy.should_cold(base, after_days=64) is True
    assert policy.should_cold({**base, "protected": True}, after_days=64) is False


def test_should_cold_keeps_core_and_hidden_rules() -> None:
    old = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    assert policy.should_cold({"updated_at": old, "core": True}, after_days=64) is False
    assert (
        policy.should_cold(
            {"updated_at": old, "superseded_by": "x", "invalid_at": old}, after_days=64
        )
        is False
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"expiration_date": "2020-01-01", "protected": True},
        {
            "superseded_by": "new",
            "invalid_at": "2020-01-01T00:00:00+00:00",
            "protected": True,
        },
    ],
)
def test_purge_candidate_skips_protected_expired_or_superseded(payload: dict[str, Any]) -> None:
    assert bg._purge_candidate(payload, now=datetime.now(UTC)) is False


def test_purge_candidate_still_purges_unprotected_expired() -> None:
    assert bg._purge_candidate({"expiration_date": "2020-01-01"}, now=datetime.now(UTC)) is True


# --- 蒸馏 / 进化 ----------------------------------------------------------


def test_distill_and_evolve_candidates_skip_protected() -> None:
    episode = {"kind": "episode", "data": "some original text", "protected": True}
    fact = {"kind": "fact", "data": "some fact", "protected": True}
    bg_payload = dict(episode)
    bg_payload.setdefault("memory", bg_payload["data"])

    assert bg._is_distill_episode(bg_payload) is False
    assert bg._evolve_candidate(fact) is False


def test_protected_original_with_distilled_stamp_is_not_redistilled() -> None:
    payload = {
        "kind": "episode",
        "data": "some original text",
        "memory": "some original text",
        "protected": True,
        "distilled_on": "2026-01-01T00:00:00+00:00",
    }
    # 已在蒸馏队列里的受保护原文按「不该蒸馏」处理，正文不会被改写。
    assert bg._is_distill_episode(payload) is False
    before = dict(payload)
    assert payload == before


def test_evolve_plan_does_not_supersede_a_protected_fact(world: World) -> None:
    world.add("f1", "Qdrant 走局域网", kind="fact", protected=True)
    world.memory.llm.responses = ["SUPERSEDE decision Qdrant 部署在 局域网 | Qdrant 走局域网"]
    counts = bg._evolve_group("global", ["f1"])
    assert counts["facts"] == 0
    assert world.memory.add_calls == []
    assert "invalid_at" not in world.points["f1"]


# --- memory_add / memory_update / 公开字段 --------------------------------


def test_memory_add_with_protected_marks_payload(world: World) -> None:
    result = write.memory_add("pinned note", protected=True)
    assert result["ok"] is True
    added = world.points[result["ids"][0]]
    assert added["protected"] is True

    plain = write.memory_add("ordinary note")
    assert "protected" not in world.points[plain["ids"][0]]


def test_memory_update_protected_only_succeeds_and_reindexes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "original text", user_id="global")
    upserted: list[Any] = []
    monkeypatch.setattr(
        rt.HYBRID_CACHE,
        "upsert",
        lambda user_id, point_id, text: upserted.append((user_id, point_id)),
    )

    result = write.memory_update("p1", protected=True)
    assert result["ok"] is True and result["protected"] is True
    payload = world.points["p1"]
    assert payload["protected"] is True
    assert payload["storage_tier"] == policy.STORAGE_HOT
    assert payload["data"] == "original text"  # 只改标记，不要求正文
    assert upserted == [("global", "p1")]  # 正文放回关键词索引


def test_memory_update_protected_false_clears_and_unset_leaves_alone(world: World) -> None:
    world.add("p1", "text", protected=True)
    cleared = write.memory_update("p1", protected=False)
    assert cleared["ok"] is True and cleared["protected"] is False
    assert world.points["p1"]["protected"] is False

    untouched = write.memory_update("p1", category="decision")
    assert untouched["ok"] is True and "protected" not in untouched
    assert world.points["p1"]["protected"] is False


def test_memory_update_rejects_non_bool_protected(world: World) -> None:
    world.add("p1", "text")
    result = write.memory_update("p1", protected="true")  # type: ignore[arg-type]
    assert result["ok"] is False
    assert "protected" in result["error"]


def test_public_fields_expose_protected_only_when_true() -> None:
    item = rt._payload_item("p1", None, {"protected": True, "data": "x"}, "global")
    assert item.get("protected") is True
    for value in (False, None):
        shown = rt._payload_item("p1", None, {"protected": value, "data": "x"}, "global")
        assert "protected" not in shown
    absent = rt._payload_item("p1", None, {"data": "x"}, "global")
    assert "protected" not in absent


def test_memory_get_public_field_exposes_protected(world: World) -> None:
    from app import ai_memory_search as search

    world.add("p1", "pinned note", protected=True)
    result = search.memory_get("p1")
    assert result["ok"] is True and result["memory"]["protected"] is True

    world.add("p2", "plain note")
    plain = search.memory_get("p2")
    assert "protected" not in plain["memory"]
