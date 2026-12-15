"""Graphiti 图页的 HTTP 端点：用哪套凭据、连哪个端口、没配置时怎么回答。

不连 Neo4j。httpx 客户端整个替换成假对象，没配置的连接根本不会被构造。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import pytest

from app import graph_view as gv
from app import secret_store


def _no_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("没配置图库时不应构造 httpx 客户端")

    monkeypatch.setattr(gv.httpx, "Client", fail)


def _no_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's secret store must not rewrite the env under the assertions."""
    monkeypatch.setattr(secret_store, "overlay_process_environ", lambda: False)


def _clear_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_GRAPHITI_HTTP_PORT", raising=False)


def test_without_a_graphiti_uri_the_view_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_PASSWORD", "neo4j-secret")
    _no_httpx(monkeypatch)
    _no_overlay(monkeypatch)

    assert gv._endpoint() is None
    result = gv.graph_view(10)

    assert result["ok"] is False
    assert result["error"] == "graph_not_configured"


def test_a_graphiti_uri_without_its_password_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.delenv("AI_MEMORY_GRAPHITI_PASSWORD", raising=False)
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_PASSWORD", "neo4j-secret")
    _no_httpx(monkeypatch)
    _no_overlay(monkeypatch)

    assert gv._endpoint() is None
    result = gv.graph_view(10)

    assert result["ok"] is False
    assert result["error"] == "graph_not_configured"


class _FakeResponse:
    status_code = 200
    text = ""

    def json(self) -> dict[str, Any]:
        return {"results": [{"data": []}], "errors": []}


class _FakeClient:
    """Context manager standing in for `httpx.Client`; records the one POST."""

    posts: list[dict[str, Any]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *args: Any) -> None:
        del args

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        type(self).posts.append({"url": url, **kwargs})
        return _FakeResponse()


def test_the_view_uses_its_own_host_port_and_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7688")
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_PASSWORD", "graphiti-secret")
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_USER", "graphiti-user")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "bolt://10.9.9.9:7687")
    monkeypatch.setenv("AI_MEMORY_NEO4J_PASSWORD", "neo4j-secret")
    _clear_ports(monkeypatch)
    _no_overlay(monkeypatch)
    _FakeClient.posts = []
    monkeypatch.setattr(gv.httpx, "Client", _FakeClient)

    result = gv.graph_view(5)

    assert result["ok"] is True
    assert result["rels"] == 0
    assert len(_FakeClient.posts) == 1
    post = _FakeClient.posts[0]
    parts = urlsplit(post["url"])
    assert parts.hostname == "127.0.0.1", "连的是 Graphiti，不是投影库的主机"
    assert parts.port == 7475, "7688 的 HTTP 端口是 7475"
    assert post["auth"] == ("graphiti-user", "graphiti-secret")
    assert "neo4j-secret" not in str(post["auth"])
