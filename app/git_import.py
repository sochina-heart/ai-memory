"""Import git commit messages and diff summaries through memory_absorb.

The client hands over JSON with one or more commits; the service never clones or
reads a repository itself. Each commit is rendered to plain text and passed to
`memory_absorb` with `provenance_writer=import`, so extracted decision rows stay
staged and enter the review queue. Off by default (`AI_MEMORY_GIT_IMPORT`).
`dry_run` still asks the model and counts the facts it would store, but writes
nothing. One bad commit is skipped; the batch does not stop.
"""

from __future__ import annotations

import json
import time
from typing import Any

from app import ai_memory_runtime as rt
from app import import_support

IMPORT_SOURCE = "import:git"
MAX_COMMITS = 50
MAX_DIFF_CHARS = 4000
MAX_MESSAGE_CHARS = 2000


def _parse_commits(raw: str) -> tuple[list[dict[str, Any]], str]:
    text = (raw or "").strip()
    if not text:
        return [], "commits is empty"
    try:
        body = json.loads(text)
    except ValueError:
        return [], "commits must be valid JSON"
    if isinstance(body, dict):
        items = [body]
    elif isinstance(body, list):
        items = body
    else:
        return [], "commits must be a JSON array or object"
    commits = [item for item in items if isinstance(item, dict)]
    if not commits:
        return [], "commits has no objects"
    return commits, ""


def render_commit(commit: dict[str, Any]) -> str:
    """Render one commit dict into absorb text. Empty when it has no message."""
    message = str(commit.get("message") or "").strip()
    if not message:
        return ""
    diff = commit.get("diff")
    if diff is None:
        diff = commit.get("diff_summary")
    if not isinstance(diff, str):
        diff = str(diff or "")
    diff = diff.strip()
    sha = str(commit.get("sha") or commit.get("id") or "").strip()[:64]
    parts: list[str] = []
    if sha:
        parts.append(f"commit: {sha}")
    if diff:
        parts.append("diff summary:\n" + diff[:MAX_DIFF_CHARS])
    parts.append("commit message:\n" + message[:MAX_MESSAGE_CHARS])
    return "\n\n".join(parts)


def memory_import_git(
    commits: str,
    project: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Extract decision-like memory candidates from commit messages and diffs.

    commits: JSON string of an object or array of objects, each with `message`
    (required) and optional `diff` / `diff_summary`, `sha`. The service does
    not fetch a repository; the client supplies the text. Extracted facts use
    `provenance_writer=import` so they stay staged and go through the review
    queue; answers still go through memory_add. project has the same syntax as
    memory_add. dry_run asks for the facts it would write and only returns a
    count without writing anything. Off unless AI_MEMORY_GIT_IMPORT is enabled.
    """
    started = time.perf_counter()
    preview_run = bool(dry_run)
    result: dict[str, Any] = {
        "ok": True,
        "dry_run": preview_run,
        "commits": 0,
        "imported": 0,
        "facts": 0,
        "queued": 0,
        "skipped": 0,
        "ids": [],
        "truncated": False,
        "count": 0,
    }
    if not bool(getattr(rt, "GIT_IMPORT", False)):
        result.update(ok=False, error="git import is disabled")
        return rt._finish(result, started, "memory_import_git")
    items, parse_error = _parse_commits(commits)
    if parse_error:
        result.update(ok=False, error=parse_error)
        return rt._finish(result, started, "memory_import_git")
    _user, _project, _scope, _ref, scope_error = rt._write_scope(project)
    if scope_error:
        result.update(ok=False, error=scope_error)
        return rt._finish(result, started, "memory_import_git")
    if len(items) > MAX_COMMITS:
        result["truncated"] = True
        items = items[:MAX_COMMITS]
    for index, item in enumerate(items):
        result["commits"] += 1
        rendered = render_commit(item).strip()
        if len(rendered) < import_support.MIN_CHARS:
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
            rt.logger.exception("git import skipped reason=absorb_failed commit=%s", index)
            result["skipped"] += 1
            continue
        if not isinstance(outcome, dict) or not outcome.get("ok", True):
            rt.logger.warning("git import skipped reason=absorb_failed commit=%s", index)
            result["skipped"] += 1
            continue
        result["imported"] += 1
        result["facts"] += import_support.fact_count(outcome, dry_run=preview_run)
        if not preview_run and outcome.get("queued"):
            result["queued"] += 1
        if preview_run:
            continue
        for memory_id in outcome.get("ids") or []:
            if isinstance(memory_id, str) and memory_id:
                result["ids"].append(memory_id)
    result["count"] = result["facts"]
    return rt._finish(result, started, "memory_import_git")
