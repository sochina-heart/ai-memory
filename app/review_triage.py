"""Deterministic triage for pending review rows.

The point of this module is to shrink the part of the review queue a human has
to read. Every pending row gets one bucket and one reason:

- `accept`  safe to accept without reading the text. Only daily summaries
            qualify: they never enter ranked search (`enters_search=false`), so
            accepting one counts a `useful` and changes nothing a reader sees.
- `reject`  safe to reject without reading the text: the point is gone, hidden,
            a command or path line, too short to carry a fact, or a duplicate of
            a row that is already visible. Rejecting never clears `staging`, so
            it cannot let content into default search.
- `suggest` looks like a novel, well-formed fact. Accepting it *does* clear
            `staging` and put it into ranked search, so it stays a one-click
            decision, not an automatic one.
- `hold`    ambiguous: possible paraphrase duplicate, too long to be one fact,
            or unclassified. Read these.

The rules read only what the queue already stores plus the point payload. No
model calls and no embeddings, so a verdict is reproducible and can be audited
line by line.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app import policy

ACCEPT = "accept"
REJECT = "reject"
SUGGEST = "suggest"
HOLD = "hold"

BUCKETS = (ACCEPT, REJECT, SUGGEST, HOLD)

# A fact needs enough letters to survive retrieval and re-reading.
_MIN_CHARS = 8
_SUGGEST_CHARS = 10
# Longer than this is a transcript chunk, not one memory.
_LONG_CHARS = 600
# Near-duplicate band. Above reject, at or above hold, below that unrelated.
_DUP_REJECT = 0.85
_DUP_HOLD = 0.65
# Minimum shared tokens before two texts are worth comparing at all.
_MIN_SHARED = 2

_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

# Every memory category counts as a fact-shaped row. `command` and `summary`
# are handled earlier; `command` never reaches here, `summary` already accepted.
_CATEGORIES_OK = policy.CATEGORIES - {"command", "summary"}


@dataclass(frozen=True)
class Verdict:
    """One row's bucket, its reason code, and the duplicate evidence."""

    bucket: str
    reason: str
    duplicate_of: str = ""
    score: float = 0.0


def tokens(text: str) -> frozenset[str]:
    """Latin words plus CJK character bigrams, from the policy-normalized text.

    Bigrams are what makes this useful for Chinese: single characters match
    almost anything, whole sentences match nothing.
    """
    normalized = policy.norm_text(text)
    parts = set(_WORD_RE.findall(normalized))
    cjk = _CJK_RE.findall(normalized)
    parts.update(cjk)
    parts.update(f"{left}{right}" for left, right in zip(cjk, cjk[1:], strict=False))
    return frozenset(part for part in parts if part)


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """Token overlap, 0.0 when either side is empty."""
    if not left or not right:
        return 0.0
    shared = len(left & right)
    return shared / len(left | right)


def text_of(payload: Mapping[str, Any]) -> str:
    """Body text in the same key order the runtime uses."""
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _value(payload: Mapping[str, Any], key: str) -> float:
    try:
        return float(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def judge(
    *,
    tool: str,
    payload: Mapping[str, Any],
    text: str,
    missing: bool = False,
    hidden: bool = False,
    duplicate_of: str = "",
    duplicate_kind: str = "",
    duplicate_score: float = 0.0,
) -> Verdict:
    """Bucket one pending row.

    `missing` means the point no longer exists in Qdrant. `hidden` means it is
    expired or superseded. `duplicate_kind` is `exact`, `near`, or `queue`:
    the first two compare against visible memories, the third against another
    pending row in the same run.
    """
    if missing:
        return Verdict(REJECT, "point_missing")
    if hidden:
        return Verdict(REJECT, "hidden")
    # Summaries never enter ranked search, so accepting one cannot pollute it.
    if tool == "summary" or policy.is_summary_layer(payload):
        return Verdict(ACCEPT, "summary_not_ranked")
    if policy.is_core(payload):
        return Verdict(REJECT, "core_slot")
    category = str(payload.get("category") or "").strip().lower()
    if category == "command" or policy.looks_like_command(text):
        return Verdict(REJECT, "command_line")
    body = policy.norm_text(text)
    if len(body) < _MIN_CHARS:
        return Verdict(REJECT, "too_short")
    if duplicate_kind == "queue":
        return Verdict(REJECT, "duplicate_in_queue", duplicate_of, duplicate_score)
    if duplicate_kind == "exact":
        return Verdict(REJECT, "duplicate_exact", duplicate_of, 1.0)
    if duplicate_kind == "near" and duplicate_score >= _DUP_REJECT:
        return Verdict(REJECT, "duplicate_near", duplicate_of, duplicate_score)
    if duplicate_kind == "near" and duplicate_score >= _DUP_HOLD:
        return Verdict(HOLD, "possible_duplicate", duplicate_of, duplicate_score)
    if len(body) > _LONG_CHARS:
        return Verdict(HOLD, "too_long")
    if _value(payload, "provenance_confidence") < 0.3 and (
        payload.get("provenance_confidence") not in (None, "")
    ):
        return Verdict(HOLD, "low_confidence")
    if category in _CATEGORIES_OK and len(body) >= _SUGGEST_CHARS:
        return Verdict(SUGGEST, "novel_fact")
    return Verdict(HOLD, "unclassified")


def tally(verdicts: Mapping[str, Verdict] | list[Verdict]) -> dict[str, int]:
    """Count buckets and reasons, for the report header."""
    items = verdicts.values() if isinstance(verdicts, Mapping) else verdicts
    counts = {bucket: 0 for bucket in BUCKETS}
    for verdict in items:
        counts[verdict.bucket] = counts.get(verdict.bucket, 0) + 1
    return counts
