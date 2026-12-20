"""Periodic memory_health monitor and its latest result.

The schedules page configures the interval; the maintenance loop arms and runs
the job, and the dashboard result endpoint reads the newest run log file.
"""

from __future__ import annotations

import time
from typing import Any

from app import ai_memory_runtime as rt
from app import schedule_plan

_JOB = "health_check"
_next = 0.0


def interval() -> float:
    return float(rt.HEALTH_CHECK_INTERVAL)


def run() -> tuple[bool, str, dict[str, Any]]:
    """Call memory_health and describe the pass. The full payload is the stats."""
    from app.ai_memory_background import memory_health

    result = memory_health()
    ok = result.get("ok") is True and result.get("available") is True
    if ok:
        points = result.get("qdrant_points")
        text = f"服务正常 · {points} 点" if isinstance(points, int) else "服务正常"
    else:
        error = str(result.get("error") or "").strip()
        missing = result.get("missing")
        if error:
            text = f"健康检查失败：{error}"
        elif isinstance(missing, list) and missing:
            text = "缺少配置：" + ",".join(str(item) for item in missing)
        else:
            text = "健康检查失败"
        rt.logger.warning("health check %s", text)
    return ok, text, result


def maybe_due() -> None:
    """Run one scheduled check after the configured interval. The first tick arms."""
    global _next
    now = time.monotonic()
    wait = schedule_plan.wait_seconds("health_check", interval())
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
        scheduler.invoke(_JOB, manual=False)
    except Exception:
        rt.logger.exception("health check pass failed")


def result(limit: int = 5) -> dict[str, Any]:
    """Latest recorded pass and recent history. This does not run a new check."""
    from app import schedule_state

    runs = schedule_state.snapshot(limit=limit).get(_JOB, [])
    return {
        "ok": True,
        "interval": rt.HEALTH_CHECK_INTERVAL,
        "latest": runs[0] if runs else None,
        "history": runs,
    }
