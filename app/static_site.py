"""ASGI static site host for the bundled web UI.

Serves the built Vite bundle from ``web/dist`` on the same port as the MCP,
``/activity`` and ``/dashboard`` endpoints. Reserved API prefixes always pass
through to the inner app; everything else falls back to ``index.html`` so the
single-page app can route client-side. Missing build output disables the site.
"""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("ai-memory-mcp")

Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

RESERVED_PREFIXES = ("/mcp", "/activity", "/dashboard", "/metrics", "/healthz", "/health")
IMMUTABLE_PREFIX = "/assets/"


def _is_reserved(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in RESERVED_PREFIXES)


class StaticSite:
    """Serve built web assets, or pass through when no build is present."""

    def __init__(self, app: ASGIApp, dist: Path) -> None:
        self.app = app
        self.dist = dist.resolve() if dist else None
        self.index = self.dist / "index.html" if self.dist is not None else None
        self.enabled = bool(self.index and self.index.is_file())
        if self.dist is not None and not self.enabled:
            logger.info("web bundle not found at %s; static site disabled", self.dist)

    def _resolve(self, path: str) -> Path | None:
        """Map a URL path to a file under dist; reject traversal and escapes."""
        if self.dist is None or _is_reserved(path):
            return None
        rel = path.lstrip("/")
        if not rel or ".." in Path(rel).parts:
            return None
        try:
            candidate = (self.dist / rel).resolve()
        except (OSError, RuntimeError):
            return None
        if candidate != self.dist and self.dist not in candidate.parents:
            return None
        if candidate.is_file():
            return candidate
        return None

    async def _send_file(self, send: Send, path: Path, *, cache: str) -> None:
        content = path.read_bytes()
        media, _ = mimetypes.guess_type(path.name)
        headers = [
            (b"content-type", (media or "application/octet-stream").encode("ascii")),
            (b"content-length", str(len(content)).encode("ascii")),
            (b"cache-control", cache.encode("ascii")),
            (b"x-content-type-options", b"nosniff"),
        ]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": content})

    async def _not_found(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            }
        )
        await send({"type": "http.response.body", "body": b"not found"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not self.enabled:
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "/")
        method = str(scope.get("method") or "GET").upper()
        if method not in {"GET", "HEAD"} or _is_reserved(path):
            await self.app(scope, receive, send)
            return

        if path == "/":
            await self._send_file(send, self.index, cache="no-cache")
            return

        asset = self._resolve(path)
        if asset is not None:
            cache = (
                "public, max-age=31536000, immutable"
                if path.startswith(IMMUTABLE_PREFIX)
                else "no-cache"
            )
            await self._send_file(send, asset, cache=cache)
            return

        if "." in Path(path).name:
            await self._not_found(send)
            return

        await self._send_file(send, self.index, cache="no-cache")
