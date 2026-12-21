"""Read CPU and memory pressure from /proc without extra dependencies.

The backup scheduler skips a catch-up run while the machine is busy, so these
probes stay tiny and degrade to `None` instead of raising when /proc is absent.
"""

from __future__ import annotations

import time
from pathlib import Path

STAT = Path("/proc/stat")
MEMINFO = Path("/proc/meminfo")


def parse_cpu_times(text: str) -> tuple[int, int]:
    """(busy, total) jiffies from the aggregate `cpu` line of /proc/stat."""
    for line in text.splitlines():
        if not line.startswith("cpu "):
            continue
        fields = [int(value) for value in line.split()[1:]]
        if len(fields) < 4:
            break
        total = sum(fields)
        idle = fields[3] + (fields[4] if len(fields) > 4 else 0)  # idle + iowait
        return total - idle, total
    raise ValueError("/proc/stat has no cpu line")


def parse_meminfo(text: str) -> tuple[int, int]:
    """(total_kb, available_kb). Buffers and cache count as available when needed."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0])
    total = values.get("MemTotal", 0)
    if not total:
        raise ValueError("/proc/meminfo has no MemTotal")
    available = values.get("MemAvailable")
    if available is None:
        available = (
            values.get("MemFree", 0)
            + values.get("Buffers", 0)
            + values.get("Cached", 0)
            + values.get("SReclaimable", 0)
        )
    return total, available


def memory_percent(text: str) -> float:
    total, available = parse_meminfo(text)
    used = max(0, total - available)
    return round(100.0 * used / total, 1)


def cpu_percent(interval: float = 1.0, *, path: Path | None = None) -> float:
    source = path or STAT
    busy_before, total_before = parse_cpu_times(source.read_text())
    time.sleep(interval)
    busy_after, total_after = parse_cpu_times(source.read_text())
    total = total_after - total_before
    if total <= 0:
        return 0.0
    return round(100.0 * (busy_after - busy_before) / total, 1)


def load_allows(
    max_cpu: float = 50.0,
    max_mem: float = 50.0,
    *,
    interval: float = 1.0,
) -> bool | None:
    """True when CPU and memory are both below the limits, None when unreadable."""
    try:
        cpu = cpu_percent(interval)
        memory = memory_percent(MEMINFO.read_text())
    except (OSError, ValueError):
        return None
    return cpu < max_cpu and memory < max_mem
