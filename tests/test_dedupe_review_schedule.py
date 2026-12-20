"""Scheduled near-duplicate AI pre-review: interval gate and run log rows."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import dedupe_candidates, dedupe_review, schedule_state


def test_maybe_due_does_nothing_when_the_switch_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "DEDUPE_REVIEW", False)
    started: list[bool] = []
    monkeypatch.setattr(dedupe_review, "start", lambda: started.append(True) or {"ok": True})

    dedupe_review.maybe_due()

    assert started == []


def test_maybe_due_records_an_empty_queue_and_arms_the_clock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "DEDUPE_REVIEW", True)
    monkeypatch.setattr(rt, "DEDUPE_REVIEW_INTERVAL", 3600)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(dedupe_candidates, "pending", lambda _path: [])
    records: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(
        schedule_state,
        "record",
        lambda job, text, *, ok=True, stats=None, **kwargs: records.append((job, text, ok)),
    )

    dedupe_review.maybe_due()
    dedupe_review.maybe_due()

    assert records == [("dedupe_review", "无待审候选", True)]
    assert dedupe_review._state_path().is_file()


def test_maybe_due_starts_once_when_pending(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "DEDUPE_REVIEW", True)
    monkeypatch.setattr(rt, "DEDUPE_REVIEW_INTERVAL", 3600)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    monkeypatch.setattr(dedupe_candidates, "pending", lambda _path: [{"id": 1}])
    started: list[bool] = []
    monkeypatch.setattr(dedupe_review, "start", lambda: started.append(True) or {"ok": True})

    dedupe_review.maybe_due()

    assert started == [True]


def test_record_result_writes_log_text_and_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    records: list[tuple[str, str, bool, dict]] = []
    monkeypatch.setattr(
        schedule_state,
        "record",
        lambda job, text, *, ok=True, stats=None, **kwargs: records.append(
            (job, text, ok, dict(stats or {}))
        ),
    )

    dedupe_review._record_result(
        {
            "ok": True,
            "report": "/tmp/pre-review.json",
            "meta": {
                "pending": 5,
                "reviewed": 5,
                "merge": 3,
                "dismiss": 1,
                "review": 1,
                "failed": 0,
                "model": "m",
                "elapsed_ms": 12.5,
            },
        }
    )
    dedupe_review._record_result({"ok": False, "error": "llm unavailable"})

    assert records[0][0:3] == ("dedupe_review", "待审 5 对 · 合并 3 · 忽略 1 · 需人工 1", True)
    assert records[0][3]["report"] == "/tmp/pre-review.json"
    assert records[1] == (
        "dedupe_review",
        "预审失败，详见日志",
        False,
        {"error": "llm unavailable"},
    )
