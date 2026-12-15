from datetime import UTC, date, datetime, timedelta, timezone

from app.summary import (
    SummaryItem,
    build_prompt,
    choose_items,
    clean_summary_text,
    on_local_day,
    previous_local_day,
    seconds_until_local_midnight,
)

TZ = timezone(timedelta(hours=8))


def test_previous_local_day_and_wait_use_the_local_calendar() -> None:
    now = datetime(2026, 11, 29, 0, 30, tzinfo=TZ)

    assert previous_local_day(now) == date(2026, 11, 28)
    assert seconds_until_local_midnight(now) == 23.5 * 3600

    late = datetime(2026, 11, 29, 23, 0, tzinfo=TZ)
    assert seconds_until_local_midnight(late) == 3600


def test_on_local_day_accepts_an_update_that_lands_after_utc_midnight() -> None:
    # 2026-11-29 00:30 CST is still 2026-11-28 16:30 UTC.
    updated = datetime(2026, 11, 28, 16, 30, tzinfo=UTC)
    created = datetime(2026, 11, 1, tzinfo=UTC)

    assert on_local_day(created, updated, date(2026, 11, 29), tz=TZ)
    assert not on_local_day(created, updated, date(2026, 11, 28), tz=TZ)
    assert not on_local_day(None, None, date(2026, 11, 29), tz=TZ)


def test_choose_items_keeps_the_newest_and_drops_blanks() -> None:
    older = SummaryItem("fact", "旧的", datetime(2026, 11, 29, 1, tzinfo=TZ))
    newer = SummaryItem("decision", "新的决定", datetime(2026, 11, 29, 8, tzinfo=TZ))
    blank = SummaryItem("fact", "  ", datetime(2026, 11, 29, 9, tzinfo=TZ))

    chosen = choose_items([older, blank, newer], limit=1)

    assert chosen == [newer]


def test_prompt_keeps_identifiers_and_clean_text_rejects_the_sentinel() -> None:
    prompt = build_prompt(
        date(2026, 11, 29),
        "github.com/org/repo",
        [SummaryItem("decision", "Qdrant 端口 6333\n走局域网")],
    )

    assert "2026-11-29" in prompt
    assert "github.com/org/repo" in prompt
    assert "[decision] Qdrant 端口 6333 走局域网" in prompt
    assert clean_summary_text("```text\nNONE\n```") is None
    assert clean_summary_text("  决定改走局域网 6333。 ") == "决定改走局域网 6333。"
