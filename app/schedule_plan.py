"""Priority order and fixed stagger offsets for periodic jobs.

Several jobs share the same interval (for example the daily diagnostics and the
hourly checks). Without an offset they all become due on the same tick: the
heavy ones start together and several model/network/IO passes compete for the
same resources. Each interval-based job adds its own fixed offset after the
configured interval, ordered by priority: higher priority gets the earlier slot.
Fixed-clock jobs (daily summary at 00:00 and backup at 01:00) keep their own
wall-clock schedule.

The offset is intentionally part of the wait, not just a UI rounding: due
checks, the maintenance tick and the schedules page all read the same map.
"""

from __future__ import annotations

# Priority from high to low. Offsets are small compared with the interval but
# wide enough that the heavy daily/hourly passes do not start together.
PRIORITY: tuple[str, ...] = (
    "review",
    "backfill",
    "health_check",
    "eval_feedback",
    "triage",
    "tally",
    "evolve",
    "cold",
    "health_report",
    "dedupe_scan",
    "dedupe_review",
    "tag_suggest",
    "entity_align",
    "pii_suggest",
    "eval_recall",
    "eval_answer",
    "rewrite_eval",
    "injection_eval",
    "gap_cluster",
    "conflict_review",
    "workflow_review",
    "purge",
)

STAGGER_SECONDS: dict[str, float] = {
    "review": 0.0,
    "backfill": 60.0,
    "health_check": 120.0,
    "eval_feedback": 180.0,
    "triage": 240.0,
    "tally": 300.0,
    "evolve": 360.0,
    "cold": 420.0,
    "health_report": 480.0,
    "dedupe_scan": 540.0,
    "dedupe_review": 600.0,
    "tag_suggest": 660.0,
    "entity_align": 720.0,
    "pii_suggest": 780.0,
    "eval_recall": 840.0,
    "eval_answer": 1080.0,
    "rewrite_eval": 1200.0,
    "injection_eval": 1260.0,
    "gap_cluster": 1320.0,
    "conflict_review": 1560.0,
    "workflow_review": 1800.0,
    "purge": 2040.0,
}


def stagger_seconds(key: str) -> float:
    """Seconds added after a job's configured interval. Unknown jobs use 0."""
    return float(STAGGER_SECONDS.get(key, 0.0))


def wait_seconds(key: str, interval: float) -> float:
    """Effective interval for an interval-based job, never below one second."""
    return max(1.0, float(interval)) + stagger_seconds(key)


def priority_index(key: str) -> int:
    """Lower is higher priority; unknown jobs sort after the listed ones."""
    try:
        return PRIORITY.index(key)
    except ValueError:
        return len(PRIORITY)
