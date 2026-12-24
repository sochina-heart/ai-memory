"""Unified AI decision summary over the latest diagnostic reports.

The job is off by default. It reads each diagnostic task's latest report,
builds one review list, and auto-applies only low-impact items whose
confidence clears ``AI_MEMORY_AI_DECISION_CONFIDENCE``. High-impact writes
(clearing staging, invalidating, merging) stay on the list for a person.
Writes still go through each task's own ``decide()`` / ``review_api.decide``.
This job does not turn on any per-task auto-apply switch.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app import advisory_task, policy
from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt

_HIGH = "high"
_LOW = "low"


def directory() -> Path:
    return diag.directory("ai-decision")


def latest_path() -> Path:
    return directory() / "latest.json"


def reports() -> list[dict[str, Any]]:
    return _TASK.reports()


def running() -> bool:
    return _TASK.running()


def maybe_due() -> None:
    _TASK.maybe_due()


def start() -> dict[str, Any]:
    return _TASK.start()


def snapshot(report_name: str | None = None) -> dict[str, Any]:
    return _TASK.snapshot(report_name)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _blocked_ids(ids: list[str]) -> bool:
    wanted = [item for item in ids if item]
    if not wanted:
        return False
    if rt.QDRANT_CLIENT is None:
        try:
            rt._open_qdrant()
        except Exception:
            return True
    if rt.QDRANT_CLIENT is None:
        return True
    loaded = rt._load_points(wanted)
    for memory_id in wanted:
        point = loaded.get(memory_id)
        if point is None:
            return True
        payload = point.payload or {}
        if policy.is_core(payload) or policy.is_protected(payload) or policy.is_private(payload):
            return True
    return False


def _item(
    *,
    source: str,
    source_id: str,
    action: str,
    impact: str,
    confidence: float | None,
    reason: str,
    memory_ids: list[str],
    report: str,
) -> dict[str, Any]:
    return {
        "item_id": f"{source}:{source_id}",
        "source": source,
        "source_id": source_id,
        "action": action,
        "impact": impact,
        "confidence": confidence,
        "reason": reason,
        "memory_ids": memory_ids,
        "report": report,
        "applied": False,
        "held": True,
    }


def _collect_triage() -> list[dict[str, Any]]:
    from app import review_triage_job

    body = _read_json(review_triage_job.report_dir() / "latest.json")
    records = body.get("records")
    if not isinstance(records, list):
        return []
    report = str(review_triage_job.report_dir() / "latest.json")
    items: list[dict[str, Any]] = []
    for row in records:
        if not isinstance(row, dict):
            continue
        memory_id = str(row.get("memory_id") or "")
        bucket = str(row.get("bucket") or "")
        if not memory_id or bucket not in {"accept", "reject", "suggest", "hold"}:
            continue
        impact = _LOW if bucket == "reject" else _HIGH
        if bucket == "hold":
            impact = _HIGH
        items.append(
            _item(
                source="triage",
                source_id=memory_id,
                action=bucket,
                impact=impact,
                confidence=_as_float(row.get("confidence")),
                reason=str(row.get("reason") or ""),
                memory_ids=[memory_id],
                report=report,
            )
        )
    return items


def _suggestion_rows(body: Mapping[str, Any] | dict[str, Any]) -> list[dict[str, Any]]:
    raw = body.get("suggestions") if isinstance(body, Mapping) else None
    if isinstance(raw, list):
        return [row for row in raw if isinstance(row, dict)]
    if isinstance(raw, dict):
        return [row for row in raw.values() if isinstance(row, dict)]
    if isinstance(body, dict) and body and "suggestions" not in body:
        return [row for row in body.values() if isinstance(row, dict)]
    return []


def _store_or_latest(module_name: str, directory_name: str) -> dict[str, Any]:
    module = __import__(module_name, fromlist=["_read_suggestions"])
    reader = getattr(module, "_read_suggestions", None)
    if callable(reader):
        stored = reader()
        rows = _suggestion_rows(stored if isinstance(stored, dict) else {})
        if rows:
            return {"suggestions": rows}
    return diag.read_latest(directory_name)


def _collect_list(
    *,
    source: str,
    body: Mapping[str, Any],
    report: str,
    id_key: str,
    action_key: str,
    confidence_keys: tuple[str, ...],
    memory_keys: tuple[str, ...],
    high_actions: frozenset[str],
) -> list[dict[str, Any]]:
    raw = _suggestion_rows(body)
    if not raw:
        return []
    items: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        source_id = str(row.get(id_key) or row.get("suggestion_id") or "")
        if not source_id:
            continue
        action = str(row.get(action_key) or "review")
        confidence = None
        for key in confidence_keys:
            confidence = _as_float(row.get(key))
            if confidence is not None:
                break
        memory_ids = [str(row.get(key) or "") for key in memory_keys if row.get(key)]
        items.append(
            _item(
                source=source,
                source_id=source_id,
                action=action,
                impact=_HIGH if action in high_actions else _LOW,
                confidence=confidence,
                reason=str(row.get("reason") or ""),
                memory_ids=memory_ids,
                report=report,
            )
        )
    return items


def collect() -> list[dict[str, Any]]:
    """Read the latest diagnostic reports into one decision list."""
    from app import dedupe_review

    items = _collect_triage()
    items.extend(
        _collect_list(
            source="tag_suggest",
            body=_store_or_latest("app.tag_suggest", "tag-suggest"),
            report=str(diag.directory("tag-suggest") / "latest.json"),
            id_key="suggestion_id",
            action_key="action",
            confidence_keys=("confidence", "score"),
            memory_keys=("memory_id",),
            high_actions=frozenset(),
        )
    )
    items.extend(
        _collect_list(
            source="entity_align",
            body=_store_or_latest("app.entity_align", "entity-align"),
            report=str(diag.directory("entity-align") / "latest.json"),
            id_key="suggestion_id",
            action_key="action",
            confidence_keys=("score", "confidence"),
            memory_keys=(),
            high_actions=frozenset(),
        )
    )
    items.extend(
        _collect_list(
            source="cross_scope",
            body=_store_or_latest("app.cross_scope", "cross-scope"),
            report=str(diag.directory("cross-scope") / "latest.json"),
            id_key="suggestion_id",
            action_key="action",
            confidence_keys=("score", "confidence"),
            memory_keys=("source_id",),
            high_actions=frozenset(),
        )
    )
    items.extend(
        _collect_list(
            source="dedupe_review",
            body=_read_json(dedupe_review.latest_path()),
            report=str(dedupe_review.latest_path()),
            id_key="suggestion_id",
            action_key="action",
            confidence_keys=("cosine", "confidence"),
            memory_keys=("left_id", "right_id"),
            high_actions=frozenset({"merge"}),
        )
    )
    items.extend(
        _collect_list(
            source="conflict_review",
            body=diag.read_latest("conflicts"),
            report=str(diag.directory("conflicts") / "latest.json"),
            id_key="suggestion_id",
            action_key="action",
            confidence_keys=("score", "confidence"),
            memory_keys=("left_id", "right_id", "drop_id"),
            high_actions=frozenset({"supersede", "stale", "duplicate"}),
        )
    )
    return items


def _already_decided(item: Mapping[str, Any]) -> bool:
    source = str(item.get("source") or "")
    source_id = str(item.get("source_id") or "")
    if source == "triage":
        from app import review_queue

        row = review_queue.get(rt.BACKUP_HISTORY_DB, source_id)
        return row is not None and str(row.get("status") or "") != "pending"
    readers = {
        "tag_suggest": ("app.tag_suggest", "_read_decisions"),
        "entity_align": ("app.entity_align", "_read_decisions"),
        "cross_scope": ("app.cross_scope", "_read_decisions"),
        "dedupe_review": ("app.dedupe_review", "_read_decisions"),
        "conflict_review": ("app.conflict_review", "_read_decisions"),
    }
    spec = readers.get(source)
    if spec is None:
        return False
    module_name, attr = spec
    module = __import__(module_name, fromlist=[attr])
    decisions = getattr(module, attr)()
    return source_id in decisions


def _apply_one(item: dict[str, Any]) -> tuple[bool, str]:
    source = str(item.get("source") or "")
    source_id = str(item.get("source_id") or "")
    action = str(item.get("action") or "")
    if source == "triage":
        if action != "reject":
            return False, "high_impact"
        from app import review_api

        code, body = review_api.decide({"memory_id": source_id, "decision": "reject"})
        if code == 200 and body.get("ok"):
            return True, ""
        return False, str(body.get("error") or "decide failed")
    decide_map = {
        "tag_suggest": ("app.tag_suggest", "accepted"),
        "entity_align": ("app.entity_align", "accepted"),
        "cross_scope": ("app.cross_scope", "accepted"),
    }
    spec = decide_map.get(source)
    if spec is None:
        return False, "high_impact"
    module_name, verdict = spec
    module = __import__(module_name, fromlist=["decide"])
    result = module.decide(source_id, verdict)
    if result.get("ok") and result.get("applied"):
        return True, ""
    return False, str(result.get("error") or "decide failed")


def run(*, llm: Any | None = None) -> dict[str, Any]:
    """Collect latest reports, apply low-impact high-confidence items, write the list."""
    del llm  # Source reports already carry the model verdicts; this pass does not re-ask.
    started = advisory_task.now_text()
    threshold = float(getattr(rt, "AI_DECISION_CONFIDENCE", 0.8))
    limit = int(getattr(rt, "AI_DECISION_LIMIT", 30))
    items = collect()
    applied = 0
    failed = 0
    held = 0
    considered = 0
    for item in items:
        if _already_decided(item):
            item["held"] = False
            item["applied"] = True
            continue
        if considered >= limit:
            item["held"] = True
            held += 1
            continue
        confidence = item.get("confidence")
        low = item.get("impact") == _LOW
        ready = (
            low
            and isinstance(confidence, (int, float))
            and float(confidence) >= threshold
            and not _blocked_ids([str(value) for value in item.get("memory_ids") or []])
        )
        if not ready:
            item["held"] = True
            held += 1
            continue
        considered += 1
        ok, error = _apply_one(item)
        if ok:
            item["applied"] = True
            item["held"] = False
            applied += 1
        else:
            item["held"] = True
            item["error"] = error
            failed += 1
            held += 1
    report = {
        "meta": {
            "ran_at": started,
            "items": len(items),
            "applied": applied,
            "failed": failed,
            "held": held,
            "threshold": threshold,
            "limit": limit,
            "model": str(getattr(rt, "LLM_MODEL", "") or ""),
            "prompt_version": "ai-decision-v1",
        },
        "items": items,
        "failures": [
            {"item_id": item.get("item_id"), "error": item.get("error")}
            for item in items
            if item.get("error")
        ],
    }
    path = _TASK.write_report(report)
    rt.logger.info(
        "ai decision done items=%s applied=%s held=%s failed=%s threshold=%s",
        len(items),
        applied,
        held,
        failed,
        threshold,
    )
    return {
        "ok": True,
        "report": str(path) if path is not None else "",
        "meta": report["meta"],
        "items": items,
        "failures": report["failures"],
    }


def _record_result(result: dict[str, Any]) -> None:
    from app import schedule_state

    if result.get("ok"):
        meta = result.get("meta") or {}
        text = (
            f"汇总 {int(meta.get('items') or 0)} 条"
            f" · 自动 {int(meta.get('applied') or 0)}"
            f" · 待复核 {int(meta.get('held') or 0)}"
        )
        schedule_state.record("ai_decision", text, ok=True, stats=meta)
        return
    schedule_state.record(
        "ai_decision",
        str(result.get("error") or "AI 决策汇总失败"),
        ok=False,
    )


_TASK = advisory_task.AdvisoryTask(
    job="ai_decision",
    directory_name="ai-decision",
    report_prefix="ai-decision",
    flag_attr="AI_DECISION",
    interval_attr="AI_DECISION_INTERVAL",
    limit_attr="AI_DECISION_LIMIT",
    run_fn=run,
    record_fn=_record_result,
    failure_text="AI 决策汇总失败",
    started_text="AI 决策汇总已开始",
    busy_text="AI 决策汇总进行中",
    items_key="items",
    failures_key="failures",
    needs_qdrant=False,
)
