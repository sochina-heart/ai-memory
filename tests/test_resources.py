"""Parsing and thresholds for the load probe used by the backup scheduler."""

import pytest

from app import resources

STAT = """cpu  100 0 100 800 0 0 0 0 0 0
cpu0 50 0 50 400 0 0 0 0 0 0
intr 1 2 3
"""

MEMINFO = """MemTotal:       1000000 kB
MemFree:         100000 kB
MemAvailable:    250000 kB
Buffers:          50000 kB
Cached:          100000 kB
"""


def test_parse_cpu_times_uses_the_aggregate_line() -> None:
    busy, total = resources.parse_cpu_times(STAT)
    assert (busy, total) == (200, 1000)


def test_parse_cpu_times_requires_a_cpu_line() -> None:
    with pytest.raises(ValueError, match="cpu"):
        resources.parse_cpu_times("intr 1 2 3\n")


def test_memory_percent_uses_mem_available() -> None:
    assert resources.memory_percent(MEMINFO) == 75.0


def test_memory_percent_falls_back_to_free_plus_cache() -> None:
    without_available = "\n".join(
        line for line in MEMINFO.splitlines() if not line.startswith("MemAvailable")
    )
    assert resources.memory_percent(without_available) == 75.0


def test_memory_percent_requires_mem_total() -> None:
    with pytest.raises(ValueError, match="MemTotal"):
        resources.memory_percent("MemFree: 10 kB\n")


def test_cpu_percent_returns_zero_when_the_counter_does_not_move(tmp_path) -> None:
    stat = tmp_path / "stat"
    stat.write_text(STAT)
    assert resources.cpu_percent(0.0, path=stat) == 0.0


def test_load_allows_compares_both_thresholds(tmp_path, monkeypatch) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(MEMINFO)  # 75% of memory in use
    monkeypatch.setattr(resources, "MEMINFO", meminfo)

    monkeypatch.setattr(resources, "cpu_percent", lambda interval: 10.0)
    assert resources.load_allows(50.0, 80.0) is True

    monkeypatch.setattr(resources, "cpu_percent", lambda interval: 80.0)
    assert resources.load_allows(50.0, 80.0) is False

    monkeypatch.setattr(resources, "cpu_percent", lambda interval: 10.0)
    assert resources.load_allows(50.0, 70.0) is False


def test_load_allows_returns_none_when_proc_is_unreadable(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(resources, "MEMINFO", tmp_path / "missing")
    monkeypatch.setattr(resources, "cpu_percent", lambda interval: 1.0)
    assert resources.load_allows(50.0, 50.0) is None
