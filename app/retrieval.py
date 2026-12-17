"""Retrieval primitives.

Tokenization and BM25 live in the in-process extension ``ai_memory_retrieval``.
Posting lists stay there. The old Python bodies are in ``app.retrieval_legacy``
and are obsolete. MMR, cosine, and token Jaccard stay here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

try:
    from ai_memory_retrieval import BM25Index, tokenize
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "ai_memory_retrieval is missing. Build it with the project venv: "
        "maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml"
    ) from exc

__all__ = [
    "BM25Index",
    "cosine_similarity",
    "mmr_select",
    "token_jaccard",
    "tokenize",
]


def token_jaccard(left: Sequence[str], right: Sequence[str]) -> float:
    """Overlap of two token sets. Empty text is not similar to anything."""
    left_set = set(left)
    right_set = set(right)
    if not left_set or not right_set:
        return 0.0
    return len(left_set & right_set) / len(left_set | right_set)


def mmr_select(
    ids: Sequence[str],
    scores: Mapping[str, float],
    tokens: Mapping[str, Sequence[str]],
    k: int,
    *,
    lam: float = 0.7,
) -> list[str]:
    """Pick up to `k` ids. `lam` 1 keeps relevance order. Lower values push copies down.

    Relevance is min-max normalized inside this pool. The penalty is the highest
    token Jaccard against an already chosen id. Ties keep the earlier id.
    """
    ordered = list(dict.fromkeys(ids))
    if k <= 0 or not ordered:
        return []
    weight = min(1.0, max(0.0, lam))
    if weight >= 1.0:
        ordered.sort(key=lambda item: scores.get(item, 0.0), reverse=True)
        return ordered[:k]
    values = [float(scores.get(item, 0.0)) for item in ordered]
    low = min(values)
    span = max(values) - low

    def relevance(item: str) -> float:
        if span <= 0.0:
            return 1.0
        return (float(scores.get(item, 0.0)) - low) / span

    remaining = ordered
    selected: list[str] = []
    while remaining and len(selected) < k:
        best = remaining[0]
        best_value: float | None = None
        for item in remaining:
            penalty = 0.0
            if selected:
                penalty = max(
                    token_jaccard(tokens.get(item, ()), tokens.get(chosen, ()))
                    for chosen in selected
                )
            value = weight * relevance(item) - (1.0 - weight) * penalty
            if best_value is None or value > best_value:
                best_value = value
                best = item
        selected.append(best)
        remaining = [item for item in remaining if item != best]
    return selected


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Cosine in [-1, 1]. Mismatched or zero vectors return None."""
    if len(left) != len(right) or not left:
        return None
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for left_value, right_value in zip(left, right, strict=True):
        dot += left_value * right_value
        left_norm += left_value * left_value
        right_norm += right_value * right_value
    if left_norm <= 0.0 or right_norm <= 0.0:
        return None
    return dot / math.sqrt(left_norm * right_norm)
