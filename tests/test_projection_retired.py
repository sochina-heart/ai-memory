"""投影库退役：目录标记、导出跳过、策略和门都不再启用投影。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import graph_store, graphiti_memory, secret_store


class _Inner:
    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.calls: list[str] = []

    def connected(self) -> bool:
        self.calls.append("connected")
        return True

    def relate(self, *args: Any, **kwargs: Any) -> str:
        self.calls.append("relate")
        return "inner-relate"

    def related_ids(self, *args: Any, **kwargs: Any) -> list[str]:
        self.calls.append("related_ids")
        return ["related-1"]


def _no_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)


def test_catalog_marks_neo4j_retired_but_not_current_kinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _no_store(monkeypatch, tmp_path)

    kinds = {row["kind"]: row for row in secret_store.catalog()["kinds"]}

    assert kinds["neo4j"]["deprecated"] is True
    assert kinds["neo4j"]["retired"] is True
    assert kinds["neo4j"]["label"] == "Neo4j 投影（已弃用）"
    for name in ("graphiti", "qdrant"):
        assert "deprecated" not in kinds[name]
        assert "retired" not in kinds[name]


def test_export_skips_retired_neo4j_but_the_profile_still_reads_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    public = {"uri": "bolt+ssc://127.0.0.1:7687", "user": "neo4j", "database": "neo4j"}

    store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
    try:
        store.save("neo4j", "default", public, {"password": "graph-secret"}, select=True)
        exported = store.export_environ()
        saved = store.list_public("neo4j")
    finally:
        store.close()

    for key in (
        "AI_MEMORY_NEO4J_URI",
        "AI_MEMORY_NEO4J_USER",
        "AI_MEMORY_NEO4J_DATABASE",
        "AI_MEMORY_NEO4J_PASSWORD",
    ):
        assert key not in exported
    assert saved[0]["public"] == public


def test_empty_graphiti_uri_keeps_the_name_but_no_live_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")

    assert graphiti_memory.enabled() is False
    assert graph_store.current_name() == "projection"
    assert graph_store.projection_selected() is False

    inner = _Inner(enabled=True)
    gate = graph_store.ProjectionGate(inner)
    assert gate.enabled is False
    assert gate.relate("u", source="a", relation="r", target="b") is None
    assert inner.calls == []


def test_shared_bolt_stays_graphiti(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt+ssc://127.0.0.1:7687")

    assert graphiti_memory.enabled() is True
    assert graph_store.current_name() == "graphiti"
    assert graph_store.projection_selected() is False


def test_neither_strategy_selected_still_names_projection_without_selecting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(graph_store.ProjectionStore, "selected", staticmethod(lambda: False))
    monkeypatch.setattr(graph_store.GraphitiStore, "selected", staticmethod(lambda: False))

    assert graph_store.active().name == "projection"
    assert graph_store.projection_selected() is False
