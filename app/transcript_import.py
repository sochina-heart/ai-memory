"""Import Claude Code and Codex transcripts through memory_absorb.

The raw dialogue is not stored. Each file is rendered to `role: text`, then
memory_absorb extracts kind=fact rows. Those writes use provenance_writer
`import`, which is low-trust for that call, so the facts stay in staging.

dry_run still asks the model, counts the facts that would be stored, and does
not call memory_add. One bad file is skipped. The batch does not stop.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import import_support, policy  # noqa: F401 - policy kept for import callers/tests

logger = logging.getLogger("ai-memory-mcp")

IMPORT_SOURCE = "import:transcript"
# Same floor as memory_absorb. Shorter text is not sent.
MIN_TRANSCRIPT_CHARS = import_support.MIN_CHARS
# Tail window, matching the hook reader. memory_absorb then keeps the last
# ABSORB_MAX_TRANSCRIPT characters of whatever this returns.
IMPORT_READ_BYTES = 512 * 1024
IMPORT_MAX_FILES = 100
_SUFFIXES = frozenset({".jsonl", ".json", ".txt"})
_SKIP_TYPES = frozenset(
    {
        "tool_use",
        "tool_result",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "local_shell_call",
        "web_search_call",
        "reasoning",
        "redacted_thinking",
        "thinking",
        "system",
        "meta",
        "summary",
        "progress",
        "attachment",
        "image",
        "input_image",
        "session_meta",
        "turn_context",
        "token_count",
        "agent_reasoning",
        "task_started",
        "task_complete",
        "file-history-snapshot",
    }
)
_SPEECH = frozenset({"user", "assistant"})
_CODEX_SPEECH = {
    "user_message": "user",
    "agent_message": "assistant",
    "assistant_message": "assistant",
}
ALLOWED_ROOTS_ENV = "AI_MEMORY_TRANSCRIPT_ROOTS"


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def allowed_roots() -> list[Path]:
    """Directories memory_import_transcripts may read from.

    AI_MEMORY_TRANSCRIPT_ROOTS is a platform-path-separated list; unset means
    the current user's home directory.
    """
    raw = os.environ.get(ALLOWED_ROOTS_ENV, "").strip()
    parts = [part.strip() for part in raw.split(os.pathsep) if part.strip()]
    if not parts:
        parts = [str(Path.home())]
    roots: list[Path] = []
    for part in parts:
        try:
            roots.append(Path(part).expanduser().resolve(strict=False))
        except (OSError, RuntimeError):
            continue
    return roots


def render_record(record: dict[str, Any]) -> str | None:
    """One Claude or Codex JSON record, or None when it is not dialogue."""
    kind = str(record.get("type") or "").strip().lower()
    if kind in _SKIP_TYPES:
        return None
    if kind == "event_msg":
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        role = _CODEX_SPEECH.get(str(payload.get("type") or "").strip().lower())
        if role is None:
            return None
        return _speech(role, payload.get("message"))
    if kind == "response_item":
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return None
        if str(payload.get("type") or "").strip().lower() != "message":
            return None
        return _speech(str(payload.get("role") or ""), payload.get("content"))
    message = record.get("message")
    if isinstance(message, dict):
        role = str(message.get("role") or kind).strip().lower()
        return _speech(role, message.get("content"))
    role = str(record.get("role") or "").strip().lower()
    if role in _SPEECH:
        return _speech(role, record.get("content", record.get("text")))
    return None


def render_transcript(blob: str) -> str:
    """Turn a JSONL file, a JSON array, or plain lines into absorb text."""
    text = blob.lstrip("\ufeff")
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return render_record(data) or ""
        if isinstance(data, list):
            lines: list[str] = []
            for item in data:
                if not isinstance(item, dict):
                    continue
                spoken = render_record(item)
                if spoken:
                    lines.append(spoken)
            return "\n".join(lines)
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line[0] in "{[":
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                spoken = render_record(record)
                if spoken:
                    lines.append(spoken)
            continue
        lines.append(line)
    return "\n".join(lines)


def read_transcript_tail(path: Path, limit: int = IMPORT_READ_BYTES) -> str:
    """Read at most `limit` bytes from the end. A partial first line is dropped."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > limit:
            handle.seek(size - limit)
            handle.readline()
        return handle.read().decode("utf-8", "replace")


def list_transcript_files(
    root: Path, *, max_files: int = IMPORT_MAX_FILES
) -> tuple[list[Path], bool]:
    """Files with a transcript suffix, in walk order. The bool is the cap."""
    base = root.resolve()
    if root.is_file():
        if root.suffix.lower() in _SUFFIXES:
            return [root], False
        return [], False
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if not path.is_file() or path.suffix.lower() not in _SUFFIXES:
                continue
            try:
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if not _within(resolved, base):
                continue
            if len(found) >= max_files:
                return found, True
            found.append(path)
    return found, False


def memory_import_transcripts(
    path: str,
    project: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import a transcript file or a directory of them.

    path: a Claude Code or Codex `.jsonl` (also `.json` / `.txt`) on this
    machine, or a directory of those files. It must stay inside
    AI_MEMORY_TRANSCRIPT_ROOTS (defaults to the user's home directory).
    The raw dialogue is not stored.
    project: same syntax as memory_add. Omit it for the global scope.
    dry_run: ask memory_absorb for the facts it would write and return that
    count. memory_add is not called.

    Each file is truncated by memory_absorb to its existing character cap.
    A file that cannot be read, is shorter than 120 characters, or whose
    absorb call fails is counted in `skipped` and the rest of the batch runs.
    At most IMPORT_MAX_FILES files are read; `truncated` is true when more
    remain. Do not point this at a real transcript directory on the service
    that will record the retrieval baseline.
    """
    started = time.perf_counter()
    preview_run = bool(dry_run)
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": preview_run,
        "files": 0,
        "imported": 0,
        "facts": 0,
        "skipped": 0,
        "ids": [],
        "truncated": False,
        "count": 0,
    }
    raw = (path or "").strip()
    if not raw or "\x00" in raw:
        result.update(ok=False, error="transcript path is empty")
        return rt._finish(result, started, "memory_import_transcripts")
    try:
        root = Path(raw).expanduser().resolve(strict=False)
    except OSError:
        result.update(ok=False, error="transcript path could not be read")
        return rt._finish(result, started, "memory_import_transcripts")
    if not any(_within(root, allowed) for allowed in allowed_roots()):
        result.update(ok=False, error="transcript path is outside allowed roots")
        return rt._finish(result, started, "memory_import_transcripts")
    if not root.exists():
        result.update(ok=False, error="transcript path was not found")
        return rt._finish(result, started, "memory_import_transcripts")
    _user, _project, _scope, _ref, scope_error = rt._write_scope(project)
    if scope_error:
        result.update(ok=False, error=scope_error)
        return rt._finish(result, started, "memory_import_transcripts")
    try:
        files, truncated = list_transcript_files(root)
    except OSError:
        logger.warning("transcript import could not list %s", root.name)
        result.update(ok=False, error="transcript path could not be read")
        return rt._finish(result, started, "memory_import_transcripts")
    result["truncated"] = truncated

    for file_path in files:
        result["files"] += 1
        try:
            rendered = render_transcript(read_transcript_tail(file_path)).strip()
        except OSError:
            logger.warning("transcript import skipped reason=unreadable file=%s", file_path.name)
            result["skipped"] += 1
            continue
        if len(rendered) < MIN_TRANSCRIPT_CHARS:
            result["skipped"] += 1
            continue
        try:
            outcome = import_support.absorb_import(
                rendered,
                project=project,
                source=IMPORT_SOURCE,
                dry_run=preview_run,
            )
        except Exception:
            logger.exception(
                "transcript import skipped reason=absorb_failed file=%s",
                file_path.name,
            )
            result["skipped"] += 1
            continue
        if not isinstance(outcome, dict) or not outcome.get("ok", True):
            logger.warning("transcript import skipped reason=absorb_failed file=%s", file_path.name)
            result["skipped"] += 1
            continue
        result["imported"] += 1
        result["facts"] += import_support.fact_count(outcome, dry_run=preview_run)
        if preview_run:
            continue
        for memory_id in outcome.get("ids") or []:
            if isinstance(memory_id, str) and memory_id:
                result["ids"].append(memory_id)
    result["count"] = result["facts"]
    return rt._finish(result, started, "memory_import_transcripts")


def _speech(role: str, value: object) -> str | None:
    parts: list[str] = []
    if isinstance(value, str):
        if value.strip():
            parts.append(value.strip())
    elif isinstance(value, list):
        parts.extend(_blocks_text(value))
    elif isinstance(value, dict):
        nested = value.get("content")
        if isinstance(nested, list):
            parts.extend(_blocks_text(nested))
        elif isinstance(nested, str) and nested.strip():
            parts.append(nested.strip())
        text = value.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    body = " ".join(parts).strip()
    if not body:
        return None
    name = role.strip().lower()
    if name not in _SPEECH:
        return None
    return f"{name}: {body}"


def _blocks_text(blocks: list[Any]) -> list[str]:
    found: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            if block.strip():
                found.append(block.strip())
            continue
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type") or "").strip().lower()
        if kind in _SKIP_TYPES:
            continue
        text = block.get("text")
        if not isinstance(text, str) or not text.strip():
            content = block.get("content")
            text = content if isinstance(content, str) else ""
        if text.strip():
            found.append(text.strip())
    return found
