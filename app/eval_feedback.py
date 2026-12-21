"""Regression cases taken from a wrong verdict that still has the search query.

The frozen file data/eval-questions.json stays the ruler. These cases are scored
on their own and never written into that file. The page sees counts and scores.
The stored query stays in SQLite.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import policy, schedule_plan, sqlite_store

_LOCK = threading.Lock()
_next = 0.0
_CAP = 200
_TOP_K = 5
_MODE = "hybrid"
_REPORT_KEYS = (
    "ran_at",
    "embed_model",
    "mode",
    "limit",
    "queries",
    "answered",
    "skipped",
    "recall_at_5",
    "top1",
    "misses",
)


def report_path() -> Path:
    from app import eval_recall

    return eval_recall.directory() / "eval-feedback-report.json"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    connection = sqlite_store.connect(str(rt.BACKUP_HISTORY_DB))
    connection.row_factory = sqlite3.Row
    return connection


def _screen(query: str) -> str | None:
    """Keep a query only when the write-path screen stores it unchanged."""
    text = (query or "").strip()
    if not text or len(text) > rt.MAX_QUERY_CHARS:
        return None
    try:
        screened = rt.screen_secret(text, "memory_feedback")
    except Exception:
        rt.logger.exception("eval feedback query screen failed")
        return None
    if screened.action != "store":
        return None
    kept = (screened.text or "").strip()
    return kept or None


def remember(memory_id: str, query: str | None, project: str | None) -> bool:
    """Store one screened pair. A storage error must not fail the feedback."""
    wanted = (memory_id or "").strip()
    kept = _screen(query or "")
    if not wanted or kept is None:
        return False
    digest = policy.text_digest(kept)
    scope = (project or "").strip()
    try:
        with _LOCK:
            connection = _connect()
            try:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO eval_feedback_case (
                        created_at, memory_id, query, project, query_hash
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (_now(), wanted, kept, scope, digest),
                )
                extra = connection.execute(
                    "SELECT COUNT(*) AS n FROM eval_feedback_case"
                ).fetchone()
                overflow = int(extra["n"] if extra is not None else 0) - _CAP
                if overflow > 0:
                    connection.execute(
                        """
                        DELETE FROM eval_feedback_case
                        WHERE id IN (
                            SELECT id FROM eval_feedback_case
                            ORDER BY id ASC
                            LIMIT ?
                        )
                        """,
                        (overflow,),
                    )
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval feedback case was not stored")
        return False
    return True


def count() -> int:
    try:
        with _LOCK:
            connection = _connect()
            try:
                row = connection.execute("SELECT COUNT(*) AS n FROM eval_feedback_case").fetchone()
            finally:
                connection.close()
    except Exception:
        rt.logger.exception("eval feedback count failed")
        return 0
    return int(row["n"] if row is not None else 0)


def _cases() -> list[dict[str, str]]:
    with _LOCK:
        connection = _connect()
        try:
            rows = connection.execute(
                """
                SELECT memory_id, query, project
                FROM eval_feedback_case
                ORDER BY id ASC
                """
            ).fetchall()
        finally:
            connection.close()
    cases: list[dict[str, str]] = []
    for row in rows:
        query = str(row["query"] or "").strip()
        memory_id = str(row["memory_id"] or "").strip()
        if not query or not memory_id:
            continue
        cases.append(
            {
                "memory_id": memory_id,
                "query": query,
                "project": str(row["project"] or "").strip(),
            }
        )
    return cases


def _visible(memory_id: str) -> bool:
    point = rt._load_point(memory_id)
    if point is None:
        return False
    payload = point.payload or {}
    return not rt._skip_for_retrieval(payload, memory_id=memory_id)


def _ids(payload: dict[str, Any]) -> list[str]:
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    return [str(item.get("id")) for item in results if isinstance(item, dict)]


def _search(query: str, project: str | None) -> dict[str, Any]:
    from app.ai_memory_search import memory_search

    try:
        payload = memory_search(query, project=project, limit=_TOP_K, mode=_MODE)
    except Exception as exc:  # noqa: BLE001 - one broken case must not stop the rest
        rt.logger.warning("eval feedback search failed: %s", exc)
        return {"ok": False, "results": []}
    return payload if isinstance(payload, dict) else {"ok": False, "results": []}


def _load_report() -> dict[str, Any] | None:
    try:
        body = json.loads(report_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _write_report(body: dict[str, Any]) -> None:
    path = report_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(body, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def score() -> dict[str, Any] | None:
    """Score stored cases under QUIET_READ. Failure stays off the frozen run."""
    try:
        cases = _cases()
    except Exception:
        rt.logger.exception("eval feedback cases were not read")
        return None
    if not cases:
        return None
    if rt.QDRANT_CLIENT is None:
        rt.logger.warning("eval feedback score skipped: Qdrant is not connected")
        return None

    token = rt.QUIET_READ.set(True)
    hits: list[dict[str, Any]] = []
    skipped = 0
    try:
        for case in cases:
            gold = case["memory_id"]
            if not _visible(gold):
                skipped += 1
                continue
            project = case["project"] or None
            payload = _search(case["query"], project)
            found = _ids(payload)
            hits.append(
                {
                    "id": gold,
                    "ok": payload.get("ok") is True,
                    "rank": found.index(gold) + 1 if gold in found else 0,
                }
            )
    finally:
        rt.QUIET_READ.reset(token)

    answered = [hit for hit in hits if hit["ok"]]
    recall = sum(1 for hit in answered if hit["rank"]) / len(answered) if answered else None
    top1 = sum(1 for hit in answered if hit["rank"] == 1) / len(answered) if answered else None
    summary = {
        "ran_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "embed_model": rt.EMBED_MODEL,
        "mode": _MODE,
        "limit": _TOP_K,
        "queries": len(cases),
        "answered": len(answered),
        "skipped": skipped,
        "recall_at_5": None if recall is None else round(recall, 4),
        "top1": None if top1 is None else round(top1, 4),
        "misses": len(answered) - sum(1 for hit in answered if hit["rank"]),
        "results": hits,
    }
    try:
        _write_report(summary)
    except Exception:
        rt.logger.exception("eval feedback report was not written")
        return None
    return {key: summary[key] for key in _REPORT_KEYS}


def maybe_due() -> None:
    """Run one regression pass after the configured interval. The first tick arms."""
    global _next
    now = time.monotonic()
    wait = schedule_plan.wait_seconds("eval_feedback", rt.EVAL_FEEDBACK_INTERVAL)
    if _next <= 0:
        _next = now + wait
        return
    sooner = now + wait
    if sooner < _next:
        _next = sooner
    if now < _next:
        return
    _next = now + wait
    from app import scheduler

    try:
        scheduler.invoke("eval_feedback", manual=False)
    except Exception:
        rt.logger.exception("eval feedback pass failed")


def snapshot() -> dict[str, Any]:
    """Page view. Query text stays in SQLite."""
    body = _load_report()
    report = None
    if body is not None:
        picked = {key: body[key] for key in _REPORT_KEYS if key in body}
        report = picked or None
    return {"count": count(), "report": report}
