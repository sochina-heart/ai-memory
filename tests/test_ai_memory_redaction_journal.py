"""Coverage for the MCP tools in `app.ai_memory_mcp` — 脱敏日志.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app import ai_memory_mcp, ai_memory_runtime, policy
from app.activity import ActivityLog
from tests.fakes import World

_TWO_ASSIGNMENTS = (
    "token: abcdefgh1234 and secret: watertiger5678 in the runbook "
    "are rotated together every quarter"
)


def _journal(monkeypatch: pytest.MonkeyPatch, tmp_path) -> ActivityLog:
    journal = ActivityLog(tmp_path, keep_days=7)
    monkeypatch.setattr(ai_memory_runtime, "ACTIVITY", journal)
    return journal


# --- redaction journal: write responses -------------------------------------


def test_add_reports_two_replaced_segments_without_leaking_text(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    journal = _journal(monkeypatch, tmp_path)

    result = ai_memory_mcp.memory_add(_TWO_ASSIGNMENTS)

    assert result["ok"] is True
    assert result["redacted"] is True
    assert result["redactions"] == ["assignment"]
    assert result["redaction_counts"] == {"assignment": 2}
    events = journal.read_day(datetime.now(UTC).date())
    assert len(events) == 1
    assert events[0]["redacted"] is True
    assert events[0]["redactions"] == {"assignment": 2}
    assert "脱敏 assignment 2" in events[0]["detail"]
    raw = "".join(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.jsonl"))
    assert "abcdefgh1234" not in raw
    assert "watertiger5678" not in raw


def test_add_plain_sentence_has_no_redaction_counts(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    journal = _journal(monkeypatch, tmp_path)

    result = ai_memory_mcp.memory_add("the queue lives on the server")

    assert result["ok"] is True
    assert "redaction_counts" not in result
    events = journal.read_day(datetime.now(UTC).date())
    assert "redacted" not in events[0]


def test_update_and_core_set_report_two_replacements(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    world.add("p1", "old text")
    journal = _journal(monkeypatch, tmp_path)

    updated = ai_memory_mcp.memory_update("p1", text=_TWO_ASSIGNMENTS)
    core = ai_memory_mcp.memory_core_set(_TWO_ASSIGNMENTS, slot="task")

    for result in (updated, core):
        assert result["ok"] is True
        assert result["redacted"] is True
        assert result["redactions"] == ["assignment"]
        assert result["redaction_counts"] == {"assignment": 2}
    by_tool = {event["tool"]: event for event in journal.read_day(datetime.now(UTC).date())}
    assert by_tool["memory_update"]["redactions"] == {"assignment": 2}
    assert "脱敏 assignment 2" in by_tool["memory_update"]["detail"]
    assert by_tool["memory_core_set"]["redactions"] == {"assignment": 2}


def test_reflect_folds_counts_from_trajectory_outcome_eval_and_reflection(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    journal = _journal(monkeypatch, tmp_path)
    calls: list[str] = []
    amounts = iter((2, 1, 3, 1))

    def screen(text: str, tool: str) -> policy.ScreenResult:
        del tool
        calls.append("screen")
        amount = next(amounts)
        return policy.ScreenResult(
            action="redact",
            text=text,
            policy="regex",
            redactions=("assignment",),
            redaction_counts={"assignment": amount},
            regex_kinds={},
            model_kinds={},
            regex_only=0,
            model_only=0,
            overlap=0,
            chars_in=len(text),
            chars_out=len(text),
            model_status="ok",
        )

    monkeypatch.setattr(ai_memory_runtime, "screen_secret", screen)
    world.memory.llm.responses = [
        "EVAL fail 0.2 port already in use",
        "LESSON gotcha Always probe the port before binding",
    ]

    result = ai_memory_mcp.memory_reflect(
        "started qdrant twice", "address already in use", success=False
    )

    assert result["ok"] is True
    assert result["redacted"] is True
    assert result["redactions"] == ["assignment"]
    assert result["redaction_counts"] == {"assignment": 7}
    assert len(calls) == 4
    event = journal.read_day(datetime.now(UTC).date())[0]
    assert event["redactions"] == {"assignment": 7}


def test_reflect_rejected_segment_is_not_counted_as_redacted(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    journal = _journal(monkeypatch, tmp_path)

    def screen(text: str, tool: str) -> policy.ScreenResult:
        del tool
        return policy.ScreenResult(
            action="reject",
            text=text,
            policy="regex",
            redactions=(),
            regex_kinds={},
            model_kinds={},
            regex_only=0,
            model_only=0,
            overlap=0,
            chars_in=len(text),
            chars_out=len(text),
            model_status="ok",
        )

    monkeypatch.setattr(ai_memory_runtime, "screen_secret", screen)

    result = ai_memory_mcp.memory_reflect("trajectory", "outcome", success=False)

    assert result["ok"] is False
    assert result["redacted"] is False
    assert "redaction_counts" not in result
    event = journal.read_day(datetime.now(UTC).date())[0]
    assert "redacted" not in event
