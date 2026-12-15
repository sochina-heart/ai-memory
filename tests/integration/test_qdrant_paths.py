"""Core memory paths against a dedicated 服务器 Qdrant collection (`ai-memory-v4-test`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_mcp, policy

pytestmark = pytest.mark.integration


def test_add_and_get_round_trip(live_qdrant: Any) -> None:
    added = ai_memory_mcp.memory_add(
        "integration qdrant listens on 6333",
        category="fact",
        project="ai-memory-itest",
    )
    assert added["ok"] is True
    assert added["count"] == 1
    memory_id = added["ids"][0]

    got = ai_memory_mcp.memory_get(memory_id)
    assert got["ok"] is True
    assert got["found"] is True
    assert "6333" in got["memory"]["memory"]
    assert got["memory"]["scope"] == "project"


def test_dedupe_skips_second_write(live_qdrant: Any) -> None:
    first = ai_memory_mcp.memory_add("keep the distill queue on redis", category="decision")
    second = ai_memory_mcp.memory_add("KEEP the distill queue on  redis.", category="decision")

    assert first["ok"] is True and first["count"] == 1
    assert second["ok"] is True
    assert second["count"] == 0
    assert second["ids"] == first["ids"]
    assert second["deduped"]


def test_supersede_hides_old_and_rewinds_with_as_of(live_qdrant: Any) -> None:
    first = ai_memory_mcp.memory_add("use Redis for the queue", category="decision")
    old_id = first["ids"][0]
    second = ai_memory_mcp.memory_add(
        "use SQLite for the queue",
        category="decision",
        supersedes=old_id,
    )
    assert second["ok"] is True
    assert second["superseded"] is True
    new_id = second["ids"][0]

    current = ai_memory_mcp.memory_search("queue", mode="keyword")
    assert [item["id"] for item in current["results"]] == [new_id]

    past = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    # Stamp the old point as if it existed yesterday and was invalidated just now.
    live_qdrant.client.set_payload(
        collection_name=live_qdrant.collection,
        payload={
            "created_at": (datetime.now(UTC) - timedelta(days=2)).isoformat(),
            "invalid_at": datetime.now(UTC).isoformat(),
        },
        points=[old_id],
    )
    rewound = ai_memory_mcp.memory_search("queue", mode="keyword", as_of=past)
    assert [item["id"] for item in rewound["results"]] == [old_id]


def test_cold_skipped_by_search_but_kept_in_brief(live_qdrant: Any) -> None:
    added = ai_memory_mcp.memory_add("qdrant cold-path probe listens on 6333", category="fact")
    memory_id = added["ids"][0]
    live_qdrant.client.set_payload(
        collection_name=live_qdrant.collection,
        payload={"storage_tier": policy.STORAGE_COLD},
        points=[memory_id],
    )

    hidden = ai_memory_mcp.memory_search("6333", mode="keyword")
    assert hidden["results"] == []

    shown = ai_memory_mcp.memory_search("6333", mode="keyword", include_cold=True)
    assert [item["id"] for item in shown["results"]] == [memory_id]
    assert shown["results"][0]["storage_tier"] == policy.STORAGE_HOT

    # Reset to cold and confirm brief still surfaces it (Q1 behaviour).
    live_qdrant.client.set_payload(
        collection_name=live_qdrant.collection,
        payload={"storage_tier": policy.STORAGE_COLD},
        points=[memory_id],
    )
    brief = ai_memory_mcp.memory_brief()
    assert any(item["id"] == memory_id for item in brief["memories"])


def test_list_offset_and_purge_old_superseded(live_qdrant: Any) -> None:
    ids: list[str] = []
    for index in range(3):
        result = ai_memory_mcp.memory_add(f"list page fact {index} unique-{index}", category="fact")
        ids.append(result["ids"][0])

    page = ai_memory_mcp.memory_list(limit=1, offset=1)
    assert page["ok"] is True
    assert page["total"] == 3
    assert page["offset"] == 1
    assert len(page["results"]) == 1

    # Mark the oldest-style superseded+expired point for physical purge.
    victim = ids[0]
    live_qdrant.client.set_payload(
        collection_name=live_qdrant.collection,
        payload={
            "superseded_by": ids[1],
            "invalid_at": "2020-01-01T00:00:00+00:00",
            "expiration_date": "2020-01-02",
            "updated_at": "2020-01-01T00:00:00+00:00",
        },
        points=[victim],
    )
    removed = bg._purge_batch(limit=10)
    assert removed == 1
    assert ai_memory_mcp.memory_get(victim)["found"] is False


def test_semantic_search_uses_real_qdrant_filters(
    live_qdrant: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.fakes import _patch_hub

    # Deterministic fake vectors are not semantically meaningful; accept any score
    # so this asserts the live query_points + user_id filter path, not ranking quality.
    _patch_hub(monkeypatch, "DENSE_MIN_SCORE", -1.0)
    added = ai_memory_mcp.memory_add("postgres connection pool size is 20", category="fact")
    memory_id = added["ids"][0]

    result = ai_memory_mcp.memory_search("unrelated query text", mode="semantic", limit=5)
    assert result["ok"] is True
    assert [item["id"] for item in result["results"]] == [memory_id]
