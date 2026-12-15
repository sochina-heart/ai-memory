"""Retrieval metrics for the fixed eval. No I/O and no model calls.

`top1`, `recall_at_k` and `mrr` are means over queries. A query's relevant set
is the gold ids. `recall_at_k` divides the overlap of the top k by the size of
that set. The table is the CI record: hybrid minus semantic, three decimals.
"""

from __future__ import annotations

from collections.abc import Sequence


def top1(result_ids: Sequence[str], relevant: Sequence[str]) -> float:
    gold = set(relevant)
    if not result_ids or not gold:
        return 0.0
    return 1.0 if result_ids[0] in gold else 0.0


def recall_at_k(result_ids: Sequence[str], relevant: Sequence[str], k: int = 5) -> float:
    gold = set(relevant)
    if not gold or k <= 0:
        return 0.0
    return len(set(result_ids[:k]) & gold) / len(gold)


def reciprocal_rank(result_ids: Sequence[str], relevant: Sequence[str]) -> float:
    gold = set(relevant)
    for index, item in enumerate(result_ids, start=1):
        if item in gold:
            return 1.0 / index
    return 0.0


def mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def summarize(rows: Sequence[tuple[float, float, float]]) -> dict[str, float]:
    """Each row is `(top1, recall@5, reciprocal rank)` for one query."""
    return {
        "top1": mean([row[0] for row in rows]),
        "recall@5": mean([row[1] for row in rows]),
        "mrr": mean([row[2] for row in rows]),
    }


def format_table(
    *,
    corpus_size: int,
    query_count: int,
    semantic: dict[str, float],
    hybrid: dict[str, float],
) -> str:
    """Fixed columns so a ranking change is a diff, not a new layout."""

    def cells(stats: dict[str, float]) -> str:
        return f"{stats['top1']:10.3f}{stats['recall@5']:10.3f}{stats['mrr']:10.3f}"

    keys = ("top1", "recall@5", "mrr")
    lines = [
        f"retrieval-eval  corpus={corpus_size}  queries={query_count}  limit=8",
        f"{'mode':<10}{'top1':>10}{'recall@5':>10}{'mrr':>10}",
    ]
    for name, stats in (("semantic", semantic), ("hybrid", hybrid)):
        lines.append(f"{name:<10}{cells(stats)}")
    delta = {key: hybrid[key] - semantic[key] for key in keys}
    lines.append(f"{'delta':<10}{cells(delta)}")
    return "\n".join(lines)
