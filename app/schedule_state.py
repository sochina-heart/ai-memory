"""Run records for the periodic jobs the schedules page renders.

Every background clock writes one JSON file when it finishes a pass, whether or
not it found work: an empty pass is information too ("补 0 条" is how you learn
the queue is clean). Files live at data/<job>/<id>.json with an auto-increment
id, so the page can show history without a second copy in SQLite.

Writes are best effort. A failing record must never break the job it describes.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import audit_log

RETENTION = 5
# 每个任务的执行日志另存 data/<job>/<id>.json，编号自增；只留最新的这些份。
LOG_RETENTION = 2000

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
    ("tag_suggest", "标签与类别建议", "审核"),
    ("entity_align", "实体对齐建议", "审核"),
    ("pii_suggest", "隐私建议", "审核"),
    ("fact_audit", "事实一致性校验", "审核"),
    ("cross_scope", "跨项目迁移建议", "审核"),
    ("summary", "日终总结", "生成"),
    ("backup", "每日备份", "备份"),
    ("eval_recall", "召回测评", "测评"),
    ("eval_feedback", "负反馈回归", "测评"),
    ("eval_answer", "答案级评测", "测评"),
    ("rewrite_eval", "查询改写评测", "测评"),
    ("injection_eval", "注入评测", "测评"),
    ("gap_cluster", "检索缺口聚类", "测评"),
    ("tuning_suggest", "检索参数调优", "测评"),
    ("gap_questions", "缺口主动提问", "测评"),
    ("conflict_review", "冲突与失效建议", "审核"),
    ("ai_decision", "AI 决策汇总", "审核"),
    ("skill_draft", "技能草稿", "审核"),
)

_JOB_KEYS = frozenset(key for key, _label, _group in JOBS)
_JOB_LABELS = {key: label for key, label, _group in JOBS}


def _log_directory(job: str, path: Path | None = None) -> Path:
    """日志目录跟着运行记录库走：正式环境就是 data/<job>/。"""
    from app import ai_memory_runtime as rt

    target = path or rt.BACKUP_HISTORY_DB
    return target.parent / job


def _log_ids(directory: Path) -> list[int]:
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    ids: list[int] = []
    for name in names:
        stem, dot, suffix = name.partition(".")
        if dot and suffix == "json" and stem.isdigit():
            ids.append(int(stem))
    return sorted(ids)


def _stored_path(path: Path) -> str:
    from app import ai_memory_runtime as rt

    resolved = path.resolve()
    try:
        return str(resolved.relative_to(rt.ROOT))
    except ValueError:
        return str(resolved)


def _trim_logs(directory: Path, newest: int) -> None:
    if newest <= LOG_RETENTION:
        return
    cutoff = newest - LOG_RETENTION
    for log_id in _log_ids(directory):
        if log_id > cutoff:
            break
        try:
            (directory / f"{log_id}.json").unlink()
        except OSError:
            pass


def _write_log(
    job: str,
    text: str,
    *,
    ok: bool,
    stats: Mapping[str, Any] | None,
    moment: datetime,
    path: Path | None,
) -> None:
    """Write one JSON file per pass. A failing log must never break the job."""
    directory = _log_directory(job, path)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    # O_EXCL 让并发写各自拿到不同的编号，不需要额外的锁文件。
    for _attempt in range(8):
        ids = _log_ids(directory)
        next_id = ids[-1] + 1 if ids else 1
        target = directory / f"{next_id}.json"
        try:
            handle = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        except OSError:
            return
        body = {
            "id": next_id,
            "job": job,
            "label": _JOB_LABELS.get(job, job),
            "at": audit_log.stamp(moment),
            "ok": bool(ok),
            "text": str(text)[:200],
            "stats": dict(stats or {}),
        }
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(body, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.write("\n")
        except (OSError, TypeError, ValueError):
            try:
                target.unlink()
            except OSError:
                pass
            return
        _trim_logs(directory, next_id)
        return


def _read_log(path: Path) -> dict[str, Any] | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def record(
    job: str,
    text: str,
    *,
    ok: bool = True,
    stats: Mapping[str, Any] | None = None,
    at: datetime | None = None,
    path: Path | None = None,
) -> None:
    """Append one finished pass to data/<job>/<id>.json. Unknown jobs are ignored."""
    if job not in _JOB_KEYS:
        return
    moment = at if at is not None else datetime.now(UTC)
    _write_log(job, text, ok=ok, stats=stats, moment=moment, path=path)


def snapshot(limit: int = RETENTION, path: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Newest first, per job, straight from the JSON files."""
    return {key: logs(key, limit=limit, path=path) for key in _JOB_KEYS}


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

    Only triage and backup had a record before the JSON logs existed; their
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


def logs(job: str, limit: int = 50, path: Path | None = None) -> list[dict[str, Any]]:
    """Newest file logs first. `limit` caps how many rows the page reads."""
    if job not in _JOB_KEYS:
        return []
    directory = _log_directory(job, path)
    rows: list[dict[str, Any]] = []
    for log_id in reversed(_log_ids(directory)):
        target = directory / f"{log_id}.json"
        body = _read_log(target)
        if body is None:
            continue
        body.setdefault("id", log_id)
        body["path"] = _stored_path(target)
        rows.append(body)
        if len(rows) >= max(1, limit):
            break
    return rows


def log(job: str, log_id: int, path: Path | None = None) -> dict[str, Any] | None:
    """One log file by its auto-increment id, or None when it is gone."""
    if job not in _JOB_KEYS:
        return None
    target = _log_directory(job, path) / f"{int(log_id)}.json"
    body = _read_log(target)
    if body is None:
        return None
    body.setdefault("id", log_id)
    body["path"] = _stored_path(target)
    return body
