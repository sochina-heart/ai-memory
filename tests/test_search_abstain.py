"""Relevance floor: a page of near-misses is cut to empty with a note.

The store has no notion of "never recorded". Approximate nearest neighbours always
exist, so a question about something absent still produced `limit` plausible rows.
These tests pin the cut, the two exemptions, and the off switch.
"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search


def _hit(point_id: str, score: float | None, text: str = "some memory text") -> dict[str, Any]:
    item: dict[str, Any] = {"id": point_id, "memory": text, "sources": ["dense"]}
    if score is not None:
        item["score"] = score
    return item


@pytest.fixture
def floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.55)


def test_weak_page_is_cut_and_labelled(floor: None) -> None:
    page = [_hit("a", 0.51), _hit("b", 0.49)]

    results, note = ai_memory_search._cut_weak_page(
        page, 0.51, dense_failed=False, query="something nobody recorded"
    )

    assert results == []
    assert note == "no_relevant_match"


def test_strong_page_is_untouched(floor: None) -> None:
    page = [_hit("a", 0.82), _hit("b", 0.60)]

    results, note = ai_memory_search._cut_weak_page(
        page, 0.82, dense_failed=False, query="anything"
    )

    assert [item["id"] for item in results] == ["a", "b"]
    assert note is None


def test_floor_is_inclusive(floor: None) -> None:
    page = [_hit("a", 0.55)]

    results, note = ai_memory_search._cut_weak_page(
        page, 0.55, dense_failed=False, query="anything"
    )

    assert len(results) == 1
    assert note is None


def test_exact_text_match_survives_the_floor(floor: None) -> None:
    page = [_hit("a", 0.20, text="ORA-00942 table or view does not exist")]

    results, note = ai_memory_search._cut_weak_page(
        page, 0.20, dense_failed=False, query="ORA-00942 table or view does not exist"
    )

    assert [item["id"] for item in results] == ["a"]
    assert note is None


def test_keyword_only_hit_is_cut_because_no_cosine_was_measured(floor: None) -> None:
    # A BM25-only hit carries no cosine, so there is no evidence to answer with.
    page = [{"id": "a", "memory": "unrelated", "sources": ["bm25"]}]

    results, note = ai_memory_search._cut_weak_page(
        page, None, dense_failed=False, query="anything"
    )

    assert results == []
    assert note == "no_relevant_match"


def test_dense_failure_never_abstains(floor: None) -> None:
    page = [_hit("a", 0.10)]

    results, note = ai_memory_search._cut_weak_page(page, 0.10, dense_failed=True, query="anything")

    assert len(results) == 1
    assert note is None


def test_zero_disables_the_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.0)
    page = [_hit("a", 0.05)]

    results, note = ai_memory_search._cut_weak_page(
        page, 0.05, dense_failed=False, query="anything"
    )

    assert len(results) == 1
    assert note is None


def test_empty_page_stays_empty_without_a_note(floor: None) -> None:
    results, note = ai_memory_search._cut_weak_page([], None, dense_failed=False, query="anything")

    assert results == []
    assert note is None


def test_raw_cosines_skips_rows_without_a_measured_cosine() -> None:
    items = [_hit("a", 0.42), {"id": "b", "sources": ["bm25"]}, {"id": "c"}]

    assert ai_memory_search._raw_cosines(items) == {"a": 0.42}


def test_page_best_ignores_candidates_that_did_not_make_the_page() -> None:
    # The pool held a 0.92 hit; it is not on the page, so it must not save the page.
    cosines = {"a": 0.40, "b": 0.38, "strong": 0.92}
    page = [_hit("a", 0.40), _hit("b", 0.38)]

    assert ai_memory_search._page_best_cosine(page, cosines) == pytest.approx(0.40)


def test_page_best_reads_the_snapshot_not_the_blended_score() -> None:
    # rescore has already replaced `score`; the snapshot still holds the raw cosine.
    assert ai_memory_search._page_best_cosine([_hit("a", 0.11)], {"a": 0.88}) == pytest.approx(0.88)


def test_page_best_is_none_when_no_row_had_a_cosine_measured() -> None:
    assert ai_memory_search._page_best_cosine([_hit("a", None)], {"other": 0.9}) is None


def test_empty_page_gets_no_graph_links(monkeypatch: pytest.MonkeyPatch) -> None:
    # Graph lookup without seed hits is fuzzy entity matching on the query alone, which
    # is how an abstained page used to come back with three to seven "related" rows.
    called: list[Any] = []

    def fake_related(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        called.append(args)
        return [_hit("ghost")]

    monkeypatch.setattr(ai_memory_search, "_graph_related", fake_related)
    payload: dict[str, Any] = {"results": []}

    out = ai_memory_search._attach_related(
        payload, [], [("global", "global")], "anything", None, None
    )

    assert "related" not in out
    assert called == []
