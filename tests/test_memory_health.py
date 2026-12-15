"""记忆健康看板：只返回计数，不返回记忆正文或点 id。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, graphiti_memory, memory_health
from app.activity import ActivityLog
from tests.fakes import Point


@pytest.fixture()
def board(monkeypatch: pytest.MonkeyPatch) -> None:
    """让 scan 走计数分支，而不是「客户端为空」分支。"""
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())


def test_counts_four_kinds_and_buckets_blank_reason_as_confidence(
    monkeypatch: pytest.MonkeyPatch, board: None
) -> None:
    points = [
        Point("p-never", {"last_accessed_at": None}),
        Point(
            "p-stage-named",
            {"last_accessed_at": "2026-12-01", "staging": True, "staging_reason": "light"},
        ),
        Point(
            "p-stage-blank",
            {"last_accessed_at": "2026-12-01", "staging": True, "staging_reason": "  "},
        ),
        Point("p-expired", {"last_accessed_at": "2026-12-01", "expiration_date": "2000-01-01"}),
        Point(
            "p-conflict",
            {
                "last_accessed_at": "2026-12-01",
                "superseded_by": "later-id",
                "workflow_review": "wrong",
            },
        ),
    ]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    result = memory_health.scan()

    assert result["never_accessed"] == 1
    assert result["staging"] == {"total": 2, "by_reason": {"light": 1, "confidence": 1}}
    assert result["expired"] == 1
    assert result["conflicts"] == 1


def test_response_has_no_memory_text_or_point_id(
    monkeypatch: pytest.MonkeyPatch, board: None
) -> None:
    points = [
        Point(
            "p-unique-id",
            {"last_accessed_at": None, "data": "UNIQUE_MEMORY_BODY_TEXT"},
        )
    ]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    encoded = json.dumps(memory_health.scan(), ensure_ascii=False)

    assert "UNIQUE_MEMORY_BODY_TEXT" not in encoded
    assert "p-unique-id" not in encoded


def test_orphans_only_when_graphiti_is_on(monkeypatch: pytest.MonkeyPatch, board: None) -> None:
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [Point("live-id", {})])
    monkeypatch.setattr(graphiti_memory, "enabled", lambda: False)
    assert memory_health.scan()["orphans"] == {"enabled": False}

    monkeypatch.setattr(graphiti_memory, "enabled", lambda: True)
    monkeypatch.setattr(graphiti_memory, "episode_names", lambda: ["live-id", "ghost-id"])
    assert memory_health.scan()["orphans"] == {"enabled": True, "count": 1}


def test_failed_scroll_returns_503_with_a_fixed_error(
    monkeypatch: pytest.MonkeyPatch, board: None, tmp_path: Any
) -> None:
    def failing() -> Any:
        raise RuntimeError("qdrant is down")

    monkeypatch.setattr(rt, "_scroll_collection", failing)

    status, payload = dashboard.handle(
        "GET",
        "/dashboard/memory-health",
        {},
        None,
        journal=ActivityLog(tmp_path, enabled=False),
    )

    assert (status, payload) == (503, {"ok": False, "error": "memory health scan failed"})


def test_methods_for_the_board() -> None:
    assert dashboard.methods_for("/dashboard/memory-health") == "GET, OPTIONS"
