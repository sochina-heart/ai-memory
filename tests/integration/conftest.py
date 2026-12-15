"""Live Qdrant fixtures for integration tests against a dedicated 服务器 collection.

Opt in with `AI_MEMORY_INTEGRATION=1`. The collection name must end with `_test` so a
misconfigured run cannot wipe `ai-memory-v4`. Vectors are deterministic fakes: these
tests check Qdrant filter / payload behaviour, not the embedding provider.
"""

from __future__ import annotations

import hashlib
import math
import os
import ssl
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client import QdrantClient, models

from app import ai_memory_runtime as rt
from app import store as store_lib
from app import vectors as vectors_lib
from tests.fakes import FakeGraph, FakeLLM, _patch_hub

INTEGRATION_ENABLED = os.getenv("AI_MEMORY_INTEGRATION", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
DEFAULT_COLLECTION = "ai-memory-v4-test"
# 这个集合装着从 NAS 导入的真实数据。live_qdrant 会重建集合（清空所有点），
# 默认禁止在这份数据上动手；要跑会写数据的旧集成用例，请改用其它 *_test 集合。
PROTECTED_COLLECTIONS = frozenset({"ai-memory-v4-test"})
RESET_PROTECTED_ENV = "AI_MEMORY_INTEGRATION_RESET_PROTECTED"


def _assert_collection_writable(client: Any, collection: str) -> None:
    """Refuse to clear a protected collection that already holds imported data."""
    if collection not in PROTECTED_COLLECTIONS:
        return
    if os.getenv(RESET_PROTECTED_ENV, "").strip().lower() in {"1", "true", "yes"}:
        return
    names = {item.name for item in client.get_collections().collections}
    if collection not in names:
        return
    points = int(client.get_collection(collection).points_count or 0)
    if points:
        pytest.fail(
            f"refusing to clear {collection} ({points} points); "
            f"set AI_MEMORY_INTEGRATION_COLLECTION to another *_test collection, "
            f"or {RESET_PROTECTED_ENV}=1 to allow the reset explicitly"
        )


class DeterministicEmbedder:
    """Stable unit vectors so dense search is repeatable without a remote embed API."""

    def __init__(self, dims: int) -> None:
        self.dims = dims

    def embed(self, text: str, action: str = "search") -> list[float]:
        del action
        seed = text.encode("utf-8")
        digest = hashlib.sha256(seed).digest()
        values: list[float] = []
        while len(values) < self.dims:
            digest = hashlib.sha256(digest + seed).digest()
            values.extend((byte / 255.0) * 2.0 - 1.0 for byte in digest)
        vector = values[: self.dims]
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]


def _integration_collection() -> str:
    name = (
        os.getenv("AI_MEMORY_INTEGRATION_COLLECTION", DEFAULT_COLLECTION).strip()
        or DEFAULT_COLLECTION
    )
    if name not in PROTECTED_COLLECTIONS and not name.endswith("_test"):
        raise pytest.UsageError(
            f"AI_MEMORY_INTEGRATION_COLLECTION={name!r} must end with '_test' "
            "(refusing to touch a production-looking collection)"
        )
    if name in {"ai-memory", "ai-memory-v4"}:
        raise pytest.UsageError(f"refusing to use production collection {name!r}")
    return name


def _integration_dims() -> int:
    raw = os.getenv("AI_MEMORY_INTEGRATION_DIMS") or os.getenv("AI_MEMORY_EMBED_DIMS") or "2048"
    try:
        dims = int(raw)
    except ValueError as exc:
        raise pytest.UsageError(f"invalid embedding dims {raw!r}") from exc
    if dims <= 0:
        raise pytest.UsageError(f"embedding dims must be positive, got {dims}")
    return dims


def _open_live_client() -> QdrantClient:
    grpc_options = None
    verify: bool | ssl.SSLContext = True
    if rt.QDRANT_HTTPS and Path(rt.QDRANT_CA).is_file():
        grpc_options = {"root_certificates": Path(rt.QDRANT_CA).read_bytes()}
        verify = ssl.create_default_context(cafile=rt.QDRANT_CA)
        if not rt.QDRANT_TLS_VERIFY_HOSTNAME:
            verify.check_hostname = False
    return QdrantClient(
        host=rt.QDRANT_HOST,
        port=rt.QDRANT_PORT,
        grpc_port=rt.QDRANT_GRPC_PORT,
        prefer_grpc=rt.QDRANT_PREFER_GRPC,
        api_key=os.getenv("AI_MEMORY_QDRANT_API_KEY", "").strip() or None,
        https=rt.QDRANT_HTTPS,
        verify=verify,
        grpc_options=grpc_options,
        check_compatibility=False,
        timeout=30,
    )


def _recreate_collection(client: QdrantClient, name: str, dims: int) -> None:
    names = {item.name for item in client.get_collections().collections}
    if name in names:
        info = client.get_collection(name)
        actual = vectors_lib.dense_size(info.config.params.vectors)
        if actual != dims:
            client.delete_collection(collection_name=name)
            names.discard(name)
        else:
            # Empty filter matches every point (Qdrant semantics).
            client.delete(
                collection_name=name,
                points_selector=models.FilterSelector(filter=models.Filter()),
                wait=True,
            )
            return
    client.create_collection(
        collection_name=name,
        vectors_config=models.VectorParams(size=dims, distance=models.Distance.COSINE),
    )


@pytest.fixture()
def live_qdrant(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Wire MCP tools to the server Qdrant test collection; skip when not opted in."""
    if not INTEGRATION_ENABLED:
        pytest.skip("set AI_MEMORY_INTEGRATION=1 to run live Qdrant tests")

    collection = _integration_collection()
    dims = _integration_dims()
    try:
        client = _open_live_client()
        client.get_collections()
    except Exception as exc:
        # Opted in: a bad host/port must fail the run, not look like a green skip.
        pytest.fail(f"live Qdrant unreachable ({rt.QDRANT_HOST}:{rt.QDRANT_PORT}): {exc}")

    _assert_collection_writable(client, collection)
    _recreate_collection(client, collection, dims)

    store = store_lib.MemoryStore(
        client=client,
        collection=collection,
        embedder=DeterministicEmbedder(dims),  # type: ignore[arg-type]
        llm=FakeLLM(),  # type: ignore[arg-type]
    )

    _patch_hub(monkeypatch, "QDRANT_CLIENT", client)
    _patch_hub(monkeypatch, "COLLECTION", collection)
    _patch_hub(monkeypatch, "EMBED_DIMS", dims)
    _patch_hub(monkeypatch, "memory", store)
    _patch_hub(monkeypatch, "GRAPH", FakeGraph())
    _patch_hub(monkeypatch, "HYBRID_CACHE", rt._HybridIndexCache())
    _patch_hub(monkeypatch, "VECTOR_STORE", "qdrant")
    _patch_hub(monkeypatch, "DEDUPE_ENABLED", True)
    _patch_hub(monkeypatch, "WRITE_LOCK_TIMEOUT", 5.0)
    _patch_hub(monkeypatch, "COLD", True)
    _patch_hub(monkeypatch, "_enqueue_distill", lambda *_args, **_kwargs: None)
    _patch_hub(
        monkeypatch,
        "RERANK",
        __import__("app.rerank", fromlist=["RerankStore"]).RerankStore(tmp_path / "rerank.json"),
    )

    return SimpleNamespace(client=client, collection=collection, dims=dims, store=store)
