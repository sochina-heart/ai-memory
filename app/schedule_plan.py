"""Priority order and configurable stagger offsets for periodic jobs.

Several jobs share the same interval (for example the daily diagnostics and the
hourly checks). Without an offset they all become due on the same tick: the
heavy ones start together and several model/network/IO passes compete for the
same resources. Each interval-based job adds its own offset after the
configured interval, ordered by priority: higher priority gets the earlier
slot, and neighbouring slots are ``STAGGER_MINUTES`` apart. That spacing is a
runtime setting (``AI_MEMORY_STAGGER_MINUTES``, editable on the schedules page,
default 10 minutes), so saving it changes the next scheduling decision without
a restart. Fixed-clock jobs (daily summary at 00:00 and backup at 01:00) keep
their own wall-clock schedule.

The offset is intentionally part of the wait, not just a UI rounding: due
checks, the maintenance tick and the schedules page all read the same value.
"""

from __future__ import annotations

# Default minutes between neighbouring priority slots when the runtime setting
# has not been overridden on the web page.
DEFAULT_STAGGER_MINUTES = 10

# Priority from high to low. Slots are `STAGGER_MINUTES` apart so neighbouring
# jobs do not start together; the earlier slot goes to the higher-priority job.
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
    "fact_audit",
    "eval_recall",
    "tuning_suggest",
    "eval_answer",
    "rewrite_eval",
    "injection_eval",
    "gap_cluster",
    "gap_questions",
    "conflict_review",
    "cross_scope",
    "ai_decision",
    "skill_draft",
    "workflow_review",
    "purge",
)

_PRIORITY_INDEX: dict[str, int] = {key: index for index, key in enumerate(PRIORITY)}


def slot_minutes() -> int:
    """Minutes between neighbouring priority slots, read live from the runtime profile."""
    from app import ai_memory_runtime as rt

    raw = getattr(rt, "STAGGER_MINUTES", DEFAULT_STAGGER_MINUTES)
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        minutes = DEFAULT_STAGGER_MINUTES
    return max(0, minutes)


def slot_step_minutes() -> int:
    """Minimum display shift (minutes) used when two next-run minutes collide."""
    return max(1, slot_minutes())


def stagger_seconds(key: str) -> float:
    """Seconds added after a job's configured interval. Unknown jobs use 0."""
    index = _PRIORITY_INDEX.get(key)
    if index is None:
        return 0.0
    return float(index) * float(slot_minutes()) * 60.0


def wait_seconds(key: str, interval: float) -> float:
    """Effective interval for an interval-based job, never below one second."""
    return max(1.0, float(interval)) + stagger_seconds(key)


def priority_index(key: str) -> int:
    """Lower is higher priority; unknown jobs sort after the listed ones."""
    return _PRIORITY_INDEX.get(key, len(PRIORITY))
