"""Auto-apply safe advisory suggestions through each task's own ``decide``.

Gated by the master switch ``ADVISORY_AUTO_APPLY`` (default off). Per-class
callers pass ``on=`` so their own switch can run without turning the
master switch on. An advisory task calls ``apply_pending`` at the end of a
pass, handing over its own loaders and ``decide``; only suggestions with no
recorded decision that also pass the optional safety predicate are accepted.
``decide`` keeps its own guards, and a failed apply leaves the suggestion
pending. Nothing here deletes a memory, rewrites a body, or bypasses a
task's safety checks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from app import ai_memory_runtime as rt

ReadSuggestions = Callable[[], dict[str, Any]]
ReadDecisions = Callable[[], dict[str, Any]]
Decide = Callable[[str, str], dict[str, Any]]
Safe = Callable[[Mapping[str, Any]], bool]


def enabled() -> bool:
    return bool(getattr(rt, "ADVISORY_AUTO_APPLY", False))


def apply_pending(
    *,
    read_suggestions: ReadSuggestions,
    read_decisions: ReadDecisions,
    decide: Decide,
    safe: Safe | None = None,
    on: bool | None = None,
) -> dict[str, int]:
    """Accept undecided, safe suggestions via the task's ``decide``.

    Returns counts of applied / failed / skipped. Already-decided suggestions and
    ones failing the safety predicate are skipped, not retried. When the master
    switch is off this is a no-op that reports zero, unless ``on`` is set by a
    per-class caller.
    """
    counts = {"applied": 0, "failed": 0, "skipped": 0}
    active = enabled() if on is None else bool(on)
    if not active:
        return counts
    decisions = read_decisions()
    for suggestion_id, suggestion in read_suggestions().items():
        if not isinstance(suggestion, dict):
            continue
        if suggestion_id in decisions:
            counts["skipped"] += 1
            continue
        if safe is not None and not safe(suggestion):
            counts["skipped"] += 1
            continue
        result = decide(suggestion_id, "accepted")
        if result.get("ok") and result.get("applied"):
            counts["applied"] += 1
        else:
            counts["failed"] += 1
    return counts
