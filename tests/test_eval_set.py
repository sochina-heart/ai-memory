"""Simple retrieval / reflection eval against the fixed corpus in eval_set.py."""

from __future__ import annotations

import pytest

from app import ai_memory_mcp
from app import reflexion as reflexion_lib
from app.retrieval import BM25Index, tokenize
from tests.eval_set import (
    CORPUS,
    REFLECT_CASES,
    SEARCH_CASES,
    hit_at_k,
    load_corpus,
    rank_of,
)
from tests.fakes import World


@pytest.fixture()
def eval_world(world: World) -> World:
    load_corpus(world)
    return world


def test_bm25_eval_top1_without_mcp() -> None:
    """Pure BM25 signal: fixed query → expected id, independent of dense scores."""
    index = BM25Index({row["id"]: tokenize(row["text"]) for row in CORPUS})
    cases = [
        ("8765", "mcp-port"),
        ("WebDAV", "webdav-backup"),
        ("6333", "qdrant-port"),
        ("bolt+ssc", "neo4j-bolt"),
    ]
    misses: list[str] = []
    for query, expected in cases:
        ranked = sorted(
            index.scores(tokenize(query)).items(), key=lambda item: item[1], reverse=True
        )
        top_id = ranked[0][0] if ranked else None
        if top_id != expected:
            misses.append(f"{query!r}: got {top_id}, want {expected}")
    assert misses == []


@pytest.mark.parametrize("case", SEARCH_CASES, ids=lambda case: case["name"])
def test_search_eval_case(eval_world: World, case: dict) -> None:
    result = ai_memory_mcp.memory_search(
        case["query"],
        mode=case.get("mode", "hybrid"),
        category=case.get("category"),
    )
    assert result["ok"] is True, result
    ids = [item["id"] for item in result["results"]]

    top1 = case.get("top1")
    if top1:
        assert ids, f"{case['name']}: empty results"
        assert ids[0] == top1, f"{case['name']}: top1={ids[0]!r} want {top1!r}; full={ids}"

    for memory_id in case.get("must_include") or []:
        assert hit_at_k(ids, memory_id, k=5), (
            f"{case['name']}: {memory_id} not in top-5 {ids} (rank={rank_of(ids, memory_id)})"
        )

    for memory_id in case.get("must_exclude") or []:
        assert memory_id not in ids, f"{case['name']}: unexpected {memory_id} in {ids}"


@pytest.mark.parametrize("case", REFLECT_CASES, ids=lambda case: case["name"])
def test_reflect_planner_eval_case(case: dict) -> None:
    planned = reflexion_lib.plan_reflection(
        case["eval_raw"],
        case["reflect_raw"],
        allowed_cites=case["expect_cite_ids"],
    )
    assert planned is not None
    assert planned.evaluation.verdict == case["expect_verdict"]
    assert planned.lessons
    lesson = planned.lessons[0]
    assert lesson.category == case["expect_lesson_category"]
    assert case["expect_lesson_contains"].lower() in lesson.text.lower()
    for cite_id in case["expect_cite_ids"]:
        assert cite_id in planned.cite_ids


@pytest.mark.parametrize("case", REFLECT_CASES, ids=lambda case: f"e2e_{case['name']}")
def test_reflect_e2e_eval_case(eval_world: World, case: dict) -> None:
    eval_world.memory.llm.responses = [case["eval_raw"], case["reflect_raw"]]

    result = ai_memory_mcp.memory_reflect(
        trajectory=case["trajectory"],
        outcome=case["outcome"],
        success=case.get("success"),
        cited_ids=case.get("cited_ids"),
    )

    assert result["ok"] is True, result
    assert result["evaluation"]["verdict"] == case["expect_verdict"]
    assert result["count"] >= 1
    lesson_id = result["lessons"][0]
    payload = eval_world.points[lesson_id]
    assert payload["kind"] == "lesson"
    assert payload["source"] == "__self_evo__"
    assert payload["category"] == case["expect_lesson_category"]
    assert case["expect_lesson_contains"].lower() in str(payload.get("data") or "").lower()
    for cite_id in case["expect_cite_ids"]:
        assert int(eval_world.points[cite_id].get("cite_count") or 0) >= 1
