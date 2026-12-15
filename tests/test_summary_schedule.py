"""日终总结的时刻由 AI_MEMORY_SUMMARY_AT 决定，改完下一分钟生效。"""

from __future__ import annotations

from datetime import datetime

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt


def _slot(clock: tuple[int, int], now: datetime) -> datetime:
    original = rt.SUMMARY_AT
    try:
        rt.SUMMARY_AT = clock
        return bg._summary_slot(now)
    finally:
        rt.SUMMARY_AT = original


def _now(hour: int, minute: int) -> datetime:
    tz = datetime.now().astimezone().tzinfo
    return datetime(2026, 12, 13, hour, minute, tzinfo=tz)


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ((0, 0), (14, 0, 0)),  # 午夜已过，排明天
        ((23, 0), (13, 23, 0)),  # 今天还没到
        ((13, 30), (13, 13, 30)),  # 一分钟后
        ((12, 0), (14, 12, 0)),  # 已过，排明天
    ],
)
def test_slot_is_the_next_occurrence(
    clock: tuple[int, int], expected: tuple[int, int, int]
) -> None:
    slot = _slot(clock, _now(13, 0))
    assert (slot.day, slot.hour, slot.minute) == expected


def test_clock_equal_to_now_waits_for_tomorrow() -> None:
    assert _slot((13, 0), _now(13, 0)).day == 14
