"""Background PII scan that suggests marking memories private.

Scans project-scoped memories for personal information with the built-in regex
rules and queues one review row (tool `pii`) per hit. It never changes a memory
and never stores the matched values in its report: only memory id, scope and
per-kind counts. Accepting the review row is what sets `sensitivity=private`
(see app.review_api); rejecting only closes the row. Pending `pii` rows are
excluded from the review gate, so a suggestion never hides a memory from
retrieval.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import policy, review_queue, schedule_plan

_LOCK = threading.Lock()
_BUSY = False
_THREAD: threading.Thread | None = None
_LAST: dict[str, Any] = {
    "running": False,
    "error": "",
    "report": "",
    "meta": {},
}
_SEEN_MAX = 5000
_SCAN_PAGE = 128
_SCAN_PAGES = 20


def directory() -> Path:
    return diag.directory("pii-suggest")


def latest_path() -> Path:
    return directory() / "latest.json"


def _state_path() -> Path:
    return directory() / "state.json"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def _read_report_file(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _archive_paths() -> list[Path]:
    try:
        files = [path for path in directory().glob("pii-suggest-*.json") if path.is_file()]
    except OSError:
        files = []
    return sorted(files, key=lambda path: path.name, reverse=True)


def overall_report_paths() -> list[Path]:
    paths: list[Path] = []
    if latest_path().is_file():
        paths.append(latest_path())
    paths.extend(_archive_paths())
    return paths


def reports() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in overall_report_paths():
        body = _read_report_file(path)
        if not body:
            continue
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        suggestions = body.get("suggestions") if isinstance(body.get("suggestions"), list) else []
        rows.append(
            {
                "name": path.name,
                "ran_at": meta.get("ran_at"),
                "suggestions": len(suggestions),
                "latest": path.name == "latest.json",
            }
        )
    return rows


def _report_path(name: str | None) -> Path | None:
    wanted = (name or "").strip()
    if not wanted or wanted == "latest.json":
        return latest_path() if latest_path().is_file() else None
    if Path(wanted).name != wanted:
        return None
    folder = directory()
    candidate = folder / wanted
    try:
        resolved = candidate.resolve()
        if resolved.parent != folder.resolve() or not resolved.is_file():
            return None
    except OSError:
        return None
    return candidate


def _read_state_unlocked() -> dict[str, Any]:
    try:
        body = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"last_finished": "", "seen": {}}
    if not isinstance(body, dict):
        return {"last_finished": "", "seen": {}}
    finished = body.get("last_finished")
    seen = body.get("seen")
    clean = {str(key): str(value) for key, value in seen.items()} if isinstance(seen, dict) else {}
    return {"last_finished": finished if isinstance(finished, str) else "", "seen": clean}


def _write_state_unlocked(state: dict[str, Any]) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        rt.logger.warning("pii suggest state write failed", exc_info=True)


def _alive() -> bool:
    return _BUSY or (_THREAD is not None and _THREAD.is_alive())


def _due(state: dict[str, Any]) -> bool:
    last = _parse(str(state.get("last_finished") or ""))
    if last is None:
        return True
    elapsed = (datetime.now().astimezone() - last).total_seconds()
    return elapsed >= schedule_plan.wait_seconds(
        "pii_suggest", float(getattr(rt, "PII_SUGGEST_INTERVAL", 86400))
    )


def running() -> bool:
    with _LOCK:
        return _alive()


def _mark_finished() -> None:
    with _LOCK:
        state = _read_state_unlocked()
        state["last_finished"] = _now()
        _write_state_unlocked(state)


def _record_result(result: dict[str, Any]) -> None:
    from app import schedule_state

    if result.get("ok"):
        meta = result.get("meta") or {}
        scanned = int(meta.get("scanned") or 0)
        hits = int(meta.get("hits") or 0)
        queued = int(meta.get("queued") or 0)
        existing = int(meta.get("existing") or 0)
        failed = int(meta.get("failed") or 0)
        parts = [f"扫描 {scanned} 条", f"命中 {hits} 条", f"入队 {queued} 条"]
        if existing:
            parts.append(f"已有待审 {existing}")
        if failed:
            parts.append(f"失败 {failed}")
        schedule_state.record(
            "pii_suggest",
            " · ".join(parts),
            ok=True,
            stats={
                "scanned": scanned,
                "hits": hits,
                "queued": queued,
                "existing": existing,
                "failed": failed,
                "elapsed_ms": meta.get("elapsed_ms"),
                "report": result.get("report"),
            },
        )
    else:
        schedule_state.record(
            "pii_suggest",
            "隐私扫描失败，详见日志",
            ok=False,
            stats={"error": str(result.get("error") or "")[:200]},
        )


def _signature(payload: dict[str, Any], text: str) -> str:
    raw = payload.get("norm_hash") or payload.get("hash")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return rt._text_digest(text)


def _is_project_scope(payload: dict[str, Any]) -> bool:
    scope = str(payload.get("scope") or "").strip().lower()
    if scope:
        return scope == "project"
    return bool(str(payload.get("project") or "").strip())


def _skip_reason(payload: dict[str, Any]) -> str:
    if rt._is_hidden(payload):
        return "hidden"
    if policy.is_private(payload):
        return "private"
    if policy.is_core(payload):
        return "core"
    if policy.is_summary_layer(payload):
        return "summary"
    if str(payload.get("source") or "") == "document":
        return "document"
    if not _is_project_scope(payload):
        return "scope"
    return ""


def _kinds_text(counts: dict[str, int]) -> str:
    return " / ".join(f"{kind}×{count}" for kind, count in sorted(counts.items()))


def _write_report(report: dict[str, Any]) -> Path | None:
    root = directory()
    try:
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        path = root / f"pii-suggest-{stamp}.json"
        suffix = 2
        while path.exists():
            path = root / f"pii-suggest-{stamp}-{suffix}.json"
            suffix += 1
        path.write_text(payload, encoding="utf-8")
        temporary = latest_path().with_suffix(".json.tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(latest_path())
    except OSError:
        rt.logger.warning("pii suggest report write failed", exc_info=True)
        return None
    return path


def run() -> dict[str, Any]:
    """Scan project-scoped memories once and queue review rows for PII hits."""
    client = rt.QDRANT_CLIENT
    if client is None:
        return {"ok": False, "error": "pii suggest requires Qdrant"}
    limit = max(1, int(getattr(rt, "PII_SUGGEST_LIMIT", 30)))
    with _LOCK:
        state = _read_state_unlocked()
    seen = dict(state.get("seen") or {})
    started = time.perf_counter()
    scanned = 0
    hits = 0
    queued = 0
    existing = 0
    failed = 0
    suggestions: list[dict[str, Any]] = []
    offset: Any = None
    pages = 0
    while len(suggestions) < limit and pages < _SCAN_PAGES:
        try:
            points, offset = client.scroll(
                collection_name=rt.COLLECTION,
                limit=_SCAN_PAGE,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            rt.logger.debug("pii suggest scroll failed", exc_info=True)
            failed += 1
            break
        pages += 1
        if not points:
            break
        for point in points:
            if len(suggestions) >= limit:
                break
            payload = dict(point.payload or {})
            if _skip_reason(payload):
                continue
            memory_id = str(point.id)
            text = rt._payload_text(payload)
            if not text:
                continue
            signature = _signature(payload, text)
            if str(seen.get(memory_id) or "") == signature:
                continue
            scanned += 1
            spans = policy.pii_spans(text)
            if not spans:
                seen[memory_id] = signature
                continue
            hits += 1
            kinds: dict[str, int] = {}
            for span in spans:
                kinds[span.kind] = kinds.get(span.kind, 0) + 1
            row = review_queue.get(rt.BACKUP_HISTORY_DB, memory_id)
            if row is not None and row.get("tool") == "pii":
                seen[memory_id] = signature
                continue
            if row is not None and row.get("status") == "pending":
                existing += 1
                continue
            row_id = review_queue.enqueue(
                rt.BACKUP_HISTORY_DB,
                tool="pii",
                memory_id=memory_id,
                user_id=str(payload.get("user_id") or "global"),
                project=str(payload.get("project") or ""),
                enters_search=True,
                refresh=True,
            )
            entry: dict[str, Any] = {
                "memory_id": memory_id,
                "scope": str(payload.get("user_id") or "global"),
                "project": str(payload.get("project") or ""),
                "kinds": dict(sorted(kinds.items())),
                "reason": f"正文命中个人信息：{_kinds_text(kinds)}",
                "queued": row_id is not None,
            }
            if row_id is None:
                failed += 1
                entry["error"] = "review enqueue failed"
            else:
                queued += 1
                seen[memory_id] = signature
            suggestions.append(entry)
        if offset is None:
            break
    if len(seen) > _SEEN_MAX:
        seen = dict(list(seen.items())[-_SEEN_MAX:])
    state["seen"] = seen
    with _LOCK:
        _write_state_unlocked(state)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    report = {
        "meta": {
            "ran_at": _now(),
            "elapsed_ms": round(elapsed_ms, 1),
            "limit": limit,
            "scanned": scanned,
            "hits": hits,
            "queued": queued,
            "existing": existing,
            "failed": failed,
        },
        "suggestions": suggestions,
    }
    path = _write_report(report)
    rt.logger.info(
        "pii suggest done scanned=%s hits=%s queued=%s existing=%s failed=%s elapsed_ms=%.1f",
        scanned,
        hits,
        queued,
        existing,
        failed,
        elapsed_ms,
    )
    return {
        "ok": True,
        "report": str(path) if path is not None else "",
        "meta": report["meta"],
        "suggestions": suggestions,
    }


def snapshot(report_name: str | None = None) -> dict[str, Any]:
    """Latest (or one archived) report plus live state and schedule history."""
    report = (report_name or "").strip()
    selected = report or "latest.json"
    path = _report_path(selected) if report else latest_path()
    body = _read_report_file(path) if path is not None else {}
    report_error = "没有这份报告" if report and path is None else ""
    with _LOCK:
        state = dict(_LAST)
    try:
        from app import schedule_state

        history = schedule_state.snapshot().get("pii_suggest", [])
    except Exception:
        rt.logger.debug("pii suggest history read failed", exc_info=True)
        history = []
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else state.get("meta") or {}
    suggestions = body.get("suggestions") if isinstance(body.get("suggestions"), list) else []
    return {
        "running": bool(state.get("running")),
        "error": str(state.get("error") or ""),
        "report": str(state.get("report") or ""),
        "meta": meta,
        "suggestions": suggestions,
        "reports": reports(),
        "selected_report": selected if report and path is not None else "",
        "report_error": report_error,
        "enabled": bool(getattr(rt, "PII_SUGGEST", False)),
        "interval": int(getattr(rt, "PII_SUGGEST_INTERVAL", 0)),
        "limit": int(getattr(rt, "PII_SUGGEST_LIMIT", 0)),
        "history": history,
    }


def _worker() -> None:
    global _BUSY
    try:
        result = run()
        with _LOCK:
            if result.get("ok"):
                _LAST["error"] = ""
                _LAST["report"] = str(result.get("report") or "")
                _LAST["meta"] = result.get("meta") or {}
            else:
                _LAST["error"] = str(result.get("error") or "隐私扫描失败")
        _record_result(result)
    except Exception as exc:  # noqa: BLE001 - keep the worker from dying silently
        rt.logger.exception("pii suggest failed")
        with _LOCK:
            _LAST["error"] = f"隐私扫描失败：{type(exc).__name__}"
        _record_result({"ok": False, "error": type(exc).__name__})
    finally:
        _mark_finished()
        with _LOCK:
            _BUSY = False
            _LAST["running"] = False


def maybe_due() -> None:
    """Clock entry. Off, busy, or still inside the interval does nothing."""
    if not bool(getattr(rt, "PII_SUGGEST", False)):
        return
    if _alive():
        return
    with _LOCK:
        state = _read_state_unlocked()
    if not _due(state):
        return
    result = start()
    if result.get("ok"):
        return
    error = str(result.get("error") or "隐私扫描启动失败")
    if error == "隐私扫描进行中":
        return
    _record_result({"ok": False, "error": error})
    _mark_finished()


def start() -> dict[str, Any]:
    """Start one scan pass on a background thread."""
    global _BUSY, _THREAD
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "pii suggest requires Qdrant"}
    with _LOCK:
        if _BUSY:
            return {"ok": False, "error": "隐私扫描进行中"}
        _BUSY = True
        _LAST.update({"running": True, "error": ""})
        thread = threading.Thread(
            target=_worker,
            name="ai-memory-pii-suggest",
            daemon=True,
        )
        _THREAD = thread
        try:
            thread.start()
        except Exception:
            _BUSY = False
            _LAST["running"] = False
            raise
    return {"ok": True, "text": "隐私扫描已开始", "pii_suggest": snapshot()}
