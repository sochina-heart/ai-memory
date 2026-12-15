"""Read-only integration tests against the imported real collection `ai-memory-v4-test`.

This fixture never recreates or clears the collection: the data was imported from
the NAS snapshot. Opt in with `AI_MEMORY_INTEGRATION=1`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from qdrant_client import QdrantClient, models

from app import ai_memory_mcp, ai_memory_search
from app import ai_memory_runtime as rt
from app.rerank import RerankStore
from tests.fakes import FakeGraph

pytestmark = pytest.mark.integration

REAL_COLLECTION = "ai-memory-v4-test"
INTEGRATION_ENABLED = os.getenv("AI_MEMORY_INTEGRATION", "").strip().lower() in {
    "1",
    "true",
    "yes",
}


def _local_api_key() -> str:
    key = os.getenv("AI_MEMORY_QDRANT_API_KEY", "").strip()
    if key:
        return key
    env_file = Path.home() / "doc" / "qdrant" / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("QDRANT__SERVICE__API_KEY="):
                return line.split("=", 1)[1].strip()
    pytest.skip("local Qdrant API key is not configured")


@pytest.fixture(scope="module")
def real_client() -> QdrantClient:
    """Connect to the local imported collection without modifying it."""
    if not INTEGRATION_ENABLED:
        pytest.skip("set AI_MEMORY_INTEGRATION=1 to run live Qdrant tests")
    client = QdrantClient(
        host=os.getenv("AI_MEMORY_QDRANT_HOST", "127.0.0.1"),
        port=int(os.getenv("AI_MEMORY_QDRANT_PORT", "6333")),
        api_key=_local_api_key(),
        https=False,
        check_compatibility=False,
        timeout=30,
    )
    try:
        info = client.get_collection(REAL_COLLECTION)
    except Exception as exc:  # pragma: no cover - depends on local service
        pytest.fail(f"collection {REAL_COLLECTION} is not available: {exc}")
    if int(info.points_count or 0) < 2000:
        pytest.skip(
            f"{REAL_COLLECTION} looks empty ({info.points_count} points); import the snapshot first"
        )
    return client


@pytest.fixture()
def real_hub(
    real_client: QdrantClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> QdrantClient:
    """Wire app tools to the real collection, faking only graph/rerank side effects."""
    monkeypatch.setattr(rt, "QDRANT_CLIENT", real_client)
    monkeypatch.setattr(rt, "COLLECTION", REAL_COLLECTION)
    monkeypatch.setattr(rt, "HYBRID_CACHE", rt._HybridIndexCache())
    monkeypatch.setattr(rt, "GRAPH", FakeGraph())
    monkeypatch.setattr(rt, "RERANK", RerankStore(tmp_path / "rerank.json"))
    monkeypatch.setattr(rt, "VECTOR_STORE", "qdrant")
    monkeypatch.setattr(rt, "ABSTAIN_COSINE_MIN", 0.0)
    monkeypatch.setattr(rt, "REVIEW_GATE", False)
    monkeypatch.setattr(rt, "TALLY", False)
    monkeypatch.setattr(rt, "_enqueue_distill", lambda *_args, **_kwargs: None)
    return real_client


def _sample(real_client: QdrantClient, limit: int = 500) -> list[Any]:
    points, _offset = real_client.scroll(
        collection_name=REAL_COLLECTION,
        limit=limit,
        with_payload=True,
        with_vectors=False,
    )
    return list(points)


# --- 真实集合的形状 -------------------------------------------------------


def test_real_collection_shape_and_vectors(real_client: QdrantClient) -> None:
    info = real_client.get_collection(REAL_COLLECTION)
    assert int(info.points_count or 0) >= 2000
    vectors = info.config.params.vectors
    assert getattr(vectors, "size", None) == 2048
    assert str(getattr(vectors, "distance", "")).lower() == "cosine"

    points, _offset = real_client.scroll(
        collection_name=REAL_COLLECTION,
        limit=3,
        with_payload=True,
        with_vectors=True,
    )
    assert points
    for point in points:
        assert len(point.vector or []) == 2048  # type: ignore[arg-type]
        payload = point.payload or {}
        assert str(payload.get("data") or "").strip()
        assert payload.get("user_id")


def test_real_scroll_filters_by_user_id(real_client: QdrantClient) -> None:
    points = _sample(real_client, limit=20)
    user_id = str((points[0].payload or {}).get("user_id") or "")
    assert user_id
    filtered, _offset = real_client.scroll(
        collection_name=REAL_COLLECTION,
        limit=50,
        scroll_filter=models.Filter(
            must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        ),
        with_payload=True,
    )
    assert filtered
    assert all((point.payload or {}).get("user_id") == user_id for point in filtered)


# --- 应用读路径 -----------------------------------------------------------


def test_real_memory_get_reads_imported_point(real_hub: QdrantClient) -> None:
    point = _sample(real_hub, limit=1)[0]
    text = str((point.payload or {}).get("data") or "")

    result = ai_memory_mcp.memory_get(str(point.id))
    assert result["ok"] is True and result["found"] is True
    assert result["memory"]["memory"].strip() == text.strip()
    assert result["memory"]["id"] == str(point.id)


def test_real_memory_history_walks_supersede_chain(real_hub: QdrantClient) -> None:
    superseded = next(
        (
            point
            for point in _sample(real_hub, limit=500)
            if (point.payload or {}).get("superseded_by")
        ),
        None,
    )
    assert superseded is not None, "imported collection should contain superseded points"
    target = str((superseded.payload or {}).get("superseded_by"))

    history = ai_memory_search.memory_history(str(superseded.id))
    assert history["ok"] is True
    ids = [version["id"] for version in history["versions"]]
    assert str(superseded.id) in ids
    assert target in ids


def test_real_keyword_search_over_imported_payloads(real_hub: QdrantClient) -> None:
    point = next(
        (
            item
            for item in _sample(real_hub, limit=500)
            if "flyway" in str((item.payload or {}).get("data") or "").lower()
        ),
        None,
    )
    assert point is not None, "imported collection should contain a Flyway memory"
    user_id = str((point.payload or {}).get("user_id"))

    results, note = ai_memory_search._keyword_search([(user_id, "project")], "flyway", 5)
    assert note is None
    assert str(point.id) in [item["id"] for item in results]


def test_real_brief_lists_global_memories(real_hub: QdrantClient) -> None:
    brief = ai_memory_mcp.memory_brief(limit=5)
    assert brief["ok"] is True
    assert brief["memories"]
    ids = [item["id"] for item in brief["memories"]]
    found = real_hub.retrieve(collection_name=REAL_COLLECTION, ids=ids, with_payload=False)
    assert [str(point.id) for point in found] == ids
