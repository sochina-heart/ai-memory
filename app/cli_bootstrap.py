"""Serve the client CLI file for one-time bootstrap and self-update.

The NAS process reads ``cli/ai-memory.py`` and never executes it. Default
responses omit the body so a model call cannot dump the whole script.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

_VERSION_RE = re.compile(r'^CLI_VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_VERSION_OK = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d+$")


def cli_source_path() -> Path:
    override = (os.getenv("AI_MEMORY_CLI_PATH") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "cli" / "ai-memory.py"


def _read_cli() -> tuple[Path, str, str, str]:
    path = cli_source_path()
    if not path.is_file():
        raise FileNotFoundError(f"cli file missing: {path}")
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError("cli file is empty")
    text = raw.decode("utf-8")
    match = _VERSION_RE.search(text)
    version = match.group(1).strip() if match else ""
    if not _VERSION_OK.fullmatch(version):
        raise ValueError("cli version is missing or invalid")
    digest = hashlib.sha256(raw).hexdigest()
    return path, text, version, digest


def memory_cli_bootstrap(include_body: bool = False) -> dict[str, Any]:
    """Return the deployed client CLI version and SHA-256.

    ``include_body=true`` also returns the script text. The default omits it.
    """
    try:
        _path, text, version, digest = _read_cli()
    except (OSError, UnicodeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    payload: dict[str, Any] = {
        "ok": True,
        "version": version,
        "sha256": digest,
    }
    if include_body:
        payload["body"] = text
    return payload
