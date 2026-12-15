"""Graph strategies. The projection store stays registered, deprecated, and retired.

``@register`` adds a strategy. ``@deprecated`` marks one that is used only when
no current strategy is selected. ``retired`` means the strategy is never
selected. Graphiti is the current strategy.
"""

from __future__ import annotations

from typing import Any, Protocol


class GraphStrategy(Protocol):
    name: str
    label: str
    deprecated: bool
    retired: bool

    @staticmethod
    def selected() -> bool:
        """True when this strategy should serve the request."""


_REGISTRY: dict[str, type] = {}
_ORDER: list[str] = []


def register(cls: type) -> type:
    """Decorator: keep this strategy in the registry."""
    name = cls.name
    if name not in _REGISTRY:
        _ORDER.append(name)
    _REGISTRY[name] = cls
    return cls


def deprecated(cls: type) -> type:
    """Decorator: this strategy remains available, and is not the default."""
    cls.deprecated = True
    return cls


@register
@deprecated
class ProjectionStore:
    """Neo4j projection of memory nodes. Deprecated in favor of Graphiti."""

    name = "projection"
    label = "Neo4j 投影"
    deprecated = True
    retired = True

    @staticmethod
    def selected() -> bool:
        return False


@register
class GraphitiStore:
    """Entity graph on its own Bolt endpoint."""

    name = "graphiti"
    label = "Graphiti"
    deprecated = False
    retired = False

    @staticmethod
    def selected() -> bool:
        from app import graphiti_memory

        return graphiti_memory.enabled()


def names() -> tuple[str, ...]:
    return tuple(_ORDER)


def get(name: str) -> type:
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(name) from exc


def active() -> type:
    """Graphiti when it is on. The retired projection is not a live strategy."""
    for name in _ORDER:
        store = _REGISTRY[name]
        if store.selected() and not store.deprecated and not store.retired:
            return store
    for name in _ORDER:
        store = _REGISTRY[name]
        if store.selected() and not store.retired:
            return store
    return _REGISTRY["projection"]


def projection_selected() -> bool:
    store = active()
    return store.name == "projection" and not store.retired


def current_name() -> str:
    """Name of the strategy that serves this process."""
    return str(active().name)


def _idle(name: str) -> Any:
    if name == "related_ids":
        return []
    if name in {"related_channel", "related_scored"}:
        return [], False
    if name in {"overview", "normalize"}:
        return {"status": "disabled"}
    return None


class ProjectionGate:
    """Forwards to the projection driver only while that strategy is selected."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    @property
    def enabled(self) -> bool:
        return projection_selected() and bool(self._inner.enabled)

    def connected(self) -> bool:
        if not self.enabled:
            return False
        return bool(self._inner.connected())

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            if not projection_selected():
                return _idle(name)
            return attr(*args, **kwargs)

        return call
