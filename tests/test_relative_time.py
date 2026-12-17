"""Coverage for O7: relative phrases become a fact's `expiration_date`.

`relative_expiration` is a pure function on `app.policy`. Distill cases reuse the
`world` fixture from `tests/fakes.py`: a fake LLM returns one FACT line, and no
Qdrant server, embedding model, answer model, or corpus is involved.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from app import ai_memory_background, ai_memory_mcp, consolidate, policy
from tests.fakes import World

ANCHOR = datetime(2026, 12, 7, 9, 30, tzinfo=UTC)


# --- pure parser -----------------------------------------------------------


def test_relative_phrases_start_from_the_anchor_calendar_day() -> None:
    assert policy.relative_expiration("明天出发", ANCHOR) == "2026-12-08"
    assert policy.relative_expiration("下个月续费", ANCHOR) == "2027-01-07"
    for today in ("今天开会", "今日开会"):
        assert policy.relative_expiration(today, ANCHOR) == "2026-12-07"
    for tomorrow in ("明日出发", "明天出发"):
        assert policy.relative_expiration(tomorrow, ANCHOR) == "2026-12-08"
    assert policy.relative_expiration("后天回来", ANCHOR) == "2026-12-09"
    # Seven days, not "next Monday": from a Wednesday the two differ.
    assert policy.relative_expiration("下周复查", ANCHOR) == "2026-12-14"
    wednesday = datetime(2026, 12, 9, 9, 30, tzinfo=UTC)
    assert policy.relative_expiration("下周复查", wednesday) == "2026-12-16"
    # The anchor's own calendar day counts. At 00:30 in +09:00 it is still
    # 2026-12-06 in UTC, so converting would give the wrong answer.
    tokyo_midnight = datetime(2026, 12, 7, 0, 30, tzinfo=timezone(timedelta(hours=9)))
    assert tokyo_midnight.astimezone(UTC).date().isoformat() == "2026-12-06"
    assert policy.relative_expiration("明天出发", tokyo_midnight) == "2026-12-08"


def test_month_shift_clamps_to_the_shorter_month() -> None:
    for day, expected in (
        ("2026-01-31", "2026-02-28"),
        ("2024-01-31", "2024-02-29"),
        ("2026-03-31", "2026-04-30"),
    ):
        anchor = datetime.fromisoformat(day).replace(tzinfo=UTC)
        assert policy.relative_expiration("下个月续费", anchor) == expected
        assert policy.relative_expiration("下月续费", anchor) == expected


def test_day_count_phrases_keep_only_valid_counts() -> None:
    assert policy.relative_expiration("3天后复查", ANCHOR) == "2026-12-10"
    assert policy.relative_expiration("3天以后复查", ANCHOR) == "2026-12-10"
    assert policy.relative_expiration("365天后复查", ANCHOR) == "2027-12-07"
    assert policy.relative_expiration("0天后复查", ANCHOR) is None
    assert policy.relative_expiration("400天后复查", ANCHOR) is None
    assert policy.relative_expiration("3 天后复查", ANCHOR) is None
    # An out-of-range count does not cancel another phrase in the same sentence.
    assert policy.relative_expiration("400天后明天出发", ANCHOR) == "2026-12-08"


def test_earliest_phrase_wins_regardless_of_word_order() -> None:
    assert policy.relative_expiration("明天出发，下周回来", ANCHOR) == "2026-12-08"
    assert policy.relative_expiration("下周回来，明天出发", ANCHOR) == "2026-12-08"


def test_unknown_text_or_a_bad_anchor_returns_none() -> None:
    assert policy.relative_expiration("随便记一句", ANCHOR) is None
    assert policy.relative_expiration("", ANCHOR) is None
    assert policy.relative_expiration("明天出发", None) is None
    assert policy.relative_expiration("明天出发", datetime(2026, 12, 7, 9, 30)) is None


# --- distill ---------------------------------------------------------------


def _facts(world: World) -> dict[str, dict[str, object]]:
    return {
        str(payload["data"]): payload
        for payload in world.points.values()
        if payload.get("kind") == consolidate.KIND_FACT
    }


def test_distill_stores_the_relative_date_on_the_new_fact(world: World) -> None:
    world.add(
        "ep1",
        "明天出发去杭州",
        kind="episode",
        category="fact",
        created_at="2026-12-07T03:00:00+00:00",
    )
    world.memory.llm.responses = ["FACT fact 明天出发去杭州"]

    counts = ai_memory_mcp._distill_group("global", ["ep1"])

    assert counts["facts"] == 1
    fact = _facts(world)["明天出发去杭州"]
    assert fact["expiration_date"] == "2026-12-08"
    assert fact["episode_id"] == "ep1"
    added = next(call for call in world.memory.add_calls if call["text"] == "明天出发去杭州")
    assert added["expiration_date"] == "2026-12-08"
    assert added["metadata"]["expiration_date"] == "2026-12-08"


def test_distill_leaves_the_episode_payload_and_its_own_date_alone(world: World) -> None:
    world.add(
        "ep1",
        "明天交周报",
        kind="episode",
        category="fact",
        created_at="2026-12-07T03:00:00+00:00",
        expiration_date="2027-05-05",
    )
    world.add(
        "ep2",
        "后天做体检",
        kind="episode",
        category="fact",
        created_at="2026-12-07T03:00:00+00:00",
    )
    world.memory.llm.responses = ["FACT fact 明天交周报\nFACT fact 后天做体检"]

    counts = ai_memory_mcp._distill_group("global", ["ep1", "ep2"])

    assert counts["facts"] == 2
    facts = _facts(world)
    assert facts["明天交周报"]["expiration_date"] == "2026-12-08"
    assert facts["后天做体检"]["expiration_date"] == "2026-12-09"
    # The caller's own date on the episode survives untouched.
    assert world.points["ep1"]["expiration_date"] == "2027-05-05"
    # An episode without a date does not gain one from distill.
    assert "expiration_date" not in world.points["ep2"]


# --- commands and paths ----------------------------------------------------


def test_commands_and_paths_never_get_an_expiration(world: World) -> None:
    for text in ("git push 明天", "/srv/data/明天.md"):
        assert policy.looks_like_command(text) is True
        action = consolidate.Action("add", "fact", text)
        assert ai_memory_background._store_fact("global", "global", None, action, "ep1") == ""
    by_category = consolidate.Action("add", "command", "明天发布版本")
    assert ai_memory_background._store_fact("global", "global", None, by_category, "ep1") == ""
    assert world.memory.add_calls == []
    assert world.points == {}


# --- reusing an existing fact id -------------------------------------------


def _store(world: World, text: str, expiration: str | None) -> str:
    return ai_memory_background._store_fact(
        "global",
        "global",
        None,
        consolidate.Action("add", "fact", text),
        "ep1",
        sources=[text],
        episode_ids=["ep2"],
        expiration_date=expiration,
    )


def test_reusing_a_fact_id_only_tightens_its_expiration(world: World) -> None:
    today = datetime.now(UTC).date()

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    world.add("fill", "明天体检", kind="fact", source="distilled_fact")
    assert _store(world, "明天体检", day(10)) == "fill"
    assert world.points["fill"]["expiration_date"] == day(10)

    world.add(
        "tighten",
        "后天发布",
        kind="fact",
        source="distilled_fact",
        expiration_date=day(20),
    )
    assert _store(world, "后天发布", day(2)) == "tighten"
    assert world.points["tighten"]["expiration_date"] == day(2)

    world.add(
        "same",
        "下周复查",
        kind="fact",
        source="distilled_fact",
        expiration_date=day(5),
    )
    assert _store(world, "下周复查", day(5)) == "same"
    assert world.points["same"]["expiration_date"] == day(5)

    world.add(
        "later",
        "明天开工",
        kind="fact",
        source="distilled_fact",
        expiration_date=day(20),
    )
    assert _store(world, "明天开工", day(30)) == "later"
    assert world.points["later"]["expiration_date"] == day(20)

    world.add(
        "odd",
        "下个月搬家",
        kind="fact",
        source="distilled_fact",
        expiration_date="2026/12/08",
    )
    assert _store(world, "下个月搬家", day(40)) == "odd"
    assert world.points["odd"]["expiration_date"] == "2026/12/08"

    # Reuse keeps the same point: nothing new is written.
    assert world.memory.add_calls == []


# --- existing expiry behaviour ---------------------------------------------


def test_an_expired_fact_leaves_brief_and_search_but_stays_readable(world: World) -> None:
    world.add("stale", "launch note for the old port", score=0.9, expiration_date="2020-01-02")
    world.add("live", "launch note for the new port", score=0.6)

    brief = ai_memory_mcp.memory_brief()
    found = ai_memory_mcp.memory_search("launch note")
    got = ai_memory_mcp.memory_get("stale")

    assert [item["id"] for item in brief["memories"]] == ["live"]
    assert [item["id"] for item in found["results"]] == ["live"]
    assert got["active"] is False
    assert got["memory"]["memory"] == "launch note for the old port"
