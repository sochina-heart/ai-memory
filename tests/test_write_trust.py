"""Writer trust tiers: staging on write, promotion on restate, hidden on read."""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_reflect, ai_memory_search, ai_memory_write, consolidate, policy
from tests.fakes import World

PLAIN = "the queue moved to redis"
HIGH = frozenset(policy.TRUST_HIGH_BUILTIN)
LOW = frozenset(policy.TRUST_LOW_BUILTIN)


# --- 分档纯函数 ------------------------------------------------------------


def test_trust_tier_uses_default_for_blank_writers() -> None:
    assert policy.trust_tier("", high=HIGH, low=LOW, default="low") == "low"
    assert policy.trust_tier("   ", high=HIGH, low=LOW, default="high") == "high"
    assert policy.trust_tier(None, high=HIGH, low=LOW, default="low") == "low"
    assert policy.trust_tier("", high=HIGH, low=LOW, default="bogus") == "normal"


def test_trust_tier_builtin_high_low_and_unlisted() -> None:
    for name in ("hook", "Hook", "untrusted"):
        assert policy.trust_tier(name, high=HIGH, low=LOW) == "low"
    for name in ("user", "operator", "dashboard"):
        assert policy.trust_tier(name, high=HIGH, low=LOW) == "high"
    assert policy.trust_tier("someone-else", high=HIGH, low=LOW) == "normal"


def test_trust_tier_low_list_wins_over_high() -> None:
    high = HIGH | {"shared"}
    low = LOW | {"shared"}

    assert policy.trust_tier("SHARED", high=high, low=low) == "low"


def test_parse_trust_names_splits_trims_ignores_case_and_caps_length() -> None:
    raw = " Alpha , , beta ," + "x" * 70 + " , Hooked "

    names = policy.parse_trust_names(raw)

    assert names == {"alpha", "beta", "x" * 64, "hooked"}
    assert policy.parse_trust_names(None) == frozenset()
    assert policy.parse_trust_names("  , , ") == frozenset()


def test_parse_trust_default_validates_the_environment_value() -> None:
    assert policy.parse_trust_default(None) == "normal"
    assert policy.parse_trust_default("  ") == "normal"
    for tier in policy.TRUST_TIERS:
        assert policy.parse_trust_default(tier.upper()) == tier

    with pytest.raises(RuntimeError) as excinfo:
        policy.parse_trust_default("sometimes")

    message = str(excinfo.value)
    assert "AI_MEMORY_TRUST_DEFAULT" in message
    assert "sometimes" in message


def test_stages_for_trust_only_stages_plain_low_trust_writes() -> None:
    plain = {"data": PLAIN, "category": "fact", "source": "distilled_fact"}
    excluded = [
        {"data": PLAIN, "source": "document"},
        {"data": PLAIN, "source": "daily_summary"},
        {"data": PLAIN, "category": "command"},
        {"data": PLAIN, "category": "summary"},
        {"data": PLAIN, "core": True, "core_slot": "who"},
        {"data": "systemctl restart ai-memory", "category": "fact"},
        {"data": "/srv/data/backups", "category": "fact"},
    ]

    assert policy.stages_for_trust("low", plain) is True
    for payload in excluded:
        assert policy.stages_for_trust("low", payload) is False
    for tier in ("high", "normal"):
        assert policy.stages_for_trust(tier, plain) is False


# --- 写入 ------------------------------------------------------------------


def test_low_writer_stages_a_plain_fact_and_keeps_the_original_case(world: World) -> None:
    result = ai_memory_write.memory_add(PLAIN, provenance_writer="Hook")

    memory_id = result["added"][0]["id"]
    point = world.points[memory_id]
    assert point["staging"] is True
    assert point["staging_reason"] == policy.STAGING_LOW_TRUST
    assert point["provenance_writer"] == "Hook"


@pytest.mark.parametrize("writer", [None, "user", "Dashboard"])
def test_high_and_default_writers_do_not_stage(world: World, writer: str | None) -> None:
    result = ai_memory_write.memory_add(PLAIN, provenance_writer=writer)

    point = world.points[result["added"][0]["id"]]
    assert "staging" not in point
    assert "staging_reason" not in point


def test_low_writer_does_not_stage_excluded_layers(world: World) -> None:
    cases = [
        {"text": "systemctl restart ai-memory", "kwargs": {}},
        {"text": "/srv/data/backups", "kwargs": {}},
        {"text": "document prose about the queue", "kwargs": {"source": "document"}},
        {"text": "command prose about the queue", "kwargs": {"category": "command"}},
        {"text": "summary prose about the queue", "kwargs": {"category": "summary"}},
    ]
    for case in cases:
        result = ai_memory_write.memory_add(
            case["text"], provenance_writer="hook", **case["kwargs"]
        )
        point = world.points[result["added"][0]["id"]]
        assert "staging" not in point
        assert "staging_reason" not in point


def test_low_writer_exact_duplicate_keeps_staging_and_minimal_deduped(world: World) -> None:
    first = ai_memory_write.memory_add(PLAIN, provenance_writer="hook")
    memory_id = first["added"][0]["id"]

    second = ai_memory_write.memory_add(PLAIN, provenance_writer="hook")

    assert second["added"] == []
    assert second["deduped"] == [{"id": memory_id, "memory": PLAIN, "event": "DEDUPED"}]
    assert all(len(row) == 3 for row in second["deduped"])
    assert world.points[memory_id]["staging"] is True
    assert world.points[memory_id]["staging_reason"] == policy.STAGING_LOW_TRUST


@pytest.mark.parametrize("writer", ["user", None])
def test_normal_writer_restating_a_low_trust_sentence_promotes_it(
    world: World, writer: str | None
) -> None:
    first = ai_memory_write.memory_add(PLAIN, provenance_writer="hook")
    memory_id = first["added"][0]["id"]

    second = ai_memory_write.memory_add(PLAIN, provenance_writer=writer)

    assert second["deduped"][0]["id"] == memory_id
    assert "staging" not in world.points[memory_id]
    assert "staging_reason" not in world.points[memory_id]


def test_confidence_staging_is_not_promoted_by_a_normal_restatement(world: World) -> None:
    memory_id = world.add("conf1", PLAIN, staging=True, provenance_confidence=0.5, score=0.9)
    assert "staging_reason" not in world.points[memory_id]

    result = ai_memory_write.memory_add(PLAIN, provenance_writer="user")

    assert result["deduped"][0]["id"] == memory_id
    assert world.points[memory_id]["staging"] is True
    assert "staging_reason" not in world.points[memory_id]


@pytest.mark.parametrize(("confidence", "staged"), [(0.5, True), (0.9, False)])
def test_store_fact_staging_is_from_confidence_not_trust(
    world: World, monkeypatch: pytest.MonkeyPatch, confidence: float, staged: bool
) -> None:
    monkeypatch.setattr(bg.consolidate_lib, "fact_confidence", lambda *args, **kwargs: confidence)
    action = consolidate.Action(op="add", category="fact", text=PLAIN)

    stored = bg._store_fact("global", "global", None, action, "ep1", sources=(PLAIN,))

    assert stored
    point = world.points[stored]
    assert ("staging" in point) is staged
    assert "staging_reason" not in point
    assert "provenance_writer" not in point


# --- 读路径和晋升 ----------------------------------------------------------


def test_low_trust_staging_hides_from_brief_and_search(world: World) -> None:
    result = ai_memory_write.memory_add(PLAIN, provenance_writer="hook", provenance_confidence=0.9)
    memory_id = result["added"][0]["id"]
    world.scores[memory_id] = 0.9

    assert memory_id not in {
        item["id"] for item in ai_memory_search.memory_brief(limit=10)["memories"]
    }
    assert memory_id not in {
        item["id"] for item in ai_memory_search.memory_search(PLAIN, mode="semantic")["results"]
    }
    fetched = ai_memory_search.memory_get(memory_id)
    assert fetched["ok"] is True
    assert fetched["memory"]["staging"] is True
    assert fetched["memory"]["staging_reason"] == policy.STAGING_LOW_TRUST


def test_feedback_useful_clears_staging_reason(world: World) -> None:
    result = ai_memory_write.memory_add(PLAIN, provenance_writer="hook", provenance_confidence=0.5)
    memory_id = result["added"][0]["id"]

    verdict = ai_memory_reflect.memory_feedback(memory_id, verdict="useful")

    assert verdict["ok"] is True
    point = world.points[memory_id]
    assert "staging" not in point
    assert "staging_reason" not in point
    assert point["provenance_confidence"] >= 0.6


def test_reproduced_fact_clears_staging_reason(world: World) -> None:
    world.add(
        "f1",
        PLAIN,
        kind="fact",
        source="distilled_fact",
        staging=True,
        staging_reason=policy.STAGING_LOW_TRUST,
        provenance_confidence=0.5,
        episode_id="ep1",
    )
    action = consolidate.Action(op="add", category="fact", text=PLAIN)

    kept = bg._store_fact(
        "global",
        "global",
        None,
        action,
        "ep2",
        sources=(PLAIN,),
        episode_ids=("ep1", "ep2"),
    )

    assert kept == "f1"
    assert "staging" not in world.points["f1"]
    assert "staging_reason" not in world.points["f1"]


def test_quality_factor_ignores_trust_tier(world: World) -> None:
    baseline: dict[str, Any] = {"category": "fact", "kind": "fact"}

    assert policy.quality_factor(baseline) == policy.quality_factor(
        {
            **baseline,
            "provenance_writer": "hook",
            "staging": True,
            "staging_reason": policy.STAGING_LOW_TRUST,
        }
    )
