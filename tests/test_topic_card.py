"""O9 topic cards: purity, eligibility, scheduling, writes, reads, re-distill."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_search, ai_memory_write, consolidate, policy, review_queue
from app.ai_memory_search import memory_brief, memory_get, memory_list, memory_search
from app.distill_queue import MemoryDistillQueue
from tests.doc_fakes import screen_result
from tests.fakes import World

CONCLUSION = "queue work consistently prefers redis over garnet"
PLAIN_FACT = "the queue uses redis in production"


@pytest.fixture(autouse=True)
def _no_brief_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)


def _fact(
    world: World, point_id: str, text: str, *, category: str = "fact", created_at: str = ""
) -> None:
    extra: dict[str, Any] = {}
    if created_at:
        extra["created_at"] = created_at
    world.add(
        point_id,
        text,
        kind="fact",
        source="distilled_fact",
        category=category,
        score=0.9,
        **extra,
    )


def _five_facts(world: World) -> list[str]:
    ids = [f"f{index}" for index in range(1, 6)]
    for index, point_id in enumerate(ids):
        _fact(
            world,
            point_id,
            f"redis decision number {index}",
            created_at=f"2026-12-0{index + 1}T09:00:00+00:00",
        )
    return ids


def _conclusion_model(monkeypatch: pytest.MonkeyPatch, replies: list[str]) -> list[str]:
    seen: list[str] = []
    queue = list(replies)

    def fake(prompt: str, system: str | None = None, **kwargs: Any) -> str:
        del system, kwargs
        seen.append(prompt)
        return queue.pop(0) if queue else CONCLUSION

    monkeypatch.setattr(rt, "_llm_summary", fake)
    return seen


# --- 纯函数 ----------------------------------------------------------------


def test_topic_task_id_accepts_only_lowercase_category_tokens() -> None:
    assert consolidate.topic_task_id("Fact") == "topic_card:fact"
    assert consolidate.topic_task_id("gotcha") == "topic_card:gotcha"
    for bad in ("", " ", "has space", "a/b", "a\nb"):
        assert consolidate.topic_task_id(bad) == ""


def test_topic_task_category_parses_only_topic_ids() -> None:
    assert consolidate.topic_task_category("topic_card:fact") == "fact"
    for bad in ("srv1", "topic_card:", "topic_card:BAD NAME", "topic_card:a/b"):
        assert consolidate.topic_task_category(bad) is None


def test_same_evidence_ignores_order() -> None:
    assert consolidate.same_evidence(["a", "b"], ["b", "a"]) is True
    assert consolidate.same_evidence(["a"], ["a", "b"]) is False
    assert consolidate.same_evidence("ab", ["a", "b"]) is False
    assert consolidate.same_evidence([], []) is False
    assert consolidate.same_evidence([""], [""]) is False


def test_topic_conclusion_rejects_protocol_blank_and_multiline() -> None:
    for bad in ("none", "NONE", "", "  ", "one\ntwo", "x" * 501, "FACT fact redis wins"):
        assert consolidate.topic_conclusion(bad) is None
    assert consolidate.topic_conclusion("  one clean conclusion  ") == "one clean conclusion"


def test_build_topic_prompt_carries_scope_category_and_facts() -> None:
    prompt = consolidate.build_topic_prompt("proj", "fact", ["alpha fact", "beta fact"])

    assert "范围: proj" in prompt
    assert "类别: fact" in prompt
    assert "alpha fact" in prompt
    assert "beta fact" in prompt
    assert "invented sentence" not in prompt


# --- 资格 ------------------------------------------------------------------


def test_topic_fact_candidate_accepts_a_plain_distilled_fact() -> None:
    assert policy.topic_fact_candidate(
        {"source": "distilled_fact", "kind": "fact", "category": "fact", "data": PLAIN_FACT}
    )


def test_topic_fact_candidate_rejects_documents_core_and_commands() -> None:
    cases = [
        {"source": "document", "kind": "fact", "category": "fact", "data": PLAIN_FACT},
        {
            "source": "distilled_fact",
            "kind": "fact",
            "category": "fact",
            "data": PLAIN_FACT,
            "core": True,
        },
        {
            "source": "distilled_fact",
            "kind": "fact",
            "category": "fact",
            "data": PLAIN_FACT,
            "core": "true",
        },
        {"source": "distilled_fact", "kind": "fact", "category": "command", "data": PLAIN_FACT},
        {
            "source": "distilled_fact",
            "kind": "fact",
            "category": "fact",
            "data": "systemctl restart ai-memory",
        },
    ]
    assert all(not policy.topic_fact_candidate(payload) for payload in cases)


def test_topic_fact_candidate_rejects_hidden_private_topic_cards_and_missing_category() -> None:
    base = {"source": "distilled_fact", "kind": "fact", "category": "fact", "data": PLAIN_FACT}
    cases = [
        {**base, "source": "topic_card"},
        {**base, "staging": True},
        {**base, "staging": "true"},
        {**base, "sensitivity": "private"},
        {**base, "superseded_by": "newer"},
        {**base, "invalid_at": "2026-12-01T00:00:00+00:00"},
        {**base, "category": ""},
        {**base, "source": "episode"},
    ]
    assert all(not policy.topic_fact_candidate(payload) for payload in cases)


# --- 阈值和队列 ------------------------------------------------------------


def test_topic_card_needs_five_facts_in_the_same_scope_and_category(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = MemoryDistillQueue()
    monkeypatch.setattr(rt, "_DISTILL_ASYNC", True)
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", queue)
    seen = _conclusion_model(monkeypatch, [CONCLUSION])
    for index in range(4):
        _fact(world, f"f{index}", f"fact {index}")
    _fact(world, "other", "other category", category="decision")
    world.add("doc", "document text", source="document", kind="episode", category="fact")
    world.add("core", "identity", core=True, core_slot="who", source="core", category="fact")

    bg._schedule_topic_cards("global", {"fact"})

    assert queue.get_nowait() is None
    assert seen == []
    assert all(not payload.get("source") == "topic_card" for payload in world.points.values())


def test_fifth_fact_queues_a_topic_job_without_fact_text(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = MemoryDistillQueue()
    monkeypatch.setattr(rt, "_DISTILL_ASYNC", True)
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", queue)
    monkeypatch.setattr(
        rt,
        "_llm_summary",
        lambda prompt, system=None, **kwargs: "FACT fact The queue uses Redis in production.",
    )
    for index in range(4):
        _fact(world, f"f{index}", f"fact {index}")
    world.add(
        "ep1",
        "We reviewed the setup yesterday. The queue uses Redis in production. "
        "The team documented it in the runbook afterwards.",
        kind="episode",
        category="fact",
    )

    counts = bg._distill_group("global", ["ep1"])

    assert counts["facts"] == 1
    assert queue.get_nowait() == ("global", "topic_card:fact")
    assert all(payload.get("source") != "topic_card" for payload in world.points.values())


def test_queue_rejection_writes_the_card_inline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RefusingQueue(MemoryDistillQueue):
        def put(self, user_id: str, memory_id: str) -> bool:
            del user_id, memory_id
            return False

    monkeypatch.setattr(rt, "_DISTILL_ASYNC", True)
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", RefusingQueue())
    _conclusion_model(monkeypatch, [CONCLUSION])
    _five_facts(world)

    bg._schedule_topic_cards("global", {"fact"})

    assert any(payload.get("source") == "topic_card" for payload in world.points.values())


def test_async_off_writes_the_card_inline(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "_DISTILL_ASYNC", False)
    _conclusion_model(monkeypatch, [CONCLUSION])
    _five_facts(world)

    bg._schedule_topic_cards("global", {"fact"})

    assert any(payload.get("source") == "topic_card" for payload in world.points.values())


def test_run_distill_batch_splits_topic_jobs_from_episodes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    episodes: list[tuple[str, str]] = []
    topics: list[tuple[str, str]] = []

    def fake_distill(batch: Any) -> dict[str, int]:
        episodes.extend(batch)
        return {"facts": 0, "links": 0, "promoted": 0}

    monkeypatch.setattr(bg, "_distill_ids", fake_distill)
    monkeypatch.setattr(
        bg, "_write_topic_card", lambda user, category: topics.append((user, category))
    )

    bg._run_distill_batch(
        [("global", "topic_card:fact"), ("global", "ep1"), ("global", "topic_card:fact")]
    )

    assert episodes == [("global", "ep1")]
    assert topics == [("global", "fact")]

    world.add("topic_card:fact", "a real point with this id", kind="fact", source="distilled_fact")
    episodes.clear()
    topics.clear()
    bg._run_distill_batch([("global", "topic_card:fact")])

    assert episodes == [("global", "topic_card:fact")]
    assert topics == []


def test_qdrant_client_treats_topic_card_id_as_topic_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    episodes: list[tuple[str, str]] = []
    topics: list[tuple[str, str]] = []

    class Boom:
        def retrieve(self, **_kwargs):  # pragma: no cover - 主题卡任务 id 不该走到这里
            raise AssertionError("retrieve 不该收到 topic_card:fact")

    Boom.__module__ = "qdrant_client.qdrant_client"

    def fake_distill(batch: Any) -> dict[str, int]:
        episodes.extend(batch)
        return {"facts": 0, "links": 0, "promoted": 0}

    monkeypatch.setattr(rt, "QDRANT_CLIENT", Boom())
    monkeypatch.setattr(bg, "_distill_ids", fake_distill)
    monkeypatch.setattr(
        bg, "_write_topic_card", lambda user, category: topics.append((user, category))
    )

    bg._run_distill_batch([("global", "topic_card:fact")])

    assert episodes == []
    assert topics == [("global", "fact")]


# --- 写卡 ------------------------------------------------------------------


def test_write_topic_card_stores_evidence_and_leaves_originals(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ids = _five_facts(world)
    _conclusion_model(monkeypatch, [CONCLUSION])
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "reviews.sqlite")

    card_id = bg._write_topic_card("global", "fact")

    card = world.points[card_id]
    assert card["source"] == "topic_card"
    assert card["kind"] == "fact"
    assert card["evidence_ids"] == list(reversed(ids))
    assert "staging" not in card
    assert all(
        "invalid_at" not in world.points[point_id] and "superseded_by" not in world.points[point_id]
        for point_id in ids
    )
    assert all(memory_get(point_id)["ok"] for point_id in ids)
    assert world.graph.upserts == []
    assert review_queue.listing(rt.BACKUP_HISTORY_DB)["records"] == []


def test_write_topic_card_rejects_bad_conclusions(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _five_facts(world)
    for reply in ("NONE", "one\ntwo", "FACT fact redis wins"):
        _conclusion_model(monkeypatch, [reply])
        assert bg._write_topic_card("global", "fact") == ""
    assert all(payload.get("source") != "topic_card" for payload in world.points.values())


def test_write_topic_card_stops_on_secret_or_embed_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _five_facts(world)
    _conclusion_model(monkeypatch, [CONCLUSION])
    monkeypatch.setattr(rt, "screen_secret", lambda text, tool: screen_result("reject", text))
    assert bg._write_topic_card("global", "fact") == ""

    _conclusion_model(monkeypatch, [CONCLUSION])
    monkeypatch.setattr(rt, "screen_secret", lambda text, tool: screen_result("store", text))

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("embed down")

    monkeypatch.setattr(bg, "_embed_text", fail)
    assert bg._write_topic_card("global", "fact") == ""
    assert all(payload.get("source") != "topic_card" for payload in world.points.values())


def test_write_topic_card_skips_the_model_when_evidence_unchanged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _five_facts(world)
    seen = _conclusion_model(monkeypatch, [CONCLUSION])

    first = bg._write_topic_card("global", "fact")
    second = bg._write_topic_card("global", "fact")

    assert first and second == first
    assert len(seen) == 1


def test_write_topic_card_updates_when_evidence_changes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _five_facts(world)
    seen = _conclusion_model(monkeypatch, [CONCLUSION])

    card_id = bg._write_topic_card("global", "fact")
    _fact(world, "f6", "a sixth redis fact", created_at="2026-12-06T12:00:00+00:00")

    updated = bg._write_topic_card("global", "fact")

    assert updated == card_id
    assert len(seen) == 2
    assert set(world.points[card_id]["evidence_ids"]) == set([*ids, "f6"])
    assert "invalid_at" not in world.points[ids[0]]


def test_write_topic_card_keeps_an_existing_card_below_threshold(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _five_facts(world)
    _conclusion_model(monkeypatch, [CONCLUSION])
    card_id = bg._write_topic_card("global", "fact")
    for point_id in (f"f{index}" for index in range(1, 6)):
        del world.points[point_id]

    assert bg._write_topic_card("global", "fact") == ""
    assert card_id in world.points


def test_topic_evidence_is_capped_at_twenty(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(21):
        _fact(
            world,
            f"f{index:02d}",
            f"fact {index}",
            created_at=f"2026-12-01T00:{index:02d}:00+00:00",
        )
    _conclusion_model(monkeypatch, [CONCLUSION])

    card_id = bg._write_topic_card("global", "fact")

    evidence = world.points[card_id]["evidence_ids"]
    assert len(evidence) == consolidate.TOPIC_EVIDENCE_CAP
    assert "f00" not in evidence
    assert evidence[0] == "f20"


# --- 检索和再蒸馏 ----------------------------------------------------------


def test_topic_card_read_paths_carry_evidence_ids(world: World) -> None:
    world.add(
        "card1",
        CONCLUSION,
        source="topic_card",
        kind="fact",
        category="fact",
        evidence_ids=["f1", "f2"],
        score=0.9,
    )

    search = memory_search(CONCLUSION, mode="semantic")
    assert search["results"][0]["evidence_ids"] == ["f1", "f2"]
    assert memory_brief(limit=10)["memories"][0]["evidence_ids"] == ["f1", "f2"]
    assert memory_list(limit=10)["results"][0]["evidence_ids"] == ["f1", "f2"]
    assert memory_get("card1")["memory"]["evidence_ids"] == ["f1", "f2"]


def test_brief_keeps_topic_card_and_a_similar_fact(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_memory_search, "_brief_rank", lambda item: 1.0 if item["id"] == "card1" else 0.5
    )
    monkeypatch.setattr(ai_memory_search, "cosine_similarity", lambda left, right: 1.0)
    world.add(
        "card1",
        CONCLUSION,
        source="topic_card",
        kind="fact",
        category="fact",
        evidence_ids=["f1"],
    )
    _fact(world, "f1", "redis is the queue, garnet is not", created_at="2026-12-02T09:00:00+00:00")
    world.vectors.update({"card1": [1.0], "f1": [1.0]})

    brief = memory_brief(limit=10)
    by_id = {item["id"]: item for item in brief["memories"]}

    assert {"card1", "f1"} == set(by_id)
    assert "f1" not in by_id["card1"].get("folded_ids", [])
    assert "card1" not in by_id["f1"].get("folded_ids", [])


def test_topic_card_is_not_a_distill_episode() -> None:
    payload = {"source": "topic_card", "kind": "fact", "category": "fact", "data": PLAIN_FACT}

    assert bg._is_distill_episode(payload) is False


def test_evolution_batch_excludes_topic_cards(world: World) -> None:
    world.add("card1", CONCLUSION, source="topic_card", kind="fact", category="fact")

    assert bg._evolution_batch(limit=10) == []


def test_memory_add_and_search_never_call_the_topic_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("topic model must not run on add or search")

    monkeypatch.setattr(rt, "_llm_summary", refuse)
    added = ai_memory_write.memory_add(PLAIN_FACT)
    found = memory_search(PLAIN_FACT, mode="semantic")

    assert added["ok"] is True
    assert found["ok"] is True
