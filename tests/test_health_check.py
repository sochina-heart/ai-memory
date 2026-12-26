"""服务健康检查定时任务：手动/周期执行、持久化结果和查询接口。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_background,
    dashboard,
    health_check,
    schedule_plan,
    schedule_state,
    scheduler,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog


def _payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": True,
        "available": True,
        "missing": [],
        "collection": "ai-memory-v5",
        "embed_model": "qwen3-embedding-0.6b",
        "qdrant_points": 2727,
        "qdrant_indexed": 0,
        "elapsed_ms": 12.3,
    }
    base.update(overrides)
    return base


def test_health_check_job_records_full_payload_and_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _payload()
    monkeypatch.setattr(ai_memory_background, "memory_health", lambda: payload)
    monkeypatch.setattr(rt, "HEALTH_CHECK_INTERVAL", 7200)

    outcome = scheduler.invoke("health_check", manual=True)

    assert outcome.ok is True
    assert outcome.text == "服务正常 · 2727 点"
    assert outcome.stats == payload
    assert outcome.wait == 7200.0
    runs = schedule_state.snapshot()["health_check"]
    assert runs[0]["ok"] is True
    assert runs[0]["text"] == "服务正常 · 2727 点"
    assert runs[0]["stats"] == payload


def test_health_check_job_reports_missing_config_as_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _payload(available=False, missing=["llm"])
    monkeypatch.setattr(ai_memory_background, "memory_health", lambda: payload)

    result = scheduler.run_now("health_check")

    assert result["ok"] is False
    assert result["text"] == "缺少配置：llm"
    runs = schedule_state.snapshot()["health_check"]
    assert runs[0]["ok"] is False
    assert runs[0]["stats"]["missing"] == ["llm"]


def test_health_check_job_reports_memory_health_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"ok": False, "error": "internal error; see service logs"}
    monkeypatch.setattr(ai_memory_background, "memory_health", lambda: payload)

    result = scheduler.run_now("health_check")

    assert result == {
        "ok": False,
        "text": "健康检查失败：internal error; see service logs",
    }


def test_health_check_maybe_due_waits_first_then_runs_and_respects_shorter_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 0.0}
    monkeypatch.setattr(
        health_check,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], perf_counter=time.perf_counter),
    )
    monkeypatch.setattr(health_check, "_next", 0.0)
    monkeypatch.setattr(rt, "HEALTH_CHECK_INTERVAL", 3600)
    calls: list[tuple[str, bool]] = []

    def fake_invoke(key: str, *, manual: bool) -> scheduler.Outcome:
        calls.append((key, manual))
        return scheduler.Outcome(text="服务正常 · 2727 点")

    monkeypatch.setattr(scheduler, "invoke", fake_invoke)
    stagger = schedule_plan.stagger_seconds("health_check")
    health_check.maybe_due()
    assert calls == []
    assert health_check._next == 3600.0 + stagger

    clock["now"] = 3599.0 + stagger
    health_check.maybe_due()
    assert calls == []

    clock["now"] = 3600.0 + stagger
    health_check.maybe_due()
    assert calls == [("health_check", False)]
    assert health_check._next == 7200.0 + 2 * stagger

    monkeypatch.setattr(rt, "HEALTH_CHECK_INTERVAL", 600)
    clock["now"] = 3700.0 + stagger
    health_check.maybe_due()
    assert calls == [("health_check", False)]
    assert health_check._next == 3700.0 + stagger + 600 + stagger

    clock["now"] = health_check._next
    health_check.maybe_due()
    assert calls == [("health_check", False), ("health_check", False)]
    assert health_check._next == clock["now"] + 600.0 + stagger


def _request(
    method: str, path: str, *, tmp_path: Any, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    return dashboard.handle(method, path, {}, body, journal=ActivityLog(tmp_path, enabled=False))


def test_health_check_result_endpoint_returns_latest_and_manual_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    payload = _payload()
    monkeypatch.setattr(ai_memory_background, "memory_health", lambda: payload)
    assert dashboard.methods_for("/dashboard/health-check") == "GET, POST, OPTIONS"

    status, empty = _request("GET", "/dashboard/health-check", tmp_path=tmp_path)
    assert status == 200
    assert empty["ok"] is True
    assert empty["latest"] is None
    assert empty["history"] == []
    assert empty["interval"] == rt.HEALTH_CHECK_INTERVAL

    status, ran = _request(
        "POST",
        "/dashboard/health-check",
        tmp_path=tmp_path,
        body={"action": "run"},
    )
    assert status == 200 and ran["ok"] is True
    assert ran["ran"] == {"key": "health_check", "ok": True, "text": "服务正常 · 2727 点"}
    assert ran["latest"]["ok"] is True
    assert ran["latest"]["stats"] == payload

    status, read = _request("GET", "/dashboard/health-check", tmp_path=tmp_path)
    assert status == 200
    assert read["latest"] == ran["latest"]
    assert len(read["history"]) == 1

    status, bad = _request(
        "POST",
        "/dashboard/health-check",
        tmp_path=tmp_path,
        body={"action": "other"},
    )
    assert status == 400 and bad["ok"] is False


def test_health_check_result_endpoint_reports_a_failed_manual_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    payload = _payload(available=False, missing=["embedding"])
    monkeypatch.setattr(ai_memory_background, "memory_health", lambda: payload)

    status, result = _request(
        "POST", "/dashboard/health-check", tmp_path=tmp_path, body={"action": "run"}
    )

    assert status == 200
    assert result["ok"] is False
    assert result["error"] == "缺少配置：embedding"
    assert result["latest"]["ok"] is False
    assert result["latest"]["stats"]["missing"] == ["embedding"]
