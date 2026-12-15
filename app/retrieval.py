"""Pure, dependency-free retrieval primitives used by the MCP service.

Keeping tokenization and BM25 here makes relevance behavior testable without
starting the service or connecting to Qdrant.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence

CJK = r"\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"
CJK_RE = re.compile(f"[{CJK}]")
CJK_RUN_RE = re.compile(f"[{CJK}]{{2,}}")
TOKEN_RE = re.compile(f"[A-Za-z0-9_]+(?:[.\\-/:][A-Za-z0-9_]+)*|[{CJK}]")
SPLIT_RE = re.compile(r"[.\-/:]+")
STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "is",
    "are",
    "be",
    "with",
    "at",
    "by",
    "from",
    "as",
    "that",
    "this",
    "it",
    "其",
    "的",
    "了",
    "和",
    "与",
    "在",
    "是",
    "有",
    "用",
    "个",
    "中",
    "对",
    "为",
}


def tokenize(text: str, *, cjk_unigram: bool = False) -> list[str]:
    """Preserve code-like identifiers while indexing CJK adjacent bigrams."""
    if not text:
        return []
    lowered = text.lower()
    tokens: list[str] = []
    for piece in TOKEN_RE.findall(lowered):
        if CJK_RE.match(piece):
            if cjk_unigram and piece not in STOPWORDS:
                tokens.append(piece)
            continue
        if len(piece) >= 2 and piece not in STOPWORDS:
            tokens.append(piece)
        parts = SPLIT_RE.split(piece)
        if len(parts) > 1:
            tokens.extend(part for part in parts if len(part) >= 2 and part not in STOPWORDS)
    for run in CJK_RUN_RE.findall(lowered):
        tokens.extend(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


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


class BM25Index:
    """BM25 index keyed by document id.

    Readers treat instances as immutable: writers call `with_upsert` /
    `with_remove` to obtain a new snapshot. Those helpers update postings in
    place for the changed document instead of re-tokenizing the whole corpus.
    """

    __slots__ = (
        "doc_ids",
        "n",
        "avg_len",
        "k1",
        "b",
        "postings",
        "idf",
        "norm",
        "doc_tokens",
        "doc_len",
    )

    def __init__(self, docs: Mapping[str, Sequence[str]], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.doc_tokens = {doc_id: tuple(tokens) for doc_id, tokens in docs.items()}
        self._recompute()

    def _recompute(self) -> None:
        self.doc_ids = list(self.doc_tokens.keys())
        self.n = len(self.doc_ids)
        self.doc_len = {doc_id: (len(tokens) or 1) for doc_id, tokens in self.doc_tokens.items()}
        total = sum(self.doc_len.values())
        self.avg_len = (total / self.n) if self.n else 1.0
        postings: dict[str, list[tuple[str, int]]] = defaultdict(list)
        df: dict[str, int] = {}
        for doc_id, tokens in self.doc_tokens.items():
            for term, tf in Counter(tokens).items():
                postings[term].append((doc_id, tf))
                df[term] = df.get(term, 0) + 1
        self.postings = dict(postings)
        self.idf = {
            term: math.log(1 + (self.n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()
        }
        self.norm = {
            doc_id: self.k1 * (1 - self.b + self.b * (length / self.avg_len))
            for doc_id, length in self.doc_len.items()
        }

    def _clone_shell(self) -> BM25Index:
        clone = BM25Index.__new__(BM25Index)
        clone.k1 = self.k1
        clone.b = self.b
        return clone

    def with_upsert(self, doc_id: str, tokens: Sequence[str]) -> BM25Index:
        """Return a new index with one document added or replaced."""
        new_tokens = tuple(tokens)
        previous = self.doc_tokens.get(doc_id)
        if previous == new_tokens:
            return self
        clone = self._clone_shell()
        clone.doc_tokens = dict(self.doc_tokens)
        clone.doc_tokens[doc_id] = new_tokens
        # Share posting lists the edit does not touch. Copy a list only when this
        # document is added to or removed from that term, so one write stays
        # proportional to the document instead of the whole corpus.
        clone.postings = dict(self.postings)
        if previous is not None:
            _drop_doc_from_postings(clone.postings, doc_id, previous)
        previous_terms = set(previous or ())
        for term, tf in Counter(new_tokens).items():
            existing = clone.postings.get(term)
            if existing is None:
                clone.postings[term] = [(doc_id, tf)]
                continue
            if term not in previous_terms:
                existing = list(existing)
                clone.postings[term] = existing
            existing.append((doc_id, tf))
        clone._finalize_from_postings()
        return clone

    def with_remove(self, doc_id: str) -> BM25Index:
        """Return a new index without one document."""
        previous = self.doc_tokens.get(doc_id)
        if previous is None:
            return self
        clone = self._clone_shell()
        clone.doc_tokens = dict(self.doc_tokens)
        clone.doc_tokens.pop(doc_id, None)
        clone.postings = dict(self.postings)
        _drop_doc_from_postings(clone.postings, doc_id, previous)
        clone._finalize_from_postings()
        return clone

    def _finalize_from_postings(self) -> None:
        self.doc_ids = list(self.doc_tokens.keys())
        self.n = len(self.doc_ids)
        self.doc_len = {doc_id: (len(tokens) or 1) for doc_id, tokens in self.doc_tokens.items()}
        total = sum(self.doc_len.values())
        self.avg_len = (total / self.n) if self.n else 1.0
        # Drop empty posting lists left behind by removals.
        self.postings = {term: pairs for term, pairs in self.postings.items() if pairs}
        df = {term: len(pairs) for term, pairs in self.postings.items()}
        self.idf = {
            term: math.log(1 + (self.n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()
        }
        self.norm = {
            doc_id: self.k1 * (1 - self.b + self.b * (length / self.avg_len))
            for doc_id, length in self.doc_len.items()
        }

    def scores(self, query_tokens: Sequence[str]) -> dict[str, float]:
        if not self.n:
            return {}
        accumulated: dict[str, float] = defaultdict(float)
        for term in set(query_tokens):
            idf = self.idf.get(term)
            if idf is None:
                continue
            for doc_id, tf in self.postings[term]:
                accumulated[doc_id] += idf * tf * (self.k1 + 1) / (tf + self.norm[doc_id])
        return dict(accumulated)


def _drop_doc_from_postings(
    postings: dict[str, list[tuple[str, int]]],
    doc_id: str,
    tokens: Sequence[str],
) -> None:
    for term in set(tokens):
        pairs = postings.get(term)
        if not pairs:
            continue
        kept = [pair for pair in pairs if pair[0] != doc_id]
        if kept:
            postings[term] = kept
        else:
            postings.pop(term, None)
