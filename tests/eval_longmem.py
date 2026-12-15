"""Fixed eval protocol and pure metrics. No I/O, no embedding, no model calls.

Changing any protocol constant starts a new experiment: its numbers must not be
compared with an older row in ``docs/testing/eval-history.md``. The metric functions only
take ids, scores and text handed in by the caller, so they never touch a store.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

# --- protocol constants -----------------------------------------------------

EMBED_MODEL = "text-embedding-v4"
ANSWER_MODEL = "deepseek-v4.1-flash"
JUDGE_MODEL = "deepseek-v4.1-flash"
TOP_K = 5
PROMPT_WRAPPER = (
    "Answer only from the supplied memories. If none of them supports an answer, "
    "say that you do not know."
)

# --- metrics ----------------------------------------------------------------


def recall_at_5(result_ids: Sequence[str], gold: Sequence[str]) -> float | None:
    """Fraction of gold ids present in the first five results; None for abstain."""
    if not gold:
        return None
    return len(set(result_ids[:TOP_K]) & set(gold)) / len(gold)


def top1(result_ids: Sequence[str], gold: Sequence[str]) -> float | None:
    """1.0 when the first result is gold, else 0.0; None for abstain."""
    if not gold:
        return None
    return 1.0 if result_ids and result_ids[0] in gold else 0.0


def abstention_rate(results: Sequence[tuple[Sequence[str], float]], minimum_score: float) -> float:
    """Share of abstain questions with no id or a top score under ``minimum_score``."""
    if not results:
        return 0.0
    abstained = sum(
        1 for result_ids, score in results if not result_ids or float(score or 0.0) < minimum_score
    )
    return abstained / len(results)


def injection_tokens(texts: Sequence[str]) -> int:
    """Prompt size in tokens: four characters per token, summed then floored."""
    return sum(len(text) for text in texts) // 4


def latency_p99(values: Sequence[float]) -> float:
    """Nearest-rank 99th percentile of millisecond readings."""
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = math.ceil(0.99 * len(ordered))
    return ordered[min(max(rank - 1, 0), len(ordered) - 1)]
