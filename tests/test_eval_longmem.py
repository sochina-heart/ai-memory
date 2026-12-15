"""LongMem-style eval: pinned protocol, synthetic corpus, fake-store regression.

No live Qdrant, no embedding / answer / judge model, no production memory. The
retrieval ruler reloads the corpus before every search because search reinforces
its hits through ``set_payload``.
"""

from __future__ import annotations

import inspect
import time
from typing import Any

import pytest

from app import ai_memory_mcp
from app import ai_memory_runtime as rt
from tests import eval_corpus, eval_longmem
from tests.fakes import World

EXPECTED_SINGLE_HOP = {"top1": 1.0, "recall@5": 1.0}
EXPECTED_MULTI_HOP = {"top1": 1.0, "recall@5": 1.0}
EXPECTED_INJECTION_TOKENS = 369


@pytest.fixture(autouse=True)
def _no_abstain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthetic-corpus ruler: ranking only, so the abstain floor stays off."""
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.0)


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _scores(cases: list[eval_corpus.Case], search: Any) -> dict[str, float]:
    pairs = []
    for case in cases:
        ids = [item["id"] for item in search(case["question"])["results"]]
        pairs.append(
            (
                eval_longmem.top1(ids, case["gold"]),
                eval_longmem.recall_at_5(ids, case["gold"]),
            )
        )
    return {
        "top1": _mean([pair[0] for pair in pairs]),
        "recall@5": _mean([pair[1] for pair in pairs]),
    }


# --- fixed protocol ---------------------------------------------------------


def test_protocol_constants_are_pinned() -> None:
    assert eval_longmem.EMBED_MODEL == "text-embedding-v4"
    assert eval_longmem.ANSWER_MODEL == "deepseek-v4.1-flash"
    assert eval_longmem.JUDGE_MODEL == "deepseek-v4.1-flash"
    assert eval_longmem.TOP_K == 5


def test_prompt_wrapper_is_a_literal_and_never_sent_to_a_model() -> None:
    assert eval_longmem.PROMPT_WRAPPER == (
        "Answer only from the supplied memories. If none of them supports an answer, "
        "say that you do not know."
    )


def test_no_test_reads_the_environment_to_change_the_protocol() -> None:
    # The constants are literals in the module: no os.environ / getenv path can
    # swap the protocol mid-run and silently make two history rows comparable.
    source = inspect.getsource(eval_longmem)
    assert "environ" not in source
    assert "getenv" not in source
    assert eval_longmem.EMBED_MODEL == "text-embedding-v4"
    assert eval_longmem.TOP_K == 5


# --- synthetic corpus -------------------------------------------------------


def test_corpus_has_four_categories_of_fifteen_with_unique_ids() -> None:
    assert set(eval_corpus.CATEGORIES) == {
        "single_hop",
        "multi_hop",
        "update",
        "abstain",
    }
    for category in eval_corpus.CATEGORIES:
        cases = eval_corpus.CASES[category]
        assert len(cases) == eval_corpus.PER_CATEGORY == 15
    all_ids = [case["id"] for cases in eval_corpus.CASES.values() for case in cases]
    assert len(all_ids) == 60
    assert len(set(all_ids)) == 60
    for cases in eval_corpus.CASES.values():
        for case in cases:
            assert set(case) == {"id", "question", "gold"}


def test_update_versions_have_distinct_golds() -> None:
    for case in eval_corpus.CASES["update"]:
        version = eval_corpus.UPDATE_VERSIONS[case["id"]]
        assert version["gold_before"] != version["gold_after"]
        assert set(case["gold"]) == {version["gold_before"], version["gold_after"]}


def test_abstain_has_three_distractors_and_twelve_clean_questions() -> None:
    cases = eval_corpus.CASES["abstain"]
    assert all(case["gold"] == [] for case in cases)
    assert len(eval_corpus.DISTRACTOR_CASE_IDS) == eval_corpus.ABSTAIN_DISTRACTORS == 3
    assert eval_corpus.DISTRACTOR_CASE_IDS <= {case["id"] for case in cases}
    for case in cases:
        token = case["id"].replace("-", "") + "quiet"
        hits = sum(token in point["text"] for point in eval_corpus.POINTS)
        if case["id"] in eval_corpus.DISTRACTOR_CASE_IDS:
            assert hits == 1
        else:
            assert hits == 0


# --- metric formulas --------------------------------------------------------


def test_recall_at_5_and_top1_ignore_abstain_questions() -> None:
    assert eval_longmem.recall_at_5(["a", "b", "c"], ["a", "c"]) == 1.0
    assert eval_longmem.recall_at_5(["a", "b"], ["b", "z"]) == 0.5
    assert eval_longmem.recall_at_5(["a"], ["b"]) == 0.0
    assert eval_longmem.recall_at_5([], []) is None
    assert eval_longmem.top1(["a", "b"], ["a"]) == 1.0
    assert eval_longmem.top1(["a", "b"], ["b"]) == 0.0
    assert eval_longmem.top1([], ["a"]) == 0.0
    assert eval_longmem.top1([], []) is None


def test_abstention_rate_with_the_three_distractor_cases() -> None:
    results: list[tuple[list[str], float]] = []
    for case in eval_corpus.CASES["abstain"]:
        if case["id"] in eval_corpus.DISTRACTOR_CASE_IDS:
            results.append(([f"{case['id']}-distractor"], 0.9))
        else:
            results.append(([], 0.0))
    assert eval_longmem.abstention_rate(results, 0.5) == pytest.approx(12 / 15)
    assert eval_longmem.abstention_rate([(["x"], 0.2)], 0.5) == 1.0
    assert eval_longmem.abstention_rate([(["x"], 0.8)], 0.5) == 0.0
    assert eval_longmem.abstention_rate([], 0.5) == 0.0


def test_injection_tokens_and_latency_p99() -> None:
    assert eval_longmem.injection_tokens([]) == 0
    assert eval_longmem.injection_tokens(["abcd", "abcdefgh"]) == 3
    assert eval_longmem.latency_p99([]) == 0.0
    assert eval_longmem.latency_p99([7]) == 7.0
    assert eval_longmem.latency_p99([1, 2, 3, 4]) == 4.0


# --- fake-store retrieval regression ---------------------------------------


@pytest.mark.eval
def test_longmem_retrieval_is_stable_on_the_fake_store(world: World) -> None:
    elapsed: list[float] = []
    injected: list[str] = []

    def search(question: str, *, as_of: str | None = None) -> dict[str, Any]:
        eval_corpus.load(world)
        started = time.perf_counter()
        result = ai_memory_mcp.memory_search(
            question, mode="hybrid", limit=eval_longmem.TOP_K, as_of=as_of
        )
        elapsed.append((time.perf_counter() - started) * 1000)
        assert result["ok"] is True, result
        injected.extend(item["memory"] for item in result["results"])
        return result

    single_first = _scores(eval_corpus.CASES["single_hop"], search)
    multi_first = _scores(eval_corpus.CASES["multi_hop"], search)
    assert single_first == EXPECTED_SINGLE_HOP
    assert multi_first == EXPECTED_MULTI_HOP

    for case in eval_corpus.CASES["update"]:
        version = eval_corpus.UPDATE_VERSIONS[case["id"]]
        before = [
            item["id"]
            for item in search(case["question"], as_of=version["as_of_before"])["results"]
        ]
        after = [
            item["id"] for item in search(case["question"], as_of=version["as_of_after"])["results"]
        ]
        assert eval_longmem.top1(before, [version["gold_before"]]) == 1.0
        assert eval_longmem.top1(after, [version["gold_after"]]) == 1.0

    abstain_results: list[tuple[list[str], float]] = []
    for case in eval_corpus.CASES["abstain"]:
        result = search(case["question"])
        ids = [item["id"] for item in result["results"]]
        top_score = (
            float(result["results"][0].get("rrf_score") or result["results"][0]["score"])
            if result["results"]
            else 0.0
        )
        abstain_results.append((ids, top_score))
    assert eval_longmem.abstention_rate(abstain_results, 0.001) == pytest.approx(12 / 15)

    assert eval_longmem.injection_tokens(injected) == EXPECTED_INJECTION_TOKENS
    assert eval_longmem.latency_p99(elapsed) >= 0.0

    # A second full pass over the same corpus must reproduce the fixed numbers.
    assert _scores(eval_corpus.CASES["single_hop"], search) == EXPECTED_SINGLE_HOP
    assert _scores(eval_corpus.CASES["multi_hop"], search) == EXPECTED_MULTI_HOP
