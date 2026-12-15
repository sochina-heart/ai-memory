"""Synthetic long-memory corpus: four categories, 15 cases each.

Every string here is invented. Nothing is read from 服务器, ``data/`` or a live
store, and no text is a real memory. Unique identifier-like tokens give hybrid
search a deterministic winner: sparse dense scores keep the fake vector path
out, so BM25 alone decides the ranking. Point texts share no prose words, so a
question without a matching token cannot pick up an unrelated hit.

``update`` cases carry two temporal versions of one fact. ``abstain`` cases have
an empty gold list; only the first three carry a distractor point, which is what
keeps the batch abstention rate strictly between zero and one.
"""

from __future__ import annotations

from typing import Any, TypedDict

CATEGORIES = ("single_hop", "multi_hop", "update", "abstain")
PER_CATEGORY = 15
ABSTAIN_DISTRACTORS = 3

# Below rt.DENSE_MIN_SCORE (0.1), so the fake vector search returns no hits.
_POINT_SCORE = 0.01
_AFTER = "2022-06-01"
_BEFORE = "2020-06-01"


class Case(TypedDict):
    """A question with stable id and its gold point ids."""

    id: str
    question: str
    gold: list[str]


class Point(TypedDict):
    id: str
    text: str
    score: float
    metadata: dict[str, Any]


CASES: dict[str, list[Case]] = {}
UPDATE_VERSIONS: dict[str, dict[str, str]] = {}
DISTRACTOR_CASE_IDS: set[str] = set()
POINTS: list[Point] = []


def _point(point_id: str, text: str, **metadata: Any) -> None:
    POINTS.append({"id": point_id, "text": text, "score": _POINT_SCORE, "metadata": metadata})


_single_hop: list[Case] = []
for index in range(PER_CATEGORY):
    token = f"sh{index:02d}mark"
    point_id = f"sh-{index:02d}-gold"
    _single_hop.append(
        {
            "id": f"sh-{index:02d}",
            "question": f"Which note mentions {token}?",
            "gold": [point_id],
        }
    )
    _point(point_id, f"{token} sh{index:02d}note")
CASES["single_hop"] = _single_hop

_multi_hop: list[Case] = []
for index in range(PER_CATEGORY):
    alpha = f"mh{index:02d}alpha"
    beta = f"mh{index:02d}beta"
    alpha_id = f"mh-{index:02d}-a"
    beta_id = f"mh-{index:02d}-b"
    _multi_hop.append(
        {
            "id": f"mh-{index:02d}",
            "question": f"Which notes mention {alpha} and {beta}?",
            "gold": [alpha_id, beta_id],
        }
    )
    _point(alpha_id, f"{alpha} mh{index:02d}first")
    _point(beta_id, f"{beta} mh{index:02d}second")
CASES["multi_hop"] = _multi_hop

_update: list[Case] = []
for index in range(PER_CATEGORY):
    topic = f"up{index:02d}topic"
    old_id = f"up-{index:02d}-old"
    new_id = f"up-{index:02d}-new"
    _update.append(
        {
            "id": f"up-{index:02d}",
            "question": f"What is the recorded value for {topic}?",
            "gold": [old_id, new_id],
        }
    )
    UPDATE_VERSIONS[f"up-{index:02d}"] = {
        "gold_before": old_id,
        "gold_after": new_id,
        "as_of_before": _BEFORE,
        "as_of_after": _AFTER,
    }
    _point(
        old_id,
        f"{topic} up{index:02d}earlier",
        valid_from="2020-01-01",
        invalid_at="2021-01-01",
        superseded_by=new_id,
    )
    _point(
        new_id,
        f"{topic} up{index:02d}later",
        valid_from="2021-01-01",
    )
CASES["update"] = _update

_abstain: list[Case] = []
for index in range(PER_CATEGORY):
    token = f"ab{index:02d}quiet"
    case_id = f"ab-{index:02d}"
    _abstain.append(
        {
            "id": case_id,
            "question": f"What does {token} say about the migration window?",
            "gold": [],
        }
    )
    if index < ABSTAIN_DISTRACTORS:
        DISTRACTOR_CASE_IDS.add(case_id)
        _point(
            f"{case_id}-distractor",
            f"{token} ab{index:02d}hint",
        )
CASES["abstain"] = _abstain


def load(world: Any) -> None:
    """Reload every point into the fake store before a search.

    Search reinforces its hits through ``set_payload``; reloading replaces those
    payloads so a second pass sees the same corpus.
    """
    for point in POINTS:
        world.add(
            point["id"],
            point["text"],
            user_id="global",
            score=point["score"],
            **point["metadata"],
        )
