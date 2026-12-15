"""图策略登记、选中与投影门：不连 Neo4j，也不构造任何驱动。"""

from __future__ import annotations

from typing import Any

import pytest

from app import graph_store


class _RecordingInner:
    """记录调用的投影驱动替身，enabled 可切换。"""

    def __init__(self, *, enabled: bool = True, uri: str = "bolt://inner:7687") -> None:
        self.enabled = enabled
        self._uri = uri
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.calls.append((name, args, kwargs))

    def connected(self) -> bool:
        self._record("connected", (), {})
        return True

    def relate(self, *args: Any, **kwargs: Any) -> str:
        self._record("relate", args, kwargs)
        return "inner-relate"

    def upsert(self, *args: Any, **kwargs: Any) -> str:
        self._record("upsert", args, kwargs)
        return "inner-upsert"

    def supersede(self, *args: Any, **kwargs: Any) -> str:
        self._record("supersede", args, kwargs)
        return "inner-supersede"

    def cite(self, *args: Any, **kwargs: Any) -> str:
        self._record("cite", args, kwargs)
        return "inner-cite"

    def delete(self, *args: Any, **kwargs: Any) -> str:
        self._record("delete", args, kwargs)
        return "inner-delete"

    def related_ids(self, *args: Any, **kwargs: Any) -> list[str]:
        self._record("related_ids", args, kwargs)
        return ["related-1"]

    def related_channel(self, *args: Any, **kwargs: Any) -> tuple[list[str], bool]:
        self._record("related_channel", args, kwargs)
        return ["channel-1"], True

    def related_scored(self, *args: Any, **kwargs: Any) -> tuple[list[tuple[str, float]], bool]:
        self._record("related_scored", args, kwargs)
        return [("scored-1", 1.0)], True

    def overview(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self._record("overview", args, kwargs)
        return {"status": "ok"}

    def normalize(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self._record("normalize", args, kwargs)
        return {"status": "ok"}


# --- 策略登记 --------------------------------------------------------------


def test_registry_names_and_labels() -> None:
    assert graph_store.names() == ("projection", "graphiti")
    assert graph_store.ProjectionStore.deprecated is True
    assert graph_store.ProjectionStore.label == "Neo4j 投影"
    assert graph_store.GraphitiStore.deprecated is False
    assert graph_store.GraphitiStore.label == "Graphiti"


def test_registry_get_and_missing() -> None:
    assert graph_store.get("projection") is graph_store.ProjectionStore
    assert graph_store.get("graphiti") is graph_store.GraphitiStore
    with pytest.raises(KeyError):
        graph_store.get("missing")


def test_both_selected_prefers_the_nondeprecated_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(graph_store.ProjectionStore, "selected", staticmethod(lambda: True))
    monkeypatch.setattr(graph_store.GraphitiStore, "selected", staticmethod(lambda: True))

    assert graph_store.active().name == "graphiti"
    assert graph_store.current_name() == "graphiti"
    assert graph_store.projection_selected() is False


def test_neither_selected_falls_back_to_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_store.ProjectionStore, "selected", staticmethod(lambda: False))
    monkeypatch.setattr(graph_store.GraphitiStore, "selected", staticmethod(lambda: False))

    assert graph_store.active().name == "projection"
    assert graph_store.current_name() == "projection"
    assert graph_store.projection_selected() is False


# --- 按地址选中 ------------------------------------------------------------


def test_distinct_endpoints_select_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt+ssc://127.0.0.1:7687")

    assert graph_store.current_name() == "graphiti"
    assert graph_store.projection_selected() is False


def test_empty_graphiti_uri_selects_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")

    assert graph_store.current_name() == "projection"
    assert graph_store.projection_selected() is False

    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "")
    assert graph_store.current_name() == "projection"
    assert graph_store.projection_selected() is False


def test_shared_endpoint_selects_graphiti(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt+ssc://127.0.0.1:7687")

    assert graph_store.current_name() == "graphiti"
    assert graph_store.projection_selected() is False


# --- 投影门 ----------------------------------------------------------------


def test_gate_is_idle_when_graphiti_is_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    inner = _RecordingInner(enabled=True)
    gate = graph_store.ProjectionGate(inner)

    assert gate.enabled is False
    assert gate.connected() is False
    assert gate.relate("u", source="a", relation="r", target="b") is None
    assert gate.upsert(memory_id="m") is None
    assert gate.supersede(new_id="n", old_id="o") is None
    assert gate.cite("m") is None
    assert gate.delete("m") is None
    assert gate.related_ids(["u"], ["t"], ["s"]) == []
    assert gate.related_channel(["u"], ["t"], ["s"]) == ([], False)
    assert gate.related_scored(["u"], ["t"], ["s"]) == ([], False)
    assert gate.overview(["u"]) == {"status": "disabled"}
    assert gate.normalize("x") == {"status": "disabled"}
    assert gate._uri == inner._uri
    assert inner.calls == []


def test_gate_is_idle_when_projection_is_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    inner = _RecordingInner(enabled=True)
    gate = graph_store.ProjectionGate(inner)

    assert gate.enabled is False
    assert gate.connected() is False
    assert gate.relate("u", source="a", relation="r", target="b") is None
    assert gate.related_ids(["u"], ["t"], ["s"]) == []
    assert inner.calls == []


def test_gate_does_not_forward_even_when_inner_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    inner = _RecordingInner(enabled=False)
    gate = graph_store.ProjectionGate(inner)

    assert gate.enabled is False
    assert gate.connected() is False
    assert gate.relate("u", source="a") is None
    assert inner.calls == []
