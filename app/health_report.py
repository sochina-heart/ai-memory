"""Advisory inspection of stored memories. The scan never deletes or rewrites."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, graphiti_memory, policy, schedule_plan, scope_field

_KINDS = (
    "cold",
    "expired",
    "global_without_project",
    "secret_without_ref",
    "orphan_fact",
)
_ADVICE = {
    "cold": "长期未命中，仍保留。需要时再人工决定是否删除。",
    "expired": "已过期，检索默认看不到。不会自动删除。",
    "global_without_project": "全局记忆，没有 project。这是建议，不是错误。",
    "secret_without_ref": "正文像凭证，或脱敏后没有 secret_ref。",
    "orphan_fact": "蒸馏事实没有 episode_id，缺少出处。",
}
_CAP = 40
_next = 0.0


def _interval() -> float:
    """Seconds from the runtime switch the schedules page saves."""
    return float(rt.HEALTH_REPORT_INTERVAL)


def _scope(payload: dict[str, Any]) -> str:
    return rt._scope_of(payload)


def _secret_gap(payload: dict[str, Any]) -> bool:
    if str(payload.get("secret_ref") or "").strip():
        return False
    if payload.get("pointer_missing") is True:
        return True
    text = rt._payload_text(payload)
    return bool(text) and policy.contains_secret(text)


def _kind(payload: dict[str, Any]) -> list[str]:
    found: list[str] = []
    if policy.is_cold(payload):
        found.append("cold")
    if policy.is_expired(payload):
        found.append("expired")
    user_id = scope_field.payload_scope(payload)
    project = payload.get("project")
    if user_id == "global" and not (isinstance(project, str) and project.strip()):
        found.append("global_without_project")
    if _secret_gap(payload):
        found.append("secret_without_ref")
    episode = payload.get("episode_id")
    if policy.is_fact_layer(payload) and not (isinstance(episode, str) and episode.strip()):
        found.append("orphan_fact")
    return found


def _item(point_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    project = payload.get("project")
    category = payload.get("category")
    return {
        "id": point_id,
        "kind": kind,
        "reason": _ADVICE[kind],
        "scope": _scope(payload),
        "project": project.strip() if isinstance(project, str) else "",
        "category": category.strip() if isinstance(category, str) else "",
    }


def _active_visible(payload: dict[str, Any], point_id: str) -> bool:
    """Same gate as default memory_list: hide superseded, expired, cold, private, staged."""
    return not rt._skip_for_retrieval(payload, memory_id=point_id or None)


def build() -> dict[str, Any]:
    """Count and list suggestions. Item text is never copied into the report."""
    counts = {kind: 0 for kind in _KINDS}
    active_counts = {kind: 0 for kind in _KINDS}
    history_counts = {kind: 0 for kind in _KINDS}
    items: list[dict[str, Any]] = []
    kept = {kind: 0 for kind in _KINDS}
    if rt.QDRANT_CLIENT is not None:
        for point in rt._scroll_collection():
            point_id = str(point.id or "")
            payload = dict(point.payload or {})
            active = _active_visible(payload, point_id)
            for kind in _kind(payload):
                counts[kind] += 1
                if active:
                    active_counts[kind] += 1
                else:
                    history_counts[kind] += 1
                if point_id and kept[kind] < _CAP:
                    items.append(_item(point_id, kind, payload))
                    kept[kind] += 1
    orphans: dict[str, Any] = {"enabled": False}
    try:
        if graphiti_memory.enabled():
            orphans = {"enabled": True, "count": len(set(graphiti_memory.episode_names()))}
    except Exception:
        orphans = {"enabled": True, "error": "graph read failed"}
    try:
        from app import conflict_review

        conflicts = conflict_review.health_summary()
    except Exception:
        rt.logger.warning("conflict summary read failed", exc_info=True)
        conflicts = {"enabled": False, "counts": {}, "items": []}
    try:
        from app import onnx_status, small_llm

        onnx = onnx_status.health_payload()
        small = small_llm.status()
    except Exception:
        rt.logger.warning("onnx/small llm status read failed", exc_info=True)
        onnx = {"enabled": False}
        small = {"enabled": False}
    try:
        from app import eval_regression

        eval_guard = eval_regression.summary()
    except Exception:
        rt.logger.warning("eval guard summary read failed", exc_info=True)
        eval_guard = {"ok": False, "issue_count": 0, "issues": [], "kinds": {}}
    return {
        "ok": True,
        "advice_only": True,
        "generated_at": datetime.now(UTC).isoformat(),
        "counts": counts,
        "active_counts": active_counts,
        "history_counts": history_counts,
        "items": items,
        "graph_episodes": orphans,
        "conflicts": conflicts,
        "onnx": onnx,
        "small_llm": small,
        "eval_guard": eval_guard,
        "advice": dict(_ADVICE),
    }


def _store(report: dict[str, Any]) -> None:
    body = json.dumps(report, ensure_ascii=False, sort_keys=True)
    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        with connection:
            connection.execute(
                """
                INSERT INTO health_report (id, generated_at, body)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    generated_at = excluded.generated_at,
                    body = excluded.body
                """,
                (str(report.get("generated_at") or ""), body),
            )
    finally:
        connection.close()


def stored() -> dict[str, Any] | None:
    try:
        connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    except Exception:
        return None
    try:
        row = connection.execute("SELECT body FROM health_report WHERE id = 1").fetchone()
    except Exception:
        return None
    finally:
        connection.close()
    if row is None:
        return None
    raw = row["body"] if not isinstance(row, tuple) else row[0]
    try:
        document = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None


def memory_health_report(refresh: bool = False) -> dict[str, Any]:
    """Return the latest advisory report. refresh=true scans and replaces it."""
    started = time.perf_counter()
    try:
        if not refresh:
            previous = stored()
            if previous is not None:
                previous.setdefault("ok", True)
                return rt._finish(previous, started, "memory_health_report")
        report = build()
        try:
            _store(report)
        except Exception:
            rt.logger.warning("health report store failed", exc_info=True)
        return rt._finish(report, started, "memory_health_report")
    except Exception:
        return rt._internal_error(started, "memory_health_report")


def refresh_now() -> dict[str, Any]:
    """Scan and store immediately. The schedules page button uses this."""
    report = build()
    _store(report)
    return report


def maybe_refresh() -> None:
    """Run one scan after the saved interval. The first tick waits.

    A shorter interval saved on the page pulls the next pass forward. A longer
    one leaves the deadline already armed.
    """
    global _next
    now = time.monotonic()
    interval = schedule_plan.wait_seconds("health_report", _interval())
    if _next <= 0:
        _next = now + interval
        return
    sooner = now + interval
    if sooner < _next:
        _next = sooner
    if now < _next:
        return
    _next = now + interval
    try:
        report = refresh_now()
    except Exception:
        rt.logger.exception("health report failed")
        return
    from app import schedule_state

    counts = report.get("counts") or {}
    total = sum(value for value in counts.values() if isinstance(value, int))
    schedule_state.record("health_report", f"巡检 {total} 条", stats=counts)
