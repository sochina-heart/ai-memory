import asyncio
import json
import time
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import pytest

from app import ai_memory_runtime
from app.activity import ActivityLog, ActivitySite

Scope = dict[str, Any]
Message = dict[str, Any]


class EchoApp:
    def __init__(self) -> None:
        self.called = False

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        del scope, receive
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})


def _run(app: Any, scope: Scope) -> list[Message]:
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _status(messages: list[Message]) -> int:
    return next(item["status"] for item in messages if item["type"] == "http.response.start")


def _body(messages: list[Message]) -> bytes:
    chunks = [item.get("body", b"") for item in messages if item["type"] == "http.response.body"]
    return b"".join(chunks)


def _headers(messages: list[Message]) -> dict[bytes, bytes]:
    for item in messages:
        if item["type"] == "http.response.start":
            return {key.lower(): value for key, value in item["headers"]}
    return {}


def test_record_keeps_outcome_and_drops_memory_text(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    moment = datetime(2026, 12, 1, 18, 40, tzinfo=timezone(timedelta(hours=8)))

    event = journal.record(
        "memory_add",
        {
            "ok": True,
            "scope": "project",
            "project": "github.com/org/repo",
            "project_kind": "remote",
            "category": "decision",
            "count": 1,
            "added": [{"id": "1", "memory": "端口 8765 只走局域网"}],
            "deduped": [{"memory": "旧决定"}],
            "ids": ["1"],
            "query": "不要把这段查询写进去",
            "elapsed_ms": 12.5,
        },
        now=moment,
    )

    assert event is not None
    assert event["added"] == 1
    assert event["deduped"] == 1
    assert event["detail"] == "decision · 新增 1，重复 1"
    raw = (tmp_path / "2026-12-01.jsonl").read_text(encoding="utf-8")
    assert "局域网" not in raw
    assert "不要把这段查询" not in raw
    assert "github.com/org/repo" in raw


def test_record_drops_secret_shaped_error_and_project(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    moment = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    event = journal.record(
        "memory_add",
        {
            "ok": False,
            "error": "password: hunter2hunter2",
            "project": "postgres://ai-memory:ai-memory-secret@127.0.0.1:5432/ai-memory",
        },
        now=moment,
    )

    assert event is not None
    assert event["error"] == "已拒绝（内容未记录）"
    assert "project" not in event
    raw = (tmp_path / "2026-12-01.jsonl").read_text(encoding="utf-8")
    assert "hunter2" not in raw
    assert "ai-memory-secret" not in raw


def test_record_keeps_a_normal_refusal(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_search hybrid",
        {"ok": False, "error": "refusing to store secret-like content", "query": "token: refresh"},
        now=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["tool"] == "memory_search"
    assert event["mode"] == "hybrid"
    assert event["error"] == "refusing to store secret-like content"
    raw = (tmp_path / "2026-12-01.jsonl").read_text(encoding="utf-8")
    assert "refresh" not in raw


def test_summary_skip_reasons_do_not_keep_generated_text(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_summarize",
        {
            "ok": True,
            "count": 0,
            "day": "2026-12-01",
            "note": "nothing_to_summarize",
            "stored": [{"summary": "模型写出来的正文"}],
            "skipped": [{"scope": "ai-memory", "reason": "secret"}, {"reason": "empty"}],
        },
        now=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["stored"] == 1
    assert event["skipped_reasons"] == {"empty": 1, "secret": 1}
    assert "模型写出来的正文" not in (tmp_path / "2026-12-01.jsonl").read_text(encoding="utf-8")
    assert "含凭证" in event["detail"]


def test_prune_drops_days_outside_the_window(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=2)
    (tmp_path / "2026-11-01.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "2026-11-30.jsonl").write_text("{}\n", encoding="utf-8")
    journal.record("memory_health", {"ok": True}, now=datetime(2026, 12, 1, 8, 0, tzinfo=UTC))

    assert not (tmp_path / "2026-11-01.jsonl").exists()
    assert (tmp_path / "2026-11-30.jsonl").exists()
    assert (tmp_path / "2026-12-01.jsonl").exists()


def test_disabled_journal_does_not_write(tmp_path) -> None:
    journal = ActivityLog(tmp_path, enabled=False)
    assert journal.record("memory_health", {"ok": True}) is None
    assert list(tmp_path.glob("*.jsonl")) == []


def test_report_summarizes_the_day_and_truncates_rows(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    moment = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    for index in range(5):
        journal.record(
            "memory_health",
            {"ok": index != 1, "error": "memory store is busy, retry shortly"},
            now=moment.replace(minute=index),
        )

    report = journal.report(date(2026, 12, 1), limit=2)

    assert report["summary"]["total"] == 5
    assert report["summary"]["failed"] == 1
    assert report["summary"]["by_tool"]["memory_health"]["ok"] == 4
    assert report["truncated"] is True
    assert [item["at"] for item in report["events"]] == [
        "2026-12-01T08:03:00+00:00",
        "2026-12-01T08:04:00+00:00",
    ]
    assert report["days"] == ["2026-12-01"]


def test_finish_records_without_the_tool_payload_text(tmp_path, monkeypatch) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    monkeypatch.setattr(ai_memory_runtime, "ACTIVITY", journal)

    result = ai_memory_runtime._finish(
        {"ok": True, "count": 2, "memory": "password: hunter2hunter2"},
        time.perf_counter(),
        "memory_get",
    )

    assert result["ok"] is True
    raw = next(tmp_path.glob("*.jsonl")).read_text(encoding="utf-8")
    assert "hunter2" not in raw
    assert "memory_get" in raw


def test_record_io_error_does_not_escape(tmp_path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    journal = ActivityLog(blocker, keep_days=7)

    assert journal.record("memory_health", {"ok": True}) is None


def test_api_returns_the_day_and_cors_for_an_allowed_origin(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    journal.record(
        "memory_brief",
        {"ok": True, "count": 3, "scope": "global"},
        now=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
    )
    inner = EchoApp()
    app = ActivitySite(
        inner,
        journal,
        token="s3cret",
        origins=("http://localhost:5173",),
    )

    messages = _run(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/activity/api",
            "query_string": b"day=2026-12-01",
            "headers": [
                (b"origin", b"http://localhost:5173"),
                (b"authorization", b"Bearer s3cret"),
            ],
        },
    )

    assert _status(messages) == 200
    assert not inner.called
    assert _headers(messages)[b"access-control-allow-origin"] == b"http://localhost:5173"
    body = json.loads(_body(messages))
    assert body["summary"]["total"] == 1
    assert body["events"][0]["tool"] == "memory_brief"
    assert body["events"][0]["detail"] == "返回 3"


def test_api_rejects_a_missing_token_and_a_bad_day(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    inner = EchoApp()
    app = ActivitySite(inner, journal, token="s3cret", origins=("http://localhost:5173",))

    denied = _run(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/activity/api",
            "query_string": b"",
            "headers": [(b"origin", b"http://localhost:5173")],
        },
    )
    invalid = _run(
        app,
        {
            "type": "http",
            "method": "GET",
            "path": "/activity/api",
            "query_string": b"day=12-01",
            "headers": [(b"authorization", b"Bearer s3cret")],
        },
    )

    assert _status(denied) == 401
    assert _status(invalid) == 400
    assert not inner.called


def test_api_preflight_and_unrelated_paths(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    inner = EchoApp()
    app = ActivitySite(inner, journal, token="s3cret", origins=("http://127.0.0.1:5173",))

    preflight = _run(
        app,
        {
            "type": "http",
            "method": "OPTIONS",
            "path": "/activity/api",
            "headers": [(b"origin", b"http://127.0.0.1:5173")],
        },
    )
    other = _run(app, {"type": "http", "method": "POST", "path": "/mcp", "headers": []})

    assert _status(preflight) == 204
    assert _headers(preflight)[b"access-control-allow-headers"] == b"authorization, content-type"
    assert _status(other) == 200
    assert inner.called
    assert _body(other) == b"mcp"


# --- redaction journal ------------------------------------------------------


def test_record_keeps_redaction_counts_and_drops_the_credentials(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    moment = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    fake = "token: abcdefgh1234"

    event = journal.record(
        "memory_add",
        {
            "ok": True,
            "redacted": True,
            "redaction_counts": {"assignment": 2},
            "memory": fake,
            "query": fake,
        },
        now=moment,
    )

    assert event is not None
    assert event["redacted"] is True
    assert event["redactions"] == {"assignment": 2}
    assert "脱敏 assignment 2" in event["detail"]
    raw = (tmp_path / "2026-12-13.jsonl").read_text(encoding="utf-8")
    assert "abcdefgh1234" not in raw


def test_record_counts_each_kind_in_a_redactions_list(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_add",
        {
            "ok": True,
            "redacted": True,
            "redactions": ["assignment", "assignment", "sk"],
        },
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["redactions"] == {"assignment": 2, "sk": 1}


def test_record_prefers_redaction_counts_to_the_kind_list(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_add",
        {
            "ok": True,
            "redacted": True,
            "redaction_counts": {"sk": 3},
            "redactions": ["assignment", "assignment"],
        },
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["redactions"] == {"sk": 3}


def test_record_drops_redaction_entries_that_are_not_kinds(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_add",
        {
            "ok": True,
            "redacted": True,
            "redactions": [
                "assignment",
                "has space",
                "with=equals",
                "Uppercase",
                "sk_1",
                "ok_2",
            ],
        },
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["redactions"] == {"assignment": 1, "ok_2": 1, "sk_1": 1}


def test_record_caps_each_kind_and_the_number_of_kinds(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    counts = {f"kind_{index:02d}": 99 + index for index in range(13)}
    event = journal.record(
        "memory_add",
        {"ok": True, "redacted": True, "redaction_counts": counts},
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["redactions"] == {
        kind: min(count, 100) for kind, count in list(counts.items())[:12]
    }
    assert "kind_12" not in event["redactions"]


@pytest.mark.parametrize("flag", [None, False])
def test_record_without_the_redaction_flag_omits_both_fields(tmp_path, flag) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    payload: dict[str, Any] = {"ok": True}
    if flag is not None:
        payload["redacted"] = flag

    event = journal.record("memory_add", payload, now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC))

    assert event is not None
    assert "redacted" not in event
    assert "redactions" not in event


def test_record_redacted_without_any_kind_keeps_the_flag(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    event = journal.record(
        "memory_add",
        {"ok": True, "redacted": True, "redactions": ["not a kind"]},
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert event is not None
    assert event["redacted"] is True
    assert "redactions" not in event
    assert "脱敏" in event["detail"]


def test_summary_counts_redacted_rows_and_adds_up_the_kinds(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    moment = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    journal.record(
        "memory_add",
        {"ok": True, "redacted": True, "redaction_counts": {"assignment": 2, "sk": 1}},
        now=moment,
    )
    journal.record(
        "memory_update",
        {"ok": True, "redacted": True, "redactions": ["assignment", "assignment"]},
        now=moment.replace(minute=1),
    )
    journal.record("memory_search", {"ok": True, "count": 1}, now=moment.replace(minute=2))
    journal.record(
        "memory_add",
        {
            "ok": False,
            "error": "refusing to store secret-like content",
            "redacted": False,
            "redaction_counts": {"assignment": 99},
        },
        now=moment.replace(minute=3),
    )

    summary = journal.report(date(2026, 12, 13))["summary"]

    assert summary["redacted"] == 2
    assert summary["redaction_kinds"] == {"assignment": 4, "sk": 1}


def test_summary_without_any_redaction_has_empty_kinds(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    journal.record("memory_add", {"ok": True}, now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC))

    summary = journal.report(date(2026, 12, 13))["summary"]

    assert summary["redacted"] == 0
    assert summary["redaction_kinds"] == {}


def test_sink_receives_scrubbed_event_even_when_local_journal_is_off(tmp_path) -> None:
    received: list[dict[str, Any]] = []
    journal = ActivityLog(tmp_path, enabled=False, sink=received.append)

    result = journal.record(
        "memory_add",
        {"ok": True, "memory": "不该外送的正文", "added": 1},
        now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC),
    )

    assert result is None
    assert not list(tmp_path.iterdir())
    assert len(received) == 1
    assert received[0]["tool"] == "memory_add"
    assert received[0]["added"] == 1
    assert "不该外送的正文" not in json.dumps(received[0], ensure_ascii=False)


def test_sink_failure_does_not_break_recording(tmp_path) -> None:
    def bad_sink(event: dict[str, Any]) -> None:
        del event
        raise RuntimeError("receiver down")

    journal = ActivityLog(tmp_path, keep_days=7, sink=bad_sink)
    event = journal.record(
        "memory_search", {"ok": True, "count": 2}, now=datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    )

    assert event is not None
    assert (tmp_path / "2026-12-13.jsonl").is_file()


def test_site_accepts_previous_token_until_deadline(tmp_path) -> None:
    journal = ActivityLog(tmp_path, keep_days=7)
    inner = EchoApp()
    app = ActivitySite(
        inner,
        journal,
        token="new",
        previous_token="old",
        previous_until=time.time() + 60,
    )
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/activity/api",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer old")],
    }

    assert _status(_run(app, scope)) == 200

    expired = ActivitySite(
        inner,
        journal,
        token="new",
        previous_token="old",
        previous_until=time.time() - 1,
    )
    assert _status(_run(expired, scope)) == 401
