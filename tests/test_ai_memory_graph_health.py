"""Coverage for the MCP tools in `app.ai_memory_mcp` — 健康检查的图开关.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_runtime, graph_store
from tests.fakes import _patch_hub


def _select_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")


class _HealthInner:
    def __init__(self, *, enabled: bool = True, connected: bool = True) -> None:
        self.enabled = enabled
        self.result = connected
        self.calls = 0

    def connected(self) -> bool:
        self.calls += 1
        return self.result


def _install_health_gate(monkeypatch: pytest.MonkeyPatch, inner: _HealthInner) -> None:
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)
    monkeypatch.setattr(ai_memory_runtime, "GRAPH", graph_store.ProjectionGate(inner))
    monkeypatch.setattr(ai_memory_background, "_read_graphiti_state", lambda: None)
    monkeypatch.setattr(ai_memory_runtime, "_last_backup_at", lambda: None)


# --- 健康检查的图开关 ------------------------------------------------------


def test_health_graphiti_selected_reports_no_neo4j(monkeypatch: pytest.MonkeyPatch) -> None:
    _select_graphiti(monkeypatch)
    inner = _HealthInner(enabled=True)
    _install_health_gate(monkeypatch, inner)

    result = ai_memory_mcp.memory_health()

    assert result["neo4j"] is False
    assert result["neo4j_connected"] is None
    assert inner.calls == 0


def test_health_reports_no_projection_connection_when_retired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    inner = _HealthInner(enabled=True, connected=True)
    _install_health_gate(monkeypatch, inner)

    result = ai_memory_mcp.memory_health()

    assert result["neo4j"] is False
    assert result["neo4j_connected"] is None
    assert inner.calls == 0


def test_health_inner_disabled_reports_no_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    inner = _HealthInner(enabled=False, connected=True)
    _install_health_gate(monkeypatch, inner)

    result = ai_memory_mcp.memory_health()

    assert result["neo4j"] is False
    assert result["neo4j_connected"] is None
    assert inner.calls == 0
