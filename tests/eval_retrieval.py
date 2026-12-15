"""Fixed retrieval corpus for the CI ruler.

Sixty memories and thirty queries. Dense scores are assigned on the fake store,
so semantic rank does not depend on the query text. Five anchors sit above
every other score; the other twenty-five gold memories carry a token that
appears in no other row, which is what hybrid can promote. Thirty fillers keep
the corpus at the size G3 asked for and share no gold token.

This is not a sample of the server store. Production text stays out of the repo.
LongMemEval is a later run and is not this file.
"""

from __future__ import annotations

from typing import Any, TypedDict

from tests.retrieval_metrics import format_table, recall_at_k, reciprocal_rank, summarize, top1

LAST_TABLE = ""


class RetrievalQuery(TypedDict):
    name: str
    query: str
    relevant: list[str]


def _row(point_id: str, text: str, score: float) -> dict[str, Any]:
    return {
        "id": point_id,
        "text": text,
        "score": score,
        "category": "fact",
        "kind": "episode",
    }


def build() -> tuple[list[dict[str, Any]], list[RetrievalQuery]]:
    rows: list[dict[str, Any]] = []
    queries: list[RetrievalQuery] = []

    for index in range(5):
        token = f"anchor{index:02d}token"
        point_id = f"anchor-{index:02d}"
        rows.append(
            _row(
                point_id,
                f"Bench note keeps {token} on the primary host.",
                0.99 - index * 0.01,
            )
        )
        queries.append({"name": f"anchor_{index:02d}", "query": token, "relevant": [point_id]})

    for index in range(5):
        token = f"near{index:02d}token"
        point_id = f"near-{index:02d}"
        rows.append(
            _row(point_id, f"Secondary note records {token} after the move.", 0.90 - index * 0.01)
        )
        queries.append({"name": f"near_{index:02d}", "query": token, "relevant": [point_id]})

    for index in range(20):
        token = f"tail{index:02d}token"
        point_id = f"tail-{index:02d}"
        rows.append(_row(point_id, f"Archive row {token} is kept for lookup.", 0.40 - index * 0.01))
        queries.append({"name": f"tail_{index:02d}", "query": token, "relevant": [point_id]})

    for index in range(30):
        rows.append(
            _row(
                f"filler-{index:02d}",
                f"Weekday checklist item {index:02d} covers mail and calendar only.",
                0.20,
            )
        )
    return rows, queries


def report(rows: list[dict[str, Any]], queries: list[RetrievalQuery], search_ids) -> str:
    """Score semantic and hybrid. `search_ids(mode, query)` returns ranked ids.

    The caller reloads the corpus before every search. `memory_search` reinforces
    hits, and a second query would otherwise rank those hits higher.
    """
    by_mode: dict[str, list[tuple[float, float, float]]] = {"semantic": [], "hybrid": []}
    for query in queries:
        for mode in ("semantic", "hybrid"):
            ids = search_ids(mode, query["query"])
            relevant = query["relevant"]
            by_mode[mode].append(
                (top1(ids, relevant), recall_at_k(ids, relevant, 5), reciprocal_rank(ids, relevant))
            )
    return format_table(
        corpus_size=len(rows),
        query_count=len(queries),
        semantic=summarize(by_mode["semantic"]),
        hybrid=summarize(by_mode["hybrid"]),
    )


def load(world: Any, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        world.add(
            row["id"],
            row["text"],
            user_id="global",
            score=float(row["score"]),
            category=row["category"],
            kind=row["kind"],
        )
