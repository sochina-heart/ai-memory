"""Reconcile a Markdown directory into document memories.

Chunks are stored verbatim through `memory_add` / `memory_update` with
`source=document`, so they are screened and are not distilled. Identity is
`relative path#heading#ordinal`. Unchanged text keeps its id and is not
embedded again. A chunk the secret policy rejects stays as it was.

A file whose `st_mtime_ns` still equals the timestamp stored after its last
fully successful ingest is not read or parsed again. The stored strategy must
match too. A failed file does not update that timestamp, so the next scan
retries it.

When the background worker is running, files that still need work are handed
to the configured queue (the same backend as the distill queue, with its own
key). The call returns after enqueue. A job the queue refuses runs in this
call instead, and its counts are included in the return. `status` stays
`queued` only while at least one job is still on the queue. Chunk vectors use
the configured embed cache with the `ai-memory:doc-embed` prefix.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from app import doc_ingest_history, document_parser

_SOURCE = "document"
_METHOD = "document"
_QUEUE_USER = "docingest"
_QUEUE_KEY = "ai-memory:docingest"
_QUEUE_STREAM = "ai-memory-docingest"
_QUEUE_SUBJECT = "ai-memory.docingest"
_QUEUE_DURABLE = "ai-memory-docingest"
_QUEUE_MAX = 100_000
logger = logging.getLogger("ai-memory-mcp")


def memory_ingest_documents(project: str | None = None) -> dict[str, Any]:
    """Scan the configured directory and align `source=document` memories.

    project: same syntax as `memory_add`. Omit it to store under the global scope.
    The saved scan record lists each path, key, and action, and does not include
    chunk text.
    """
    return ingest_documents(project, trigger="tool")


def ingest_documents(
    project: str | None = None,
    *,
    strategy: str | None = None,
    doc_dir: str | None = None,
    suffixes: str | None = None,
    profile: str = "",
    trigger: str = "",
) -> dict[str, Any]:
    """Scan one directory.

    The MCP tool leaves strategy and doc_dir empty and uses the selected parser
    profile, including its file suffixes. A scheduled or manual run passes that
    profile's own strategy, directory, suffixes, and name. Empty suffixes mean md.
    """
    started = datetime.now(UTC)
    timer = time.perf_counter()
    items: list[dict[str, Any]] = []
    strategy_name = ""
    directory = ""
    try:
        if (strategy is None) != (doc_dir is None):
            raise document_parser.ParserError("策略和目录要一起给出")
        if strategy is not None and doc_dir is not None:
            parser = document_parser.by_name(strategy)
            root = document_parser.validate_doc_dir(doc_dir)
            picked = document_parser.normalize_suffixes(suffixes)
        else:
            parser, root = document_parser.snapshot()
            picked = document_parser.suffixes()
        strategy_name = parser.name
        directory = str(root)
        user_id, project_clean, _scope, project_ref, scope_error = rt._write_scope(project)
        if scope_error:
            return _done(
                timer,
                started,
                ok=False,
                strategy=strategy_name,
                directory=directory,
                project=project or "",
                items=[],
                error=scope_error,
                files=[],
                profile=profile,
                trigger=trigger,
            )
        if rt.QDRANT_CLIENT is None:
            return _done(
                timer,
                started,
                ok=False,
                strategy=strategy_name,
                directory=directory,
                project=project_clean or "",
                items=[],
                error="document ingest requires Qdrant",
                files=[],
                profile=profile,
                trigger=trigger,
            )
        entries, skipped = document_parser.iter_markdown(root, picked)
        for relative, reason in skipped:
            items.append(_item(relative, "", "rejected", error=reason))
        seen = {entry.relative for entry in entries}
        for relative, reason in skipped:
            if reason == "无法读取":
                seen.add(relative)
        user_ids = rt._dedupe_user_ids(user_id, project_ref)
        project_key = project_clean or ""
        stamps = doc_ingest_history.load_file_mtimes(
            rt.BACKUP_HISTORY_DB,
            doc_dir=directory,
            project=project_key,
        )
        existing = _load_existing(user_ids)
        if rt._DOC_INGEST_ASYNC:
            submitted = _submit_async(
                timer=timer,
                started=started,
                project=project,
                project_key=project_key,
                strategy_name=strategy_name,
                directory=directory,
                entries=entries,
                items=items,
                seen=seen,
                stamps=stamps,
                existing=existing,
                profile=profile,
                trigger=trigger,
            )
            if submitted is not None:
                return submitted
        file_reports: list[dict[str, Any]] = []
        redaction_counts: dict[str, int] = {}
        for entry in entries:
            prior = existing.get(entry.relative, {})
            stamp = stamps.get(entry.relative)
            if (
                prior
                and stamp is not None
                and stamp[0] == strategy_name
                and stamp[1] == entry.mtime_ns
            ):
                file_items = [
                    _item(entry.relative, ref, "skipped", memory_id=point["id"])
                    for ref, point in prior.items()
                ]
                items.extend(file_items)
                file_reports.append(_file_report(entry.relative, _count_actions(file_items)))
                continue
            try:
                text = entry.path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                items.append(_item(entry.relative, "", "rejected", error="无法读取"))
                continue
            report, file_items = _reconcile_file(
                project,
                parser,
                entry.relative,
                text,
                prior,
            )
            items.extend(file_items)
            _merge_redaction_counts(redaction_counts, _take_redaction_counts(report))
            file_reports.append(report)
            if report["rejected"] == 0 and _mtime_still(entry):
                doc_ingest_history.save_file_mtime(
                    rt.BACKUP_HISTORY_DB,
                    doc_dir=directory,
                    project=project_key,
                    document_path=entry.relative,
                    strategy=strategy_name,
                    mtime_ns=entry.mtime_ns,
                    updated_at=datetime.now(UTC),
                )
        for relative, points in existing.items():
            if relative in seen:
                continue
            removed_all = True
            for ref, point in points.items():
                removed = _delete(point["id"])
                if not removed:
                    removed_all = False
                items.append(
                    _item(
                        relative,
                        ref,
                        "deleted" if removed else "rejected",
                        memory_id=point["id"] if removed else "",
                        error="" if removed else "写入失败",
                    )
                )
            if removed_all:
                doc_ingest_history.delete_file_mtime(
                    rt.BACKUP_HISTORY_DB,
                    doc_dir=directory,
                    project=project_key,
                    document_path=relative,
                )
        for relative in stamps:
            if relative in seen or relative in existing:
                continue
            doc_ingest_history.delete_file_mtime(
                rt.BACKUP_HISTORY_DB,
                doc_dir=directory,
                project=project_key,
                document_path=relative,
            )
        failed = any(item["action"] == "rejected" for item in items)
        return _done(
            timer,
            started,
            ok=not failed,
            strategy=strategy_name,
            directory=directory,
            project=project_clean or "",
            items=items,
            error="" if not failed else "部分块未写入",
            files=file_reports,
            profile=profile,
            trigger=trigger,
            redaction_counts=redaction_counts,
        )
    except document_parser.ParserError as exc:
        return _done(
            timer,
            started,
            ok=False,
            strategy=strategy_name or document_parser.active_name(),
            directory=directory,
            project=project or "",
            items=items,
            error=str(exc),
            files=[],
            profile=profile,
            trigger=trigger,
        )
    except Exception:
        rt.logger.exception("document ingest failed")
        return _done(
            timer,
            started,
            ok=False,
            strategy=strategy_name,
            directory=directory,
            project=project or "",
            items=items,
            error="internal error; see service logs",
            files=[],
            profile=profile,
            trigger=trigger,
        )


def open_queue(*, socket_timeout: float) -> Any:
    """The configured queue backend, with this feature's own key and subject."""
    from app import distill_queue as distill_queue_lib

    return distill_queue_lib.open_distill_queue(
        os.getenv("AI_MEMORY_DISTILL_BACKEND", "memory"),
        maxsize=_QUEUE_MAX,
        redis_url=os.getenv("AI_MEMORY_REDIS_URL", ""),
        key=_QUEUE_KEY,
        nats_url=os.getenv("AI_MEMORY_NATS_URL", ""),
        nats_stream=_QUEUE_STREAM,
        nats_subject=_QUEUE_SUBJECT,
        nats_durable=_QUEUE_DURABLE,
        sqlite_path=os.getenv("AI_MEMORY_SQLITE_PATH", str(rt.ROOT / "data" / "ai-memory.sqlite")),
        socket_timeout=socket_timeout,
    )


def handle_queued(payload: str) -> list[dict[str, Any]]:
    """Run one queued file or deletion. The last job closes the scan row.

    Returns the items recorded for this job. An empty list means the payload
    was dropped before any work was recorded.
    """
    try:
        job = json.loads(payload)
    except json.JSONDecodeError:
        logger.warning("document ingest job dropped; payload was not json")
        return []
    if not isinstance(job, dict):
        return []
    ingest_id = int(job.get("ingest_id") or 0)
    items: list[dict[str, Any]] = []
    try:
        kind = str(job.get("op") or "")
        if kind == "file":
            items = _run_queued_file(job)
        elif kind == "vanish":
            items = _run_queued_vanish(job)
        else:
            logger.warning("document ingest job op=%s", kind)
    except Exception:
        logger.exception("document ingest job failed")
        items = [_item(str(job.get("path") or ""), "", "rejected", error="写入失败")]
        if ingest_id:
            doc_ingest_history.add_counts(
                rt.BACKUP_HISTORY_DB,
                ingest_id,
                rejected=1,
                items=items,
            )
    finally:
        if ingest_id:
            doc_ingest_history.complete_job(rt.BACKUP_HISTORY_DB, ingest_id)
    return items


def _submit_async(
    *,
    timer: float,
    started: datetime,
    project: str | None,
    project_key: str,
    strategy_name: str,
    directory: str,
    entries: list[document_parser.MarkdownFile],
    items: list[dict[str, Any]],
    seen: set[str],
    stamps: dict[str, tuple[str, int]],
    existing: dict[str, dict[str, dict[str, str]]],
    profile: str = "",
    trigger: str = "",
) -> dict[str, Any] | None:
    queued_items = list(items)
    file_reports: list[dict[str, Any]] = []
    jobs: list[dict[str, Any]] = []
    for entry in entries:
        prior = existing.get(entry.relative, {})
        stamp = stamps.get(entry.relative)
        if prior and stamp is not None and stamp[0] == strategy_name and stamp[1] == entry.mtime_ns:
            file_items = [
                _item(entry.relative, ref, "skipped", memory_id=point["id"])
                for ref, point in prior.items()
            ]
            queued_items.extend(file_items)
            file_reports.append(_file_report(entry.relative, _count_actions(file_items)))
            continue
        jobs.append(
            {
                "op": "file",
                "project": project,
                "project_key": project_key,
                "doc_dir": directory,
                "strategy": strategy_name,
                "path": entry.relative,
                "priors": prior,
            }
        )
    for relative, points in existing.items():
        if relative in seen:
            continue
        jobs.append(
            {
                "op": "vanish",
                "project_key": project_key,
                "doc_dir": directory,
                "path": relative,
                "points": [{"ref": ref, "id": point["id"]} for ref, point in points.items()],
            }
        )
    for relative in stamps:
        if relative in seen or relative in existing:
            continue
        doc_ingest_history.delete_file_mtime(
            rt.BACKUP_HISTORY_DB,
            doc_dir=directory,
            project=project_key,
            document_path=relative,
        )
    counts = _count_actions(queued_items)
    paths = {str(item.get("document_path") or "") for item in queued_items}
    paths.discard("")
    paths.update(str(job["path"]) for job in jobs)
    ingest_id = doc_ingest_history.start_scan(
        rt.BACKUP_HISTORY_DB,
        started_at=started,
        strategy=strategy_name,
        doc_dir=directory,
        project=project_key,
        files=len(paths),
        added=counts["added"],
        updated=counts["updated"],
        skipped=counts["skipped"],
        deleted=counts["deleted"],
        rejected=counts["rejected"],
        error="",
        pending=len(jobs),
        items=queued_items,
        profile=profile,
        trigger=trigger,
    )
    if ingest_id is None:
        return None
    queued = 0
    for job in jobs:
        job["ingest_id"] = ingest_id
        payload = json.dumps(job, ensure_ascii=False, separators=(",", ":"))
        if "\n" in payload:
            payload = payload.replace("\n", " ")
        if rt._DOC_INGEST_QUEUE.put(_QUEUE_USER, payload):
            queued += 1
            continue
        logger.warning("document ingest queue rejected a job; running it inline")
        produced = handle_queued(payload)
        extra = _count_actions(produced)
        for name, value in extra.items():
            counts[name] += value
        if str(job.get("op") or "") == "file":
            file_reports.append(_file_report(str(job.get("path") or ""), extra))
    if queued:
        status = "queued"
    elif counts["rejected"]:
        status = "failed"
    else:
        status = "done"
    result: dict[str, Any] = {
        "ok": status != "failed",
        "status": status,
        "ingest_id": ingest_id,
        "strategy": strategy_name,
        "doc_dir": directory,
        "project": project_key or None,
        "files": file_reports,
        **counts,
    }
    if status == "failed":
        result["error"] = "部分块未写入"
    logger.info(
        "document ingest id=%s queued=%s inline=%s backend=%s",
        ingest_id,
        queued,
        len(jobs) - queued,
        rt._DOC_INGEST_QUEUE.name,
    )
    return rt._finish(result, timer, "memory_ingest_documents")


def _run_queued_file(job: dict[str, Any]) -> list[dict[str, Any]]:
    relative = str(job.get("path") or "")
    root = Path(str(job.get("doc_dir") or ""))
    path = root / relative
    try:
        real = path.resolve()
        real.relative_to(root.resolve())
    except (OSError, ValueError):
        rejected = [_item(relative, "", "rejected", error="路径越界")]
        _record_job(job, rejected)
        return rejected
    if not real.is_file():
        rejected = [_item(relative, "", "rejected", error="无法读取")]
        _record_job(job, rejected)
        return rejected
    try:
        mtime_ns = real.stat().st_mtime_ns
        text = real.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        rejected = [_item(relative, "", "rejected", error="无法读取")]
        _record_job(job, rejected)
        return rejected
    parser = document_parser.by_name(str(job.get("strategy") or ""))
    entry = document_parser.MarkdownFile(relative, real, mtime_ns)
    report, file_items = _reconcile_file(
        job.get("project"),
        parser,
        relative,
        text,
        job.get("priors") or {},
    )
    _take_redaction_counts(report)
    _record_job(job, file_items)
    if report["rejected"] == 0 and _mtime_still(entry):
        doc_ingest_history.save_file_mtime(
            rt.BACKUP_HISTORY_DB,
            doc_dir=str(job.get("doc_dir") or ""),
            project=str(job.get("project_key") or ""),
            document_path=relative,
            strategy=str(job.get("strategy") or ""),
            mtime_ns=mtime_ns,
            updated_at=datetime.now(UTC),
        )
    return file_items


def _run_queued_vanish(job: dict[str, Any]) -> list[dict[str, Any]]:
    relative = str(job.get("path") or "")
    items: list[dict[str, Any]] = []
    removed_all = True
    for point in job.get("points") or []:
        memory_id = str(point.get("id") or "")
        removed = _delete(memory_id) if memory_id else False
        if not removed:
            removed_all = False
        items.append(
            _item(
                relative,
                str(point.get("ref") or ""),
                "deleted" if removed else "rejected",
                memory_id=memory_id if removed else "",
                error="" if removed else "写入失败",
            )
        )
    if removed_all:
        doc_ingest_history.delete_file_mtime(
            rt.BACKUP_HISTORY_DB,
            doc_dir=str(job.get("doc_dir") or ""),
            project=str(job.get("project_key") or ""),
            document_path=relative,
        )
    _record_job(job, items)
    return items


def _record_job(job: dict[str, Any], items: list[dict[str, Any]]) -> None:
    counts = _count_actions(items)
    doc_ingest_history.add_counts(
        rt.BACKUP_HISTORY_DB,
        int(job.get("ingest_id") or 0),
        added=counts["added"],
        updated=counts["updated"],
        skipped=counts["skipped"],
        deleted=counts["deleted"],
        rejected=counts["rejected"],
        items=items,
    )


def _mtime_still(entry: document_parser.MarkdownFile) -> bool:
    """False when the file changed while this scan was reading or writing it."""
    try:
        return entry.path.stat().st_mtime_ns == entry.mtime_ns
    except OSError:
        return False


def _count_actions(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"added": 0, "updated": 0, "skipped": 0, "deleted": 0, "rejected": 0}
    for item in items:
        action = str(item.get("action") or "")
        if action in counts:
            counts[action] += 1
    return counts


def _reconcile_file(
    project: str | None,
    parser: document_parser.DocumentParser,
    relative: str,
    text: str,
    existing: dict[str, dict[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    counts = {"added": 0, "updated": 0, "skipped": 0, "deleted": 0, "rejected": 0}
    items: list[dict[str, Any]] = []
    redaction_counts: dict[str, int] = {}
    try:
        chunks = parser.parse(text, rt.MAX_ADD_CHARS)
    except Exception:
        rt.logger.exception("document parse failed path=%s", relative)
        items.append(_item(relative, "", "rejected", error="无法解析"))
        counts["rejected"] += 1
        return _with_redaction_counts(_file_report(relative, counts), redaction_counts), items
    blocked: set[str] = set()
    seen_refs: set[str] = set()
    file_failed = False
    for chunk in chunks:
        ref = document_parser.provenance_ref(relative, chunk)
        if document_parser.ref_too_long(ref):
            items.append(_item(relative, ref[:256], "rejected", error="键过长"))
            counts["rejected"] += 1
            file_failed = True
            continue
        seen_refs.add(ref)
        content = chunk.text.strip()
        if len(content) > rt.MAX_ADD_CHARS:
            items.append(_item(relative, ref, "rejected", error="超过 4000 字"))
            counts["rejected"] += 1
            blocked.add(ref)
            file_failed = True
            continue
        screened = rt.screen_secret(content, "memory_ingest_documents")
        if screened.action == "reject":
            items.append(_item(relative, ref, "rejected", error="含凭证"))
            counts["rejected"] += 1
            blocked.add(ref)
            file_failed = True
            continue
        stored = screened.text.strip()
        redacted = screened.action == "redact"
        if redacted:
            _add_redaction_counts(redaction_counts, screened)
        previous = existing.get(ref)
        if previous is not None and previous.get("norm_hash") == rt._text_digest(stored):
            items.append(
                _item(relative, ref, "skipped", memory_id=previous["id"], redacted=redacted)
            )
            counts["skipped"] += 1
            continue
        if previous is None:
            result = write.memory_add(
                stored,
                project=project,
                category="fact",
                source=_SOURCE,
                split=False,
                dedupe=False,
                provenance_method=_METHOD,
                provenance_ref=ref,
                document_path=relative,
            )
            memory_id = _new_id(result)
            if not result.get("ok") or not memory_id:
                items.append(_item(relative, ref, "rejected", error="写入失败"))
                counts["rejected"] += 1
                file_failed = True
                continue
            items.append(_item(relative, ref, "added", memory_id=memory_id, redacted=redacted))
            counts["added"] += 1
            continue
        result = write.memory_update(previous["id"], text=stored, embed_cache="document")
        if not result.get("ok"):
            items.append(
                _item(relative, ref, "rejected", memory_id=previous["id"], error="写入失败")
            )
            counts["rejected"] += 1
            blocked.add(ref)
            file_failed = True
            continue
        items.append(_item(relative, ref, "updated", memory_id=previous["id"], redacted=redacted))
        counts["updated"] += 1
    if not file_failed:
        for ref, point in existing.items():
            if ref in seen_refs or ref in blocked:
                continue
            removed = _delete(point["id"])
            action = "deleted" if removed else "rejected"
            items.append(
                _item(
                    relative,
                    ref,
                    action,
                    memory_id=point["id"] if removed else "",
                    error="" if removed else "写入失败",
                )
            )
            counts[action] += 1
    return _with_redaction_counts(_file_report(relative, counts), redaction_counts), items


def _load_existing(user_ids: list[str]) -> dict[str, dict[str, dict[str, str]]]:
    found: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    for user_id in user_ids:
        for point in rt._scroll_user(user_id):
            payload = point.payload or {}
            if rt._is_hidden(payload):
                continue
            if str(payload.get("source") or "") != _SOURCE:
                continue
            relative = str(payload.get("document_path") or "").strip()
            ref = str(payload.get("provenance_ref") or "").strip()
            if not relative or not ref:
                continue
            found[relative][ref] = {
                "id": str(point.id),
                "norm_hash": str(payload.get("norm_hash") or ""),
            }
    return found


def _delete(memory_id: str) -> bool:
    result = write.memory_delete(memory_id)
    return bool(result.get("ok"))


def _new_id(result: dict[str, Any]) -> str:
    for row in result.get("added") or []:
        if isinstance(row, dict) and row.get("id"):
            return str(row["id"])
    ids = result.get("ids") or []
    if ids:
        return str(ids[0])
    return ""


def _item(
    relative: str,
    ref: str,
    action: str,
    *,
    memory_id: str = "",
    redacted: bool = False,
    error: str = "",
) -> dict[str, Any]:
    return {
        "document_path": relative,
        "ref": ref,
        "action": action,
        "memory_id": memory_id,
        "redacted": redacted,
        "error": error,
    }


def _file_report(relative: str, counts: dict[str, int]) -> dict[str, Any]:
    return {"path": relative, **counts}


def _with_redaction_counts(report: dict[str, Any], counts: dict[str, int]) -> dict[str, Any]:
    report["redaction_counts"] = counts
    return report


def _take_redaction_counts(report: dict[str, Any]) -> dict[str, int]:
    found = report.pop("redaction_counts", {})
    return found if isinstance(found, dict) else {}


def _merge_redaction_counts(counts: dict[str, int], found: dict[str, int]) -> None:
    for kind, count in found.items():
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            continue
        counts[kind] = counts.get(kind, 0) + count


def _add_redaction_counts(counts: dict[str, int], screened: Any) -> None:
    found = getattr(screened, "redaction_counts", None) or {
        kind: 1 for kind in getattr(screened, "redactions", ())
    }
    if isinstance(found, dict):
        _merge_redaction_counts(counts, found)


def _done(
    timer: float,
    started: datetime,
    *,
    ok: bool,
    strategy: str,
    directory: str,
    project: str,
    items: list[dict[str, Any]],
    error: str,
    files: list[dict[str, Any]],
    profile: str = "",
    trigger: str = "",
    redaction_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    counts = {name: 0 for name in ("added", "updated", "skipped", "deleted", "rejected")}
    for item in items:
        action = str(item.get("action") or "")
        if action in counts:
            counts[action] += 1
    paths = {str(item.get("document_path") or "") for item in items}
    paths.discard("")
    finished = datetime.now(UTC)
    ingest_id = doc_ingest_history.record(
        rt.BACKUP_HISTORY_DB,
        started_at=started,
        finished_at=finished,
        ok=ok,
        strategy=strategy,
        doc_dir=directory,
        project=project,
        files=len(paths) or len(files),
        added=counts["added"],
        updated=counts["updated"],
        skipped=counts["skipped"],
        deleted=counts["deleted"],
        rejected=counts["rejected"],
        error=error,
        items=items,
        profile=profile,
        trigger=trigger,
    )
    payload: dict[str, Any] = {
        "ok": ok,
        "ingest_id": ingest_id,
        "strategy": strategy,
        "doc_dir": directory,
        "project": project or None,
        "files": files,
        **counts,
    }
    if redaction_counts:
        payload["redacted"] = True
        payload["redaction_counts"] = dict(sorted(redaction_counts.items()))
        payload["redactions"] = list(payload["redaction_counts"])
    if error:
        payload["error"] = error
    return rt._finish(payload, timer, "memory_ingest_documents")
