"""Typed environment readers.

`.env.example` ships optional keys with blank values, so an empty value must
fall back to the documented default instead of aborting startup. Keys without
a default stay required, and malformed numbers fail loudly with the key name.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

_ENV_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _get(name: str) -> str | None:
    return os.getenv(name)


def read_str(name: str, default: str | None = None) -> str:
    raw = _get(name)
    if raw is None or not raw.strip():
        if default is None:
            raise RuntimeError(f"Missing required environment variable: {name}")
        return default
    return raw.strip()


def read_bool(name: str, default: bool = False) -> bool:
    raw = _get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise RuntimeError(f"{name} must be a boolean, got {raw!r}")


def read_int(name: str, default: int) -> int:
    raw = _get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from exc


def set_env_file(path: Path, updates: Mapping[str, str]) -> None:
    """Write keys into a dotenv file so they stay after this process exits."""
    for key, value in updates.items():
        if not key.isidentifier() or "\n" in value or "\r" in value:
            raise RuntimeError(f"refusing to write environment key {key}")
    text = path.read_text() if path.is_file() else ""
    kept: list[str] = []
    written: set[str] = set()
    for line in text.splitlines():
        match = _ENV_KEY.match(line)
        if match is None or match.group(1) not in updates:
            kept.append(line)
            continue
        key = match.group(1)
        if key in written:
            continue
        written.add(key)
        kept.append(f"{key}={updates[key]}")
    for key, value in updates.items():
        if key not in written:
            kept.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(kept) + "\n")


def remove_env_file_keys(path: Path, keys: set[str] | frozenset[str]) -> list[str]:
    """Drop assignment lines for these keys. Returns the key names that were present."""
    text = path.read_text() if path.is_file() else ""
    kept: list[str] = []
    removed: set[str] = set()
    for line in text.splitlines():
        match = _ENV_KEY.match(line)
        if match is not None and match.group(1) in keys:
            removed.add(match.group(1))
            continue
        kept.append(line)
    if removed:
        path.write_text("\n".join(kept) + ("\n" if text.endswith("\n") or kept else ""))
    return sorted(removed)


def read_float(name: str, default: float) -> float:
    raw = _get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number, got {raw!r}") from exc


def read_optional_float(name: str) -> float | None:
    """Blank means unset. A present value must be a number."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number, got {raw!r}") from exc
