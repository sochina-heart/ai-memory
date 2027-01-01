"""Find same-scope near-duplicates already in the collection.

New writes already refuse a close neighbor. This pass is for points that
landed before that check, or on different layers (core, summary, fact) that
used to miss each other. It never deletes a point. A merge only writes
`supersedes` / `invalid_at` after a person picks which id to keep.

`candidate_pairs` is pure. `scan` is the Qdrant pass. Dry-run writes a report
and does not insert rows. The dashboard starts that pass on a background
thread so a full collection does not sit on the request. The schedules page
runs the same scan, writes the report, and stores new pairs. Auto-merge stays
off unless the operator turns it on, and even then only a contains pair whose
two sides are neither core nor protected is hidden.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from app import dedupe_candidates, policy, schedule_plan, scope_field

Neighbor = Callable[[str, Sequence[float], str], list[dict[str, Any]] | None]
_EXCERPT = 200
_PAGE = 64
_HARD_CAP = 20_000
_NEIGHBOR_LIMIT = 32

_LOCK = threading.Lock()
_BUSY = False
_THREAD: threading.Thread | None = None
_NEXT = 0.0
_LAST_PAIRS: list[dict[str, Any]] = []
_LAST: dict[str, Any] = {
    "running": False,
    "dry_run": True,
    "examined": 0,
    "failures": 0,
    "pairs": 0,
    "stored": 0,
    "report": "",
    "error": "",
    "truncated": False,
    "can_store": False,
    "project": "",
}


def candidate_pairs(
    points: Sequence[Mapping[str, Any]],
    neighbors: Neighbor,
) -> tuple[list[dict[str, Any]], int]:
    """Pair each point with close same-scope neighbors.

    `neighbors(user_id, vector, exclude_id)` returns match dicts or None when
    the read failed. A failure counts and does not invent a pair. Each unordered
    pair is emitted once. `left_id` sorts before `right_id`.
    """
    pairs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    failures = 0
    for point in points:
        point_id = str(point.get("id") or "")
        user_id = scope_field.payload_scope(point, default="")
        vector = point.get("vector")
        if not point_id or not user_id or not isinstance(vector, (list, tuple)) or not vector:
            continue
        matches = neighbors(user_id, vector, point_id)
        if matches is None:
            failures += 1
            continue
        for match in matches:
            other = str(match.get("id") or "")
            if not other or other == point_id:
                continue
            left, right = (point_id, other) if point_id < other else (other, point_id)
            key = (left, right)
            if key in seen:
                continue
            seen.add(key)
            left_side = _side(point, match, point_id, left)
            right_side = _side(point, match, point_id, right)
            keep, relation = _suggest(left, left_side, right, right_side)
            try:
                cosine = float(match.get("cosine"))
            except (TypeError, ValueError):
                continue
            pairs.append(
                {
                    "left_id": left,
                    "right_id": right,
                    "suggested_keep": keep,
                    "relation": relation,
                    "cosine": cosine,
                    "user_id": user_id,
                    "project": str(point.get("project") or match.get("project") or ""),
                    "left_excerpt": _excerpt(left_side["text"]),
                    "right_excerpt": _excerpt(right_side["text"]),
                    "left_layer": _layer_label(left_side),
                    "right_layer": _layer_label(right_side),
                    "left_core": left_side["core"],
                    "right_core": right_side["core"],
                    "left_protected": left_side["protected"],
                    "right_protected": right_side["protected"],
                }
            )
    return pairs, failures


def scan(*, project: str | None = None, limit: int | None = None) -> dict[str, Any]:
    """Scroll visible points and pair them inside their own scope.

    `limit` omitted or not positive walks the collection, up to 20000 points.
    A positive limit stops after that many visible points.
    """
    if rt.QDRANT_CLIENT is None or not hasattr(rt.memory, "vector_store"):
        return {"ok": False, "error": "dedupe scan requires Qdrant"}
    cap = _scan_cap(limit)
    allowed, scope_error = _scope_ids(project)
    if scope_error:
        return {"ok": False, "error": scope_error}
    examined: list[dict[str, Any]] = []
    offset: Any = None
    truncated = False
    while len(examined) < cap:
        try:
            points, offset = rt.QDRANT_CLIENT.scroll(
                collection_name=rt.COLLECTION,
                limit=_PAGE,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
        except Exception:
            rt.logger.warning("dedupe scan scroll failed", exc_info=True)
            return {"ok": False, "error": "dedupe scan failed"}
        if not points:
            break
        finished_page = True
        for index, point in enumerate(points):
            payload = point.payload or {}
            if rt._is_hidden(payload):
                continue
            user_id = scope_field.payload_scope(payload, default="")
            if allowed is not None and user_id not in allowed:
                continue
            vector = write._as_vector(getattr(point, "vector", None))
            text = rt._payload_text(payload)
            if vector is None or not text:
                continue
            core = policy.is_core(payload)
            examined.append(
                {
                    "id": str(point.id),
                    "user_id": user_id,
                    "project": str(payload.get("project") or ""),
                    "text": text,
                    "updated_at": str(payload.get("updated_at") or ""),
                    "vector": vector,
                    "core": core,
                    "protected": policy.is_protected(payload),
                    "source": str(payload.get("source") or ""),
                    "category": str(payload.get("category") or ""),
                    "slot": policy.core_slot_of(payload) if core else "",
                }
            )
            if len(examined) >= cap:
                finished_page = index == len(points) - 1
                break
        if len(examined) >= cap and (not finished_page or offset is not None):
            truncated = True
            break
        if offset is None:
            break

    def neighbors(
        user_id: str, vector: Sequence[float], exclude_id: str
    ) -> list[dict[str, Any]] | None:
        return write.near_matches([user_id], vector, exclude_id=exclude_id, limit=_NEIGHBOR_LIMIT)

    pairs, failures = candidate_pairs(examined, neighbors)
    return {
        "ok": True,
        "examined": len(examined),
        "failures": failures,
        "pairs": pairs,
        "truncated": truncated,
    }


def run(
    *,
    project: str | None = None,
    limit: int | None = None,
    write_rows: bool = False,
    directory: Path | None = None,
) -> dict[str, Any]:
    """Scan, write a report, and insert pending rows only when `write_rows` is set."""
    found = scan(project=project, limit=limit)
    if not found.get("ok"):
        return found
    pairs = list(found["pairs"])
    report = write_report(
        pairs,
        {
            "examined": found["examined"],
            "failures": found["failures"],
            "dry_run": not write_rows,
            "project": project or "",
            "truncated": bool(found.get("truncated")),
        },
        directory if directory is not None else report_dir(),
    )
    stored = 0
    if write_rows and pairs:
        stored = dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, pairs)
    result = {
        "ok": True,
        "dry_run": not write_rows,
        "examined": found["examined"],
        "failures": found["failures"],
        "pairs": len(pairs),
        "stored": stored,
        "report": str(report) if report is not None else "",
        "truncated": bool(found.get("truncated")),
    }
    _remember(result, pairs, can_store=not write_rows and bool(pairs))
    return result


def snapshot() -> dict[str, Any]:
    """Last scan on this process. The candidate table is separate."""
    with _LOCK:
        return dict(_LAST)


def start(
    *,
    project: str | None = None,
    limit: int | None = None,
    write_rows: bool = False,
) -> dict[str, Any]:
    """Start one scan on a background thread. The caller does not wait for it."""
    global _BUSY, _THREAD
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "dedupe scan requires Qdrant"}
    with _LOCK:
        if _BUSY:
            return {"ok": False, "error": "扫描进行中"}
        _BUSY = True
        _LAST.update(
            {
                "running": True,
                "dry_run": not write_rows,
                "error": "",
                "project": project or "",
            }
        )
        thread = threading.Thread(
            target=_worker,
            args=(project, limit, write_rows),
            name="ai-memory-dedupe",
            daemon=True,
        )
        _THREAD = thread
        try:
            thread.start()
        except Exception:
            _BUSY = False
            _LAST["running"] = False
            raise
    return {"ok": True, "scan": snapshot()}


def store_last() -> dict[str, Any]:
    """Insert the last dry-run pairs. Does not hide or delete a memory."""
    with _LOCK:
        if _BUSY:
            return {"ok": False, "error": "扫描进行中"}
        if not _LAST.get("can_store"):
            return {"ok": False, "error": "先做一次只出报告的扫描"}
        pairs = list(_LAST_PAIRS)
    stored = dedupe_candidates.upsert(rt.BACKUP_HISTORY_DB, pairs) if pairs else 0
    with _LOCK:
        _LAST["stored"] = stored
        _LAST["can_store"] = False
        _LAST["dry_run"] = False
        view = dict(_LAST)
    return {"ok": True, "stored": stored, "pairs": len(pairs), "scan": view}


def merge(candidate_id: int, keep_id: str) -> dict[str, Any]:
    """Hide the other id behind `keep_id`. The dropped point is not deleted.

    A protected or core point cannot be the one that disappears. The keeper's
    existing `supersedes` link is left in place when it already has one.
    """
    row = dedupe_candidates.get(rt.BACKUP_HISTORY_DB, candidate_id)
    if row is None:
        return {"ok": False, "error": "candidate was not found"}
    if row["status"] != "pending":
        return {"ok": False, "error": "candidate is not pending"}
    keep = (keep_id or "").strip()
    if keep not in {row["left_id"], row["right_id"]}:
        return {"ok": False, "error": "keep_id is not in this pair"}
    drop = row["right_id"] if keep == row["left_id"] else row["left_id"]
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "merge requires Qdrant"}
    loaded = rt._load_points([keep, drop])
    keep_point = loaded.get(keep)
    drop_point = loaded.get(drop)
    if keep_point is None or drop_point is None:
        return {"ok": False, "error": "one side of the pair is missing"}
    drop_payload = drop_point.payload or {}
    keep_payload = keep_point.payload or {}
    if rt._is_hidden(drop_payload):
        if str(drop_payload.get("superseded_by") or "") != keep:
            return {"ok": False, "error": "memory is already superseded"}
        invalid_at = str(drop_payload.get("invalid_at") or "")
        if not dedupe_candidates.set_status(rt.BACKUP_HISTORY_DB, candidate_id, "merged"):
            return {"ok": False, "error": "candidate was not updated"}
        return _merged(candidate_id, keep, drop, invalid_at)
    if policy.is_protected(drop_payload):
        return {"ok": False, "error": "protected memory cannot be superseded"}
    if policy.is_core(drop_payload):
        return {"ok": False, "error": "core memory cannot be superseded here"}
    acquired = rt._acquire_write_lock("dedupe_merge")
    if not acquired:
        return {"ok": False, "error": "memory store is busy, retry shortly"}
    try:
        if not policy.link_id(keep_payload.get("supersedes")):
            rt.QDRANT_CLIENT.set_payload(
                collection_name=rt.COLLECTION,
                payload={"supersedes": drop},
                points=[keep],
                wait=True,
            )
        _new_id, _old_id, invalid_at = write._hide_superseded(drop, keep, None)
        rt.HYBRID_CACHE.remove(drop)
    except Exception:
        rt.logger.exception("dedupe merge failed")
        return {"ok": False, "error": "merge failed"}
    finally:
        rt.WRITE_LOCK.release()
    try:
        rt.GRAPH.supersede(new_id=keep, old_id=drop, invalid_at=invalid_at)
    except Exception:
        rt.logger.debug("dedupe graph supersede failed", exc_info=True)
    if not dedupe_candidates.set_status(rt.BACKUP_HISTORY_DB, candidate_id, "merged"):
        return {
            "ok": False,
            "error": "pair was hidden but the candidate row was not updated",
            "keep_id": keep,
            "drop_id": drop,
            "invalid_at": invalid_at,
        }
    return _merged(candidate_id, keep, drop, invalid_at)


def _merged(candidate_id: int, keep: str, drop: str, invalid_at: str) -> dict[str, Any]:
    return {
        "ok": True,
        "id": candidate_id,
        "keep_id": keep,
        "drop_id": drop,
        "invalid_at": invalid_at,
    }


def auto_merge_keep(row: Mapping[str, Any]) -> str | None:
    """Keeper id when this pending pair is safe to hide without a person.

    Only a live contains pair qualifies, and neither side may be a core slot
    or a protected memory. Near paraphrases stay pending. The returned id is
    the longer text, which must also be `suggested_keep`.
    """
    if str(row.get("status") or "") != "pending":
        return None
    if str(row.get("relation") or "") != "contains":
        return None
    left = str(row.get("left_id") or "")
    right = str(row.get("right_id") or "")
    keep = str(row.get("suggested_keep") or "")
    if not left or not right or keep not in {left, right}:
        return None
    loaded = rt._load_points([left, right])
    left_point = loaded.get(left)
    right_point = loaded.get(right)
    if left_point is None or right_point is None:
        return None
    left_payload = left_point.payload or {}
    right_payload = right_point.payload or {}
    if rt._is_hidden(left_payload) or rt._is_hidden(right_payload):
        return None
    if policy.is_core(left_payload) or policy.is_core(right_payload):
        return None
    if policy.is_protected(left_payload) or policy.is_protected(right_payload):
        return None
    left_text = rt._payload_text(left_payload)
    right_text = rt._payload_text(right_payload)
    drop = right if keep == left else left
    keep_text = left_text if keep == left else right_text
    drop_text = right_text if drop == right else left_text
    if not write._extends(keep_text, drop_text):
        return None
    return keep


def auto_merge_pending() -> dict[str, int]:
    """Hide the drop side of every eligible pending contains pair.

    Near pairs, core slots, and protected memories stay pending. A merge
    failure leaves that row pending and counts as failed.
    """
    merged = 0
    skipped = 0
    failed = 0
    for row in dedupe_candidates.pending(rt.BACKUP_HISTORY_DB):
        keep = auto_merge_keep(row)
        if keep is None:
            skipped += 1
            continue
        raw_id = row.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int):
            skipped += 1
            continue
        result = merge(raw_id, keep)
        if result.get("ok"):
            merged += 1
        else:
            failed += 1
    return {"merged": merged, "skipped": skipped, "failed": failed}


def scanning() -> bool:
    """True while this process is already scanning the collection."""
    with _LOCK:
        return _BUSY


def _claim_scan() -> str:
    """Take the scan slot. Empty string means this caller owns it."""
    global _BUSY
    if rt.QDRANT_CLIENT is None:
        return "dedupe scan requires Qdrant"
    with _LOCK:
        if _BUSY:
            return "扫描进行中"
        _BUSY = True
        _LAST.update({"running": True, "error": "", "project": ""})
    return ""


def _release_scan() -> None:
    global _BUSY
    with _LOCK:
        _BUSY = False
        _LAST["running"] = False


def _scheduled_body() -> dict[str, Any]:
    """Scan, store pairs, and auto-merge when that switch is on. Caller holds the slot."""
    try:
        result = run(write_rows=True)
        if not result.get("ok"):
            return result
        merged = 0
        skipped = 0
        failed = 0
        if rt.DEDUPE_AUTO_MERGE:
            applied = auto_merge_pending()
            merged = applied["merged"]
            skipped = applied["skipped"]
            failed = applied["failed"]
        result = {
            **result,
            "merged": merged,
            "skipped": skipped,
            "failed": failed,
            "auto_merge": bool(rt.DEDUPE_AUTO_MERGE),
        }
        if failed:
            result["ok"] = False
            result["error"] = "部分自动合并失败"
        return result
    except Exception:
        rt.logger.exception("scheduled dedupe scan failed")
        return {"ok": False, "error": "dedupe scan failed"}


def pass_outcome(result: Mapping[str, Any]) -> tuple[bool, str, dict[str, Any] | None]:
    """One schedule sentence for a finished stock scan."""
    if not result.get("ok") and not result.get("examined"):
        return False, str(result.get("error") or "存量近重扫描失败"), None
    text = (
        f"扫描 {result.get('examined') or 0} 条，失败 {result.get('failures') or 0} 次，"
        f"候选 {result.get('pairs') or 0} 对，写入 {result.get('stored') or 0}"
    )
    if result.get("truncated"):
        text += "，未扫完整库"
    if result.get("auto_merge"):
        text += f"，自动合并 {result.get('merged') or 0}"
        failed = int(result.get("failed") or 0)
        if failed:
            text += f"，失败 {failed}"
    stats = {
        "examined": result.get("examined"),
        "failures": result.get("failures"),
        "pairs": result.get("pairs"),
        "stored": result.get("stored"),
        "merged": result.get("merged"),
        "skipped": result.get("skipped"),
        "failed": result.get("failed"),
        "truncated": result.get("truncated"),
        "auto_merge": result.get("auto_merge"),
        "report": result.get("report"),
    }
    return bool(result.get("ok")), text, stats


def scheduled_pass() -> dict[str, Any]:
    """Scan the collection, write a report, and store new candidate pairs.

    Auto-merge runs only when `AI_MEMORY_DEDUPE_AUTO_MERGE` is on. A scan
    already running on this process is left alone.
    """
    error = _claim_scan()
    if error:
        return {"ok": False, "error": error}
    try:
        return _scheduled_body()
    finally:
        _release_scan()


def start_scheduled() -> dict[str, Any]:
    """Start the stock scan on a background thread. The button does not wait."""
    global _THREAD
    error = _claim_scan()
    if error:
        return {"ok": False, "error": error}
    thread = threading.Thread(
        target=_scheduled_worker,
        name="ai-memory-dedupe-schedule",
        daemon=True,
    )
    with _LOCK:
        _THREAD = thread
    try:
        thread.start()
    except Exception:
        _release_scan()
        raise
    return {"ok": True, "text": "扫描已开始"}


def _scheduled_worker() -> None:
    from app import schedule_state

    try:
        result = _scheduled_body()
        ok, text, stats = pass_outcome(result)
        schedule_state.record("dedupe_scan", text, ok=ok, stats=stats)
    except Exception:
        rt.logger.warning("manual dedupe scan failed", exc_info=True)
        schedule_state.record("dedupe_scan", "手动运行失败", ok=False)
    finally:
        _release_scan()


def maybe_due() -> None:
    """Run one scheduled scan after the configured interval. The first tick arms."""
    global _NEXT
    if not rt.DEDUPE_SCAN:
        return
    now = time.monotonic()
    wait = schedule_plan.wait_seconds("dedupe_scan", rt.DEDUPE_SCAN_INTERVAL)
    if _NEXT <= 0:
        _NEXT = now + wait
        return
    sooner = now + wait
    if sooner < _NEXT:
        _NEXT = sooner
    if now < _NEXT:
        return
    if scanning():
        return
    _NEXT = now + wait
    from app import scheduler

    try:
        scheduler.invoke("dedupe_scan", manual=False)
    except Exception:
        rt.logger.exception("dedupe scan pass failed")


def dismiss(candidate_id: int) -> dict[str, Any]:
    """Leave both memories as they are and close the candidate."""
    row = dedupe_candidates.get(rt.BACKUP_HISTORY_DB, candidate_id)
    if row is None:
        return {"ok": False, "error": "candidate was not found"}
    if row["status"] != "pending":
        return {"ok": False, "error": "candidate is not pending"}
    if not dedupe_candidates.set_status(rt.BACKUP_HISTORY_DB, candidate_id, "dismissed"):
        return {"ok": False, "error": "candidate was not updated"}
    return {"ok": True, "id": candidate_id, "status": "dismissed"}


def report_dir() -> Path:
    return rt.BACKUP_HISTORY_DB.parent / "dedupe"


def write_report(
    pairs: Sequence[Mapping[str, Any]], meta: Mapping[str, Any], directory: Path
) -> Path | None:
    """Write json and markdown next to each other. Excerpts are local only."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        payload = {"meta": dict(meta), "pairs": [dict(pair) for pair in pairs]}
        json_path = directory / f"dedupe-{stamp}.json"
        md_path = directory / f"dedupe-{stamp}.md"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(_markdown(pairs, meta), encoding="utf-8")
    except OSError:
        rt.logger.warning("dedupe report write failed", exc_info=True)
        return None
    return md_path


def _worker(project: str | None, limit: int | None, write_rows: bool) -> None:
    global _BUSY
    try:
        result = run(project=project, limit=limit, write_rows=write_rows)
        if not result.get("ok"):
            with _LOCK:
                _LAST["running"] = False
                _LAST["error"] = str(result.get("error") or "scan failed")
                _LAST["can_store"] = False
    except Exception:
        rt.logger.exception("dedupe scan failed")
        with _LOCK:
            _LAST["running"] = False
            _LAST["error"] = "dedupe scan failed"
            _LAST["can_store"] = False
    finally:
        with _LOCK:
            _BUSY = False
            _LAST["running"] = False


def _remember(
    result: Mapping[str, Any], pairs: Sequence[Mapping[str, Any]], *, can_store: bool
) -> None:
    global _LAST_PAIRS
    with _LOCK:
        _LAST_PAIRS = [dict(pair) for pair in pairs] if can_store else []
        _LAST.update(
            {
                "running": False,
                "dry_run": bool(result.get("dry_run")),
                "examined": int(result.get("examined") or 0),
                "failures": int(result.get("failures") or 0),
                "pairs": int(result.get("pairs") or 0),
                "stored": int(result.get("stored") or 0),
                "report": str(result.get("report") or ""),
                "error": "",
                "truncated": bool(result.get("truncated")),
                "can_store": can_store,
            }
        )


def _scan_cap(limit: int | None) -> int:
    if limit is None:
        return _HARD_CAP
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return _HARD_CAP
    if value <= 0:
        return _HARD_CAP
    return max(1, min(value, _HARD_CAP))


def _scope_ids(project: str | None) -> tuple[set[str] | None, str | None]:
    if project is None or not str(project).strip():
        return None, None
    scopes, _ref, error = rt._read_scopes(project, include_global=False)
    if error:
        return None, error
    return {user_id for user_id, _scope in scopes}, None


def _side(
    point: Mapping[str, Any],
    match: Mapping[str, Any],
    point_id: str,
    wanted: str,
) -> dict[str, Any]:
    source = point if wanted == point_id else match
    text_key = "text" if wanted == point_id else "memory"
    core = bool(source.get("core"))
    return {
        "text": str(source.get(text_key) or source.get("text") or source.get("memory") or ""),
        "updated_at": str(source.get("updated_at") or ""),
        "core": core,
        "protected": bool(source.get("protected")),
        "source": str(source.get("source") or ""),
        "category": str(source.get("category") or ""),
        "slot": str(source.get("slot") or ("who" if core else "")),
    }


def _suggest(
    left: str,
    left_side: Mapping[str, Any],
    right: str,
    right_side: Mapping[str, Any],
) -> tuple[str, str]:
    left_text = str(left_side.get("text") or "")
    right_text = str(right_side.get("text") or "")
    relation = (
        "contains"
        if write._extends(left_text, right_text) or write._extends(right_text, left_text)
        else "near"
    )
    if left_side.get("core") and not right_side.get("core"):
        return left, relation
    if right_side.get("core") and not left_side.get("core"):
        return right, relation
    if left_side.get("protected") and not right_side.get("protected"):
        return left, relation
    if right_side.get("protected") and not left_side.get("protected"):
        return right, relation
    if write._extends(left_text, right_text):
        return left, "contains"
    if write._extends(right_text, left_text):
        return right, "contains"
    if str(right_side.get("updated_at") or "") > str(left_side.get("updated_at") or ""):
        return right, "near"
    return left, "near"


def _layer_label(side: Mapping[str, Any]) -> str:
    if side.get("core"):
        slot = str(side.get("slot") or "who")
        return f"核心/{slot}"
    source = str(side.get("source") or "")
    category = str(side.get("category") or "")
    if source == policy.SUMMARY_LAYER_SOURCE or category == "summary":
        return "日终摘要"
    if source == policy.FACT_LAYER_SOURCE:
        return "蒸馏事实"
    if source == "document":
        return "文档"
    if source == policy.TOPIC_CARD_SOURCE:
        return "主题卡"
    return category or source or "记忆"


def _excerpt(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= _EXCERPT:
        return flat
    return flat[:_EXCERPT]


def _markdown(pairs: Sequence[Mapping[str, Any]], meta: Mapping[str, Any]) -> str:
    lines = [
        "# 近重候选",
        "",
        (
            f"- 扫描 {meta.get('examined', 0)} 条，失败 {meta.get('failures', 0)} 次，"
            f"候选 {len(pairs)} 对"
        ),
        f"- {'只出报告' if meta.get('dry_run') else '已写入候选表'}",
    ]
    if meta.get("truncated"):
        lines.append("- 这次没有扫完整库，加大上限后再扫一次")
    lines.append("")
    for pair in pairs:
        lines.append(
            f"- `{pair.get('suggested_keep')}` 建议保留 "
            f"({pair.get('relation')}, cosine {float(pair.get('cosine') or 0):.3f})"
        )
        lines.append(
            f"  - {pair.get('left_id')} [{pair.get('left_layer') or '记忆'}]: "
            f"{pair.get('left_excerpt')}"
        )
        lines.append(
            f"  - {pair.get('right_id')} [{pair.get('right_layer') or '记忆'}]: "
            f"{pair.get('right_excerpt')}"
        )
    if not pairs:
        lines.append("没有候选。")
    lines.append("")
    return "\n".join(lines)
