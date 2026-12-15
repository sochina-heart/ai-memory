"""Tests for the bundled web UI static host."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.static_site import StaticSite

Scope = dict[str, Any]
Message = dict[str, Any]


class EchoApp:
    def __init__(self) -> None:
        self.called = False

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"api"})


def run(app: Any, path: str, method: str = "GET") -> list[Message]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app({"type": "http", "path": path, "method": method, "headers": []}, receive, send))
    return sent


def make_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>app</html>", encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log(1)", encoding="utf-8")
    return dist


def test_disabled_without_dist_passes_through(tmp_path: Path) -> None:
    inner = EchoApp()
    site = StaticSite(inner, tmp_path / "missing")
    sent = run(site, "/memories")
    assert inner.called
    assert sent[0]["status"] == 200


def test_root_and_spa_fallback_serve_index(tmp_path: Path) -> None:
    inner = EchoApp()
    site = StaticSite(inner, make_dist(tmp_path))
    for path in ("/", "/memories", "/config/models"):
        sent = run(site, path)
        assert not inner.called
        assert sent[0]["status"] == 200
        assert sent[1]["body"] == b"<html>app</html>"


def test_assets_served_with_immutable_cache(tmp_path: Path) -> None:
    site = StaticSite(EchoApp(), make_dist(tmp_path))
    sent = run(site, "/assets/app.js")
    assert sent[0]["status"] == 200
    assert sent[1]["body"] == b"console.log(1)"
    headers = dict(sent[0]["headers"])
    assert b"immutable" in headers[b"cache-control"]


def test_reserved_paths_pass_through(tmp_path: Path) -> None:
    inner = EchoApp()
    site = StaticSite(inner, make_dist(tmp_path))
    for path in ("/mcp", "/mcp/", "/dashboard/summary", "/activity/api", "/healthz"):
        sent = run(site, path)
        assert inner.called, path
        assert sent[1]["body"] == b"api"


def test_traversal_does_not_escape_dist(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("leak", encoding="utf-8")
    site = StaticSite(EchoApp(), make_dist(tmp_path))
    sent = run(site, "/../secret.txt")
    assert sent[0]["status"] == 404
