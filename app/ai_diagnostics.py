"""Shared helpers for the advisory AI diagnostics.

Answer-level eval, gap clustering, and conflict review all write one archive
file plus a `latest.json` under `data/`. Nothing here touches a memory. A model
answer is treated as data: the prompt says to ignore instructions inside it, and
an unparseable answer falls back to a null object instead of raising.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import report_archive

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_WRITE_LOCK = threading.Lock()
# These diagnostics run about once a day; ~100 days of history per rolling file.
_ARCHIVE_MAX_AGE_DAYS = 100.0


def directory(name: str) -> Path:
    """One directory per diagnostic, below the project's data directory."""
    return rt.ROOT / "data" / name


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write_report(name: str, body: dict[str, Any], *, prefix: str) -> Path | None:
    """Append to the rolling archive and replace `latest.json`. Errors stay local."""
    root = directory(name)
    try:
        with _WRITE_LOCK:
            root.mkdir(parents=True, exist_ok=True)
            report_archive.append(root, prefix, body, max_age_days=_ARCHIVE_MAX_AGE_DAYS)
            payload = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
            latest = root / "latest.json"
            temporary = latest.with_suffix(".json.tmp")
            temporary.write_text(payload, encoding="utf-8")
            temporary.replace(latest)
    except OSError:
        rt.logger.warning("%s report write failed", name, exc_info=True)
        return None
    return root / "latest.json"


def read_latest(name: str) -> dict[str, Any]:
    try:
        body = json.loads((directory(name) / "latest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def parse_object(raw: Any) -> dict[str, Any] | None:
    """Pull one JSON object out of a model answer, tolerating fences and prose."""
    if not isinstance(raw, str):
        return None
    text = _FENCE_RE.sub("", raw.strip())
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        body = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def chat(llm: Any, system: str, prompt: str, *, task: str = "diagnostic") -> str:
    from app import llm_observe

    return llm_observe.invoke(
        llm,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        task=task,
    )


def clean_text(value: Any, cap: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:cap]


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
