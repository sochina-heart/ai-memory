"""Tests for the Granian ASGI app factory.

A spawned Granian worker starts with fresh module globals. ``_asgi_app_factory``
must reopen the shared backends before serving, while leaving dictionary sync
and the consumer threads in the parent process. Every collaborator is patched,
so no test opens a socket or starts a real consumer thread.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_background,
    ai_memory_mcp,
    ai_memory_runtime,
    dictionaries,
    document_parser,
)
from tests.fakes import World


@pytest.fixture
def factory_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace every factory collaborator with a no-op that logs its name."""
    calls: list[str] = []

    def step(name: str):
        def run() -> None:
            calls.append(name)

        return run

    monkeypatch.setattr(ai_memory_runtime, "load_secret_guard", step("guard"))
    monkeypatch.setattr(document_parser, "bootstrap", step("bootstrap"))
    monkeypatch.setattr(ai_memory_runtime, "_connect_memory", step("connect"))
    monkeypatch.setattr(ai_memory_background, "_configure_embed_cache", step("embed_cache"))
    monkeypatch.setattr(ai_memory_background, "_configure_distill_queue", step("distill_queue"))
    monkeypatch.setattr(
        ai_memory_background, "_configure_doc_ingest_queue", step("doc_ingest_queue")
    )
    monkeypatch.setattr(ai_memory_background, "_build_asgi_app", step("build"))
    return calls


def test_factory_opens_backends_in_order_and_returns_built_app(
    factory_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = object()

    def build() -> object:
        factory_calls.append("build")
        return sentinel

    monkeypatch.setattr(ai_memory_background, "_build_asgi_app", build)

    result = ai_memory_mcp._asgi_app_factory()

    assert result is sentinel
    assert factory_calls == [
        "guard",
        "bootstrap",
        "connect",
        "embed_cache",
        "distill_queue",
        "doc_ingest_queue",
        "build",
    ]
    # All three configure steps sit after connect and before build, exactly once.
    assert factory_calls.count("embed_cache") == 1
    assert factory_calls.count("distill_queue") == 1
    assert factory_calls.count("doc_ingest_queue") == 1


def test_factory_does_not_sync_dictionaries(
    factory_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del factory_calls

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("dictionary sync belongs in _serve(), not the worker factory")

    monkeypatch.setattr(dictionaries, "ensure_synced", boom)

    ai_memory_mcp._asgi_app_factory()


def test_factory_starts_no_consumer_threads(
    factory_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del factory_calls
    started: list[str | None] = []
    real_thread = threading.Thread

    class SpyThread(real_thread):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            started.append(kwargs.get("name"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ai_memory_mcp.threading, "Thread", SpyThread)

    ai_memory_mcp._asgi_app_factory()

    assert not [name for name in started if name in {"ai-memory-distill", "ai-memory-doc-ingest"}]


def test_factory_reopens_shared_backends_visible_to_health(
    world: World,
    factory_calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del factory_calls
    world.qdrant.collection_info = SimpleNamespace(
        points_count=0, indexed_vectors_count=0, segments_count=1
    )

    def configure_embed_cache() -> None:
        monkeypatch.setattr(ai_memory_runtime, "EMBED_CACHE", SimpleNamespace(name="garnet"))
        monkeypatch.setattr(ai_memory_runtime, "DOC_EMBED_CACHE", SimpleNamespace(name="garnet"))

    def configure_distill_queue() -> None:
        monkeypatch.setattr(
            ai_memory_runtime,
            "_DISTILL_QUEUE",
            SimpleNamespace(name="nats", depth=lambda: 0),
        )

    def configure_doc_ingest_queue() -> None:
        monkeypatch.setattr(ai_memory_runtime, "_DOC_INGEST_QUEUE", SimpleNamespace(name="nats"))

    monkeypatch.setattr(ai_memory_background, "_configure_embed_cache", configure_embed_cache)
    monkeypatch.setattr(ai_memory_background, "_configure_distill_queue", configure_distill_queue)
    monkeypatch.setattr(
        ai_memory_background, "_configure_doc_ingest_queue", configure_doc_ingest_queue
    )

    ai_memory_mcp._asgi_app_factory()

    assert ai_memory_runtime.EMBED_CACHE.name == "garnet"
    assert ai_memory_runtime.DOC_EMBED_CACHE.name == "garnet"
    assert ai_memory_runtime._DISTILL_QUEUE.name == "nats"
    assert ai_memory_runtime._DOC_INGEST_QUEUE.name == "nats"

    result = ai_memory_mcp.memory_health()

    assert result["ok"] is True
    assert result["embed_cache"] == "garnet"
    assert result["distill_queue"] == "nats"
