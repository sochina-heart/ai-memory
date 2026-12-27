"""Safe display URLs for logs and status responses."""

from __future__ import annotations

import urllib.parse


def display_url(url: str) -> str:
    """Return scheme://host[:port], dropping userinfo, path, query, and fragment."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urllib.parse.urlunsplit((parts.scheme, netloc, "", "", ""))
