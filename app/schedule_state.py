"""Last-run records for the periodic jobs the schedules page renders.

Every background clock writes one row when it finishes a pass, whether or not it
found work: an empty pass is information too ("补 0 条" is how you learn the
queue is clean). The table keeps the newest few rows per job so the page can show
"最近三次" without reading logs.

Writes are best effort. A failing record must never break the job it describes;
0.5 s busy timeout keeps a reader from blocking a loop.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import audit_log, sqlite_store

RETENTION = 5

# key, label, page group. Order is the order the page shows.
JOBS: tuple[tuple[str, str, str], ...] = (
    ("backfill", "补蒸馏", "维护"),
    ("evolve", "自动复查", "维护"),
    ("cold", "冷存储", "维护"),
    ("purge", "自动清理", "维护"),
    ("workflow_review", "工作流复查清理", "维护"),
    ("tally", "库盘点", "维护"),
    ("health_report", "记忆巡检", "维护"),
    ("health_check", "服务健康检查", "维护"),
    ("review", "审核归档", "审核"),
    ("triage", "自动分类", "审核"),
    ("dedupe_scan", "存量近重", "审核"),
    ("dedupe_review", "近重 AI 预审", "审核"),
    ("summary", "日终总结", "生成"),
    ("backup", "每日备份", "备份"),
    ("eval_recall", "召回测评", "测评"),
    ("eval_feedback", "负反馈回归", "测评"),
)

_JOB_KEYS = frozenset(key for key, _label, _group in JOBS)


def record(
    job: str,
    text: str,
    *,
    ok: bool = True,
    stats: Mapping[str, Any] | None = None,
    at: datetime | None = None,
    path: Path | None = None,
) -> None:
    """Append one finished pass. Unknown jobs and database errors are ignored."""
    if job not in _JOB_KEYS:
        return
    moment = at if at is not None else datetime.now(UTC)
    stamp = audit_log.stamp(moment)
    body = json.dumps(stats or {}, ensure_ascii=False, sort_keys=True)
    from app import ai_memory_runtime as rt

    target = path or rt.BACKUP_HISTORY_DB
    try:
        connection = sqlite_store.connect(str(target))
    except Exception:
        return
    try:
        with connection:
            connection.execute(
                "INSERT INTO schedule_run (job, at, ok, text, stats) VALUES (?, ?, ?, ?, ?)",
                (job, stamp, 1 if ok else 0, str(text)[:200], body),
            )
            connection.execute(
                """
                DELETE FROM schedule_run
                WHERE job = ? AND id NOT IN (
                    SELECT id FROM schedule_run WHERE job = ? ORDER BY id DESC LIMIT ?
                )
                """,
                (job, job, RETENTION),
            )
    except sqlite3.Error:
        return
    finally:
        connection.close()


def _rows(connection: sqlite3.Connection, job: str, limit: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT at, ok, text, stats FROM schedule_run WHERE job = ? ORDER BY id DESC LIMIT ?",
        (job, limit),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            stats = json.loads(row["stats"] or "{}")
        except json.JSONDecodeError:
            stats = {}
        result.append(
            {
                "at": row["at"],
                "ok": bool(row["ok"]),
                "text": row["text"],
                "stats": stats,
            }
        )
    return result


def snapshot(limit: int = RETENTION, path: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Newest first, per job. Missing database means everything is empty."""
    from app import ai_memory_runtime as rt

    target = path or rt.BACKUP_HISTORY_DB
    empty = {key: [] for key in _JOB_KEYS}
    try:
        connection = audit_log.connect(target)
    except Exception:
        return empty
    try:
        return {key: _rows(connection, key, limit) for key in _JOB_KEYS}
    except sqlite3.Error:
        return empty
    finally:
        connection.close()


def _legacy_triage() -> dict[str, Any] | None:
    """The triage pass wrote its own state file before this table existed."""
    from app import ai_memory_runtime as rt

    try:
        body = json.loads(
            (rt.BACKUP_HISTORY_DB.parent / "triage-state.json").read_text(encoding="utf-8")
        )
    except Exception:
        return None
    day = str(body.get("last_run") or "")
    if not day:
        return None
    # A date-only stamp is the old once-a-day pass, which ran at 04:30 local.
    at = day if "T" in day else f"{day}T04:30:00"
    counts = body.get("counts") or {}
    pending = body.get("pending")
    return {
        "at": at,
        "ok": True,
        "text": f"{pending or 0} 待审 · 处置 0",
        "stats": {"pending": pending, "counts": counts, "applied": body.get("applied") or {}},
    }


def _legacy_backup() -> dict[str, Any] | None:
    from app import ai_memory_runtime as rt

    try:
        body = json.loads(rt.BACKUP_STATE.read_text(encoding="utf-8"))
    except Exception:
        return None
    stamp = str(body.get("last_ok") or "")
    if not stamp:
        return None
    return {"at": stamp, "ok": True, "text": "成功", "stats": {"name": body.get("name")}}


def latest(history: Mapping[str, list[dict[str, Any]]], job: str) -> dict[str, Any] | None:
    """Newest run for one job, falling back to the older state files.

    Only triage and backup had a record before `schedule_run` existed; their
    last pass is still worth showing on the first page load after the upgrade.
    """
    rows = history.get(job) or []
    if rows:
        return rows[0]
    if job == "triage":
        return _legacy_triage()
    if job == "backup":
        return _legacy_backup()
    return None
