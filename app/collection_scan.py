"""Budgeted Qdrant scrolls shared by the maintenance jobs and the library tally.

Page size, pages per pass, and the gap between slices are runtime switches.
A named cursor remembers where the next slice starts. Opening a dashboard
page reads the last finished tally instead of scrolling the collection.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import graphiti_memory, policy

Handle = Callable[[Any], str]


@dataclass(frozen=True)
class Page:
    points: list[Any]
    following: Any
    failed: bool


@dataclass(frozen=True)
class Budget:
    """Points from up to `SCAN_PAGES` pages. `wrapped` means the cursor finished."""

    points: list[Any]
    wrapped: bool
    failed: bool
    pages: int


@dataclass(frozen=True)
class Pass:
    taken: int
    wrapped: bool
    failed: bool
    pages: int


@dataclass
class _Tally:
    never: int = 0
    expired: int = 0
    conflicts: int = 0
    reasons: dict[str, int] = field(default_factory=dict)
    live: set[str] = field(default_factory=set)
    useful: int = 0
    wrong: int = 0
    scopes: dict[str, list[int]] = field(default_factory=dict)
    workflows: list[dict[str, Any]] = field(default_factory=list)
    projects: Counter[str] = field(default_factory=Counter)


_partial: _Tally | None = None
_published: dict[str, Any] | None = None


def reset() -> None:
    """Drop cursors and the tally. The world fixture calls this between tests."""
    global _partial, _published
    rt._SCAN_CURSORS.clear()
    _partial = None
    _published = None


def published() -> dict[str, Any] | None:
    """Last complete tally, or None before the first walk finishes."""
    return _published


def pull(offset: Any, *, scroll_filter: Any = None) -> Page:
    """One page of `SCAN_PAGE` points. A failed read leaves the cursor alone."""
    client = rt.QDRANT_CLIENT
    if client is None:
        return Page([], None, False)
    try:
        points, following = client.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=scroll_filter,
            limit=max(1, int(rt.SCAN_PAGE)),
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        rt.logger.debug("collection scan failed", exc_info=True)
        return Page([], offset, True)
    return Page(list(points or []), following, False)


def read_budget(name: str, *, scroll_filter: Any = None) -> Budget:
    """Read and advance. The cursor stays put when a page fails."""
    collected: list[Any] = []
    pages = 0
    limit = max(1, int(rt.SCAN_PAGES))
    while pages < limit:
        start = rt._SCAN_CURSORS.get(name)
        page = pull(start, scroll_filter=scroll_filter)
        if page.failed:
            return Budget(collected, False, True, pages)
        pages += 1
        collected.extend(page.points)
        if not page.points or page.following is None:
            rt._SCAN_CURSORS.pop(name, None)
            return Budget(collected, True, False, pages)
        rt._SCAN_CURSORS[name] = page.following
    return Budget(collected, False, False, pages)


def budgeted_pass(
    name: str,
    *,
    scroll_filter: Any,
    handle: Handle,
    limit: int,
) -> Pass:
    """Call `handle` until `limit` takes or the page budget runs out.

    `handle` returns ``take`` or ``skip``. Filling the take limit in the middle
    of a page keeps the cursor on that page, so the rest is not skipped.
    """
    if limit <= 0:
        return Pass(0, True, False, 0)
    taken = 0
    pages = 0
    page_limit = max(1, int(rt.SCAN_PAGES))
    while taken < limit and pages < page_limit:
        start = rt._SCAN_CURSORS.get(name)
        page = pull(start, scroll_filter=scroll_filter)
        if page.failed:
            return Pass(taken, False, True, pages)
        pages += 1
        if not page.points:
            rt._SCAN_CURSORS.pop(name, None)
            return Pass(taken, True, False, pages)
        finished = True
        for point in page.points:
            if taken >= limit:
                finished = False
                break
            if handle(point) == "take":
                taken += 1
        if not finished:
            if start is None:
                rt._SCAN_CURSORS.pop(name, None)
            else:
                rt._SCAN_CURSORS[name] = start
            return Pass(taken, False, False, pages)
        if page.following is None:
            rt._SCAN_CURSORS.pop(name, None)
            return Pass(taken, True, False, pages)
        rt._SCAN_CURSORS[name] = page.following
    return Pass(taken, False, False, pages)


def _count(value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _reason(payload: dict[str, Any]) -> str:
    raw = payload.get("staging_reason")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()[:64]
    return "confidence"


def _fold_point(acc: _Tally, point: Any) -> None:
    point_id = str(point.id or "")
    if point_id:
        acc.live.add(point_id)
    payload = dict(point.payload or {})
    accessed = payload.get("last_accessed_at")
    if accessed is None or accessed == "":
        acc.never += 1
    if policy.is_staged(payload) and not policy.is_cold(payload):
        reason = _reason(payload)
        acc.reasons[reason] = acc.reasons.get(reason, 0) + 1
    if policy.is_expired(payload):
        acc.expired += 1
    review = payload.get("workflow_review")
    if policy.is_superseded(payload) or (isinstance(review, str) and bool(review.strip())):
        acc.conflicts += 1
    useful = _count(payload.get("cite_count"))
    wrong = _count(payload.get("reject_count"))
    if useful or wrong:
        acc.useful += useful
        acc.wrong += wrong
        scope = str(payload.get("user_id") or "").strip() or "global"
        bucket = acc.scopes.get(scope)
        if bucket is None:
            bucket = [0, 0, 0]
            acc.scopes[scope] = bucket
        bucket[0] += useful
        bucket[1] += wrong
        bucket[2] += 1
    if policy.is_workflow(payload) and not policy.is_hidden(payload):
        mark = payload.get("workflow_review")
        if mark not in {"recheck", "promote_pending"}:
            mark = None
        acc.workflows.append(
            {
                "id": point_id,
                "scope": str(payload.get("user_id") or "").strip() or "global",
                "used_count": _count(payload.get("used_count")),
                "success_count": _count(payload.get("success_count")),
                "fail_count": _count(payload.get("fail_count")),
                "workflow_review": mark,
            }
        )
    project = payload.get("project")
    if isinstance(project, str) and project.strip():
        acc.projects[project.strip()] += 1


def _view(acc: _Tally, *, at: str) -> dict[str, Any]:
    if graphiti_memory.enabled():
        missing = {name for name in graphiti_memory.episode_names() if name not in acc.live}
        orphans: dict[str, Any] = {"enabled": True, "count": len(missing)}
    else:
        orphans = {"enabled": False}
    health = {
        "ok": True,
        "never_accessed": acc.never,
        "staging": {"total": sum(acc.reasons.values()), "by_reason": dict(acc.reasons)},
        "expired": acc.expired,
        "orphans": orphans,
        "conflicts": acc.conflicts,
        "as_of": at,
    }
    rows = [
        {"scope": scope, "useful": useful, "wrong": wrong, "memories": memories}
        for scope, (useful, wrong, memories) in acc.scopes.items()
    ]
    rows.sort(key=lambda row: (-row["wrong"], -row["useful"], row["scope"]))
    feedback = {
        "ok": True,
        "useful": acc.useful,
        "wrong": acc.wrong,
        "scopes": rows,
        "as_of": at,
    }
    workflows = sorted(
        acc.workflows,
        key=lambda row: (-row["fail_count"], -row["used_count"], row["id"]),
    )
    projects = [
        {"project": name, "count": count}
        for name, count in sorted(acc.projects.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {
        "at": at,
        "health": health,
        "feedback": feedback,
        "workflows": {"ok": True, "workflows": workflows, "as_of": at},
        "projects": {"ok": True, "projects": projects, "as_of": at},
    }


def tally_slice() -> tuple[bool, bool, int]:
    """Fold one budget into the open tally. Returns finished, failed, pages."""
    global _partial, _published
    if _partial is None:
        _partial = _Tally()
    chunk = read_budget("tally")
    for point in chunk.points:
        _fold_point(_partial, point)
    if chunk.failed:
        return False, True, chunk.pages
    if not chunk.wrapped:
        return False, False, chunk.pages
    _published = _view(_partial, at=datetime.now(UTC).isoformat(timespec="seconds"))
    _partial = None
    return True, False, chunk.pages
