"""Run each parser profile at its own local clock time.

Saving a time arms the next occurrence. A time that has already passed today
waits until tomorrow, so saving does not scan immediately. If the process
misses a time it had already armed, the next start catches up once. A changed
file is reparsed by that scan; an unchanged mtime is skipped.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, doc_ingest_history, secret_store

logger = logging.getLogger("ai-memory-mcp")

_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_MODES = frozenset({"now", "daily", "once"})
_ONCE_DONE = "once"


def wake() -> None:
    """Ask the schedule loop to read the saved profiles again."""
    rt._PARSER_SCHEDULE_WAKE.set()


def stop() -> None:
    rt._PARSER_SCHEDULE_STOP.set()
    rt._PARSER_SCHEDULE_WAKE.set()


def arm_saved(name: str) -> None:
    """Arm the profile that was just saved, or drop the slot when it is gone."""
    cleaned = name.strip()
    if not cleaned:
        return
    try:
        store = secret_store.open_default()
        try:
            opened = store.get_profile("parser", cleaned)
        finally:
            store.close()
    except secret_store.SecretError:
        logger.warning("parser schedule was not armed")
        return
    run_at = ""
    run_mode = ""
    if opened is not None:
        public, _secret = opened
        run_at = str(public.get("run_at") or "")
        run_mode = str(public.get("run_mode") or "")
    remember(cleaned, run_at, wake_loop=True, run_mode=run_mode)


def start_now(name: str) -> str:
    """Scan a profile saved as 立即执行. Other modes return an empty note."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    try:
        store = secret_store.open_default()
        try:
            opened = store.get_profile("parser", cleaned)
        finally:
            store.close()
    except secret_store.SecretError:
        logger.warning("parser immediate run was not started")
        return ""
    if opened is None:
        return ""
    public, _secret = opened
    if str(public.get("run_mode") or "") != "now":
        return ""
    if doc_ingest_history.open_profile(rt.BACKUP_HISTORY_DB, cleaned):
        return "已保存。这一条还在解析，等它结束再试。"
    from app.document_ingest import ingest_documents

    try:
        result = ingest_documents(
            strategy=str(public.get("strategy") or ""),
            doc_dir=str(public.get("doc_dir") or ""),
            suffixes=str(public.get("suffixes") or ""),
            profile=cleaned,
            trigger="now",
        )
    except Exception:
        logger.exception("parser immediate run failed name=%s", cleaned)
        return "已保存。解析没有开始。"
    if not result.get("ingest_id"):
        detail = str(result.get("error") or "解析没有开始")
        return f"已保存。{detail}"
    return ""


def drop(name: str) -> None:
    _delete_slot(name.strip())
    wake()


def describe() -> list[dict[str, Any]]:
    """Public schedule rows: next run and the newest scan for each profile."""
    rows = _profiles()
    latest = doc_ingest_history.latest_for_profiles(
        rt.BACKUP_HISTORY_DB, [str(row["name"]) for row in rows]
    )
    now = datetime.now().astimezone()
    described: list[dict[str, Any]] = []
    for row in rows:
        name = str(row["name"])
        run_at = str(row["run_at"])
        mode = _stored_mode(str(row["run_mode"]), run_at)
        slot = _slot_date(name) if mode in {"daily", "once"} and _TIME.fullmatch(run_at) else None
        if mode == "once" and slot == _ONCE_DONE:
            moment = None
        else:
            moment = _next_for_view(now, run_at if mode in {"daily", "once"} else "", slot)
        described.append(
            {
                "name": name,
                "run_mode": mode,
                "run_at": run_at if mode in {"daily", "once"} and _TIME.fullmatch(run_at) else "",
                "next_run_at": moment.isoformat(timespec="seconds") if moment else None,
                "last": _last_view(latest.get(name)),
            }
        )
    return described


def loop() -> None:
    """Sleep until the next armed time, then scan that profile's directory."""
    while not rt._PARSER_SCHEDULE_STOP.is_set():
        delay = 3600.0
        try:
            jobs = _clock_jobs(_profiles())
            _ensure_missing(jobs)
            now = datetime.now().astimezone()
            soonest: datetime | None = None
            for job in jobs:
                name = str(job["name"])
                run_at = str(job["run_at"])
                slot = _slot_date(name) or ""
                if slot == _ONCE_DONE:
                    continue
                if _due(now, run_at, slot):
                    busy = bool(doc_ingest_history.open_profile(rt.BACKUP_HISTORY_DB, name))
                    if job["mode"] == "once" and busy:
                        _mark(name, run_at, now.date().isoformat())
                        logger.info("parser schedule skip name=%s reason=busy", name)
                        slot = now.date().isoformat()
                    elif job["mode"] == "once":
                        _run(job)
                        _mark(name, run_at, _ONCE_DONE)
                        slot = _ONCE_DONE
                    else:
                        _mark(name, run_at, now.date().isoformat())
                        if busy:
                            logger.info("parser schedule skip name=%s reason=busy", name)
                        else:
                            _run(job)
                        slot = now.date().isoformat()
                if slot == _ONCE_DONE:
                    continue
                moment = next_fire(now, run_at, slot)
                if soonest is None or moment < soonest:
                    soonest = moment
            if soonest is not None:
                delay = max(1.0, (soonest - datetime.now().astimezone()).total_seconds())
        except Exception:
            logger.exception("parser schedule tick failed")
            delay = 60.0
        if _wait(delay):
            return


def next_fire(now: datetime, run_at: str, slot_date: str) -> datetime:
    """Next local occurrence after an armed slot. A consumed day waits until tomorrow."""
    today_at = _at(now, run_at)
    if slot_date == now.date().isoformat() or now >= today_at:
        return today_at + timedelta(days=1)
    return today_at


def remember(name: str, run_at: str, *, wake_loop: bool, run_mode: str = "") -> None:
    cleaned = run_at.strip()
    if len(cleaned) == 8 and cleaned[5] == ":":
        cleaned = cleaned[:5]
    mode = _stored_mode(run_mode, cleaned)
    if mode not in {"daily", "once"} or not _TIME.fullmatch(cleaned):
        _delete_slot(name)
    else:
        now = datetime.now().astimezone()
        slot = now.date().isoformat() if _reached(now, cleaned) else ""
        _upsert(name, cleaned, slot, now)
    if wake_loop:
        wake()


def _profiles() -> list[dict[str, str]]:
    try:
        store = secret_store.open_default()
    except secret_store.SecretError:
        logger.warning("parser schedules skipped; secrets store is closed")
        return []
    try:
        rows = store.list_public("parser")
    finally:
        store.close()
    found: list[dict[str, str]] = []
    for row in rows:
        public = row.get("public") if isinstance(row.get("public"), dict) else {}
        found.append(
            {
                "name": str(row.get("name") or ""),
                "strategy": str(public.get("strategy") or ""),
                "doc_dir": str(public.get("doc_dir") or ""),
                "suffixes": str(public.get("suffixes") or ""),
                "run_at": str(public.get("run_at") or ""),
                "run_mode": str(public.get("run_mode") or ""),
            }
        )
    return found


def _stored_mode(run_mode: str, run_at: str) -> str:
    """Saved mode. An older row with only a clock time still repeats daily."""
    if run_mode in _MODES:
        return run_mode
    if _TIME.fullmatch(run_at):
        return "daily"
    return ""


def _clock_jobs(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    jobs: list[dict[str, str]] = []
    for row in rows:
        mode = _stored_mode(str(row.get("run_mode") or ""), str(row.get("run_at") or ""))
        if mode not in {"daily", "once"} or not _TIME.fullmatch(str(row.get("run_at") or "")):
            continue
        job = dict(row)
        job["mode"] = mode
        jobs.append(job)
    return jobs


def _ensure_missing(jobs: list[dict[str, str]]) -> None:
    for job in jobs:
        name = job["name"]
        if name and _slot_date(name) is None:
            remember(name, job["run_at"], wake_loop=False, run_mode=job["mode"])


def _run(job: dict[str, str]) -> None:
    from app.document_ingest import ingest_documents

    name = job["name"]
    try:
        result = ingest_documents(
            strategy=job["strategy"],
            doc_dir=job["doc_dir"],
            suffixes=job["suffixes"],
            profile=name,
            trigger="once" if job.get("mode") == "once" else "schedule",
        )
    except Exception:
        logger.exception("scheduled parser run failed name=%s", name)
        return
    logger.info(
        "parser schedule name=%s ok=%s id=%s",
        name,
        result.get("ok"),
        result.get("ingest_id"),
    )


def _due(now: datetime, run_at: str, slot_date: str) -> bool:
    if slot_date == _ONCE_DONE:
        return False
    return _reached(now, run_at) and slot_date != now.date().isoformat()


def _reached(now: datetime, run_at: str) -> bool:
    hour, minute = _parts(run_at)
    return (now.hour, now.minute) >= (hour, minute)


def _next_for_view(now: datetime, run_at: str, slot_date: str | None) -> datetime | None:
    if slot_date == _ONCE_DONE or not _TIME.fullmatch(run_at):
        return None
    if slot_date is None:
        today_at = _at(now, run_at)
        if now >= today_at:
            return today_at + timedelta(days=1)
        return today_at
    return next_fire(now, run_at, slot_date)


def _at(now: datetime, run_at: str) -> datetime:
    hour, minute = _parts(run_at)
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _parts(run_at: str) -> tuple[int, int]:
    hour, minute = run_at.split(":", 1)
    return int(hour), int(minute)


def _last_view(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    started = str(row.get("started_at") or "")
    finished = str(row.get("finished_at") or "")
    return {
        "id": int(row.get("id") or 0),
        "status": str(row.get("status") or ""),
        "ok": bool(row.get("ok")),
        "started_at": started,
        "finished_at": finished,
        "duration_ms": _duration_ms(started, finished),
        "added": int(row.get("added") or 0),
        "updated": int(row.get("updated") or 0),
        "skipped": int(row.get("skipped") or 0),
        "deleted": int(row.get("deleted") or 0),
        "rejected": int(row.get("rejected") or 0),
        "error": str(row.get("error") or ""),
        "trigger": str(row.get("trigger") or ""),
    }


def _duration_ms(started: str, finished: str) -> int | None:
    if not started or not finished:
        return None
    try:
        begin = datetime.fromisoformat(started)
        end = datetime.fromisoformat(finished)
    except ValueError:
        return None
    if end < begin:
        return None
    return int((end - begin).total_seconds() * 1000)


def _wait(seconds: float) -> bool:
    if rt._PARSER_SCHEDULE_STOP.is_set():
        return True
    if rt._PARSER_SCHEDULE_WAKE.wait(max(0.0, seconds)):
        rt._PARSER_SCHEDULE_WAKE.clear()
    return rt._PARSER_SCHEDULE_STOP.is_set()


def _slot_date(name: str) -> str | None:
    """The consumed local date, '' when armed but not yet run, or None when missing."""
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            row = connection.execute(
                "SELECT slot_date FROM parser_schedule_slot WHERE profile = ?",
                (name,),
            ).fetchone()
        finally:
            connection.close()
    except Exception:
        logger.warning("parser schedule slot read failed", exc_info=True)
        return datetime.now().astimezone().date().isoformat()
    if row is None:
        return None
    return str(row["slot_date"] or "")


def _mark(name: str, run_at: str, slot_date: str) -> None:
    _upsert(name, run_at, slot_date, datetime.now().astimezone())


def _upsert(name: str, run_at: str, slot_date: str, now: datetime) -> None:
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            connection.execute(
                """
                INSERT INTO parser_schedule_slot (profile, run_at, slot_date, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (profile) DO UPDATE SET
                    run_at = excluded.run_at,
                    slot_date = excluded.slot_date,
                    updated_at = excluded.updated_at
                """,
                (name, run_at, slot_date, audit_log.stamp(now)),
            )
        finally:
            connection.close()
    except Exception:
        logger.warning("parser schedule slot write failed", exc_info=True)


def _delete_slot(name: str) -> None:
    if not name:
        return
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
        try:
            connection.execute("DELETE FROM parser_schedule_slot WHERE profile = ?", (name,))
        finally:
            connection.close()
    except Exception:
        logger.warning("parser schedule slot delete failed", exc_info=True)
