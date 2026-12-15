"""Write local markdown drafts for stable workflows. Nothing is published."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import policy

_CONFIRMED = re.compile(r"(?m)^confirmed:\s*true\s*$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def directory() -> Path:
    raw = os.getenv("AI_MEMORY_SKILL_DRAFT_DIR", "").strip()
    if raw:
        return Path(raw)
    return rt.ROOT / "data" / "skill-drafts"


def _filename(memory_id: str) -> str:
    if _SAFE_ID.fullmatch(memory_id):
        return f"{memory_id}.md"
    digest = policy.project_user_id(memory_id).removeprefix("project:")
    return f"{digest}.md"


def _confirmed(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    return _CONFIRMED.search(text) is not None


def memory_skill_drafts() -> dict[str, Any]:
    """Write unconfirmed drafts for stable workflows. Confirmed files stay put.

    The response lists source ids only. Draft text stays in the local directory
    and is not stored again with memory_add.
    """
    started = time.perf_counter()
    try:
        minimum = policy.skill_draft_minimum(os.getenv("AI_MEMORY_SKILL_DRAFT_MIN"))
        folder = directory()
        written: list[str] = []
        if rt.QDRANT_CLIENT is not None:
            folder.mkdir(parents=True, exist_ok=True)
            for point in rt._scroll_collection():
                payload = dict(point.payload or {})
                if not policy.is_skill_draft_candidate(payload, minimum):
                    continue
                memory_id = str(point.id or "")
                text = rt._payload_text(payload).strip()
                if not memory_id or not text or policy.contains_secret(text):
                    continue
                path = folder / _filename(memory_id)
                if _confirmed(path):
                    continue
                body = f"confirmed: false\nsource_id: {memory_id}\n\n{text}\n"
                path.write_text(body, encoding="utf-8")
                os.chmod(path, 0o600)
                written.append(memory_id)
        return rt._finish(
            {"ok": True, "count": len(written), "ids": written},
            started,
            "memory_skill_drafts",
        )
    except Exception:
        return rt._internal_error(started, "memory_skill_drafts")
