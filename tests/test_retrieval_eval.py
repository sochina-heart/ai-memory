"""CI ruler for retrieval. `pytest -m eval` prints the metric table.

Each search reloads the corpus. Hits are reinforced after a search, so leaving
them in place would make later queries rank the early hits higher.
"""

from __future__ import annotations

import pytest

from app import ai_memory_mcp
from app import ai_memory_runtime as rt
from tests.eval_retrieval import build, load, report
from tests.retrieval_metrics import recall_at_k, reciprocal_rank, top1

EXPECTED = """\
retrieval-eval  corpus=60  queries=30  limit=8
mode            top1  recall@5       mrr
semantic       0.033     0.167     0.091
hybrid         0.267     1.000     0.617
delta          0.233     0.833     0.526"""
# The hybrid row used to read 1.000 / 1.000 / 1.000. That was measured with RRF
# k=60 and equal channel weights, where the flattening let BM25 lift a single-token
# query to the top. With k=10 the dense channel keeps its rank separation, and this
# corpus pins every row's cosine to a constant, so BM25 weight 0.4 no longer
# overrides dense rank 1; top1 falls to 0.267 (still 8x semantic, and recall@5
# stays 1.000). The live 200-question ruler disagrees with this corpus: k=10 with
# BM25 weight 0.4 scores 0.965/0.755, weight 0.8 scores 0.940/0.750, and weight 1.0
# scores 0.925/0.740. Paraphrase traffic dominates, so the fused default follows the
# live ruler. Raise AI_MEMORY_RRF_W_BM25 if identifier lookups ever outrank paraphrases.
# See docs/testing/eval-history.md.


@pytest.fixture(autouse=True)
def _no_abstain(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ruler measures ranking on a synthetic corpus whose cosines are small.

    The answer/abstain floor is a product policy, tested in test_search_abstain.
    """
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.0)


def test_metric_formulas() -> None:
    ids = ["a", "b", "c", "d", "e", "f"]
    assert top1(ids, ["b"]) == 0.0
    assert top1(ids, ["a"]) == 1.0
    assert recall_at_k(ids, ["e", "z"], 5) == 0.5
    assert reciprocal_rank(ids, ["c"]) == pytest.approx(1 / 3)
    assert reciprocal_rank(ids, ["missing"]) == 0.0


@pytest.mark.eval
def test_hybrid_beats_semantic_on_the_fixed_corpus(world) -> None:
    import tests.eval_retrieval as eval_retrieval

    rows, queries = build()
    assert len(rows) == 60
    assert len(queries) == 30

    def search_ids(mode: str, text: str) -> list[str]:
        load(world, rows)
        result = ai_memory_mcp.memory_search(text, mode=mode, limit=8)
        assert result["ok"] is True, result
        return [item["id"] for item in result["results"]]

    first = report(rows, queries, search_ids)
    second = report(rows, queries, search_ids)
    eval_retrieval.LAST_TABLE = first
    assert first == second
    assert first == EXPECTED
