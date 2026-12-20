"""Read-only view over the local ONNX evaluation archives.

`scripts/eval-rerank.py` and `scripts/eval-injection.py` write JSON reports
under `data/rerank/` and `data/injection/`. This module only reads them for
the diagnostics page; it never runs an evaluation or changes a model setting.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt

_KINDS = {
    "rerank": {"directory": "rerank", "prefix": "rerank-"},
    "injection": {"directory": "injection", "prefix": "eval-"},
}
_HISTORY_LIMIT = 50


def directory(kind: str) -> Path:
    return rt.ROOT / "data" / _KINDS[kind]["directory"]


def _read(path: Path) -> dict[str, Any] | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _brief(file_name: str, body: dict[str, Any]) -> dict[str, Any]:
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    summary = body.get("summary") if isinstance(body.get("summary"), dict) else {}
    return {"file": file_name, "meta": meta, "summary": summary}


def _history(kind: str) -> list[dict[str, Any]]:
    folder = directory(kind)
    prefix = _KINDS[kind]["prefix"]
    try:
        files = sorted(
            (
                path
                for path in folder.glob(f"{prefix}*.json")
                if path.is_file() and path.name != "latest.json"
            ),
            key=lambda path: path.name,
            reverse=True,
        )
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for path in files[:_HISTORY_LIMIT]:
        body = _read(path)
        if body is not None:
            rows.append(_brief(path.name, body))
    return rows


def _status(kind: str) -> dict[str, Any]:
    if kind == "rerank":
        from app import local_rerank

        return local_rerank.status()
    from app import injection_guard

    return injection_guard.status()


def snapshot(kind: str) -> dict[str, Any]:
    if kind not in _KINDS:
        return {"ok": False, "error": "kind must be rerank or injection"}
    folder = directory(kind)
    latest = _read(folder / "latest.json")
    history = _history(kind)
    return {
        "ok": True,
        "kind": kind,
        "status": _status(kind),
        "directory": str(folder),
        "has_report": latest is not None,
        "latest": latest or {},
        "history": history,
    }