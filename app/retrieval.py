"""Retrieval primitives.

Tokenization, BM25, MMR, cosine, and token Jaccard live in the in-process
extension ``ai_memory_retrieval``. Posting lists stay there. The old Python
bodies are in ``app.retrieval_legacy`` and are obsolete.
"""

from __future__ import annotations

try:
    from ai_memory_retrieval import (
        BM25Index,
        cosine_similarity,
        mmr_select,
        token_jaccard,
        tokenize,
    )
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
