"""Transcript import: rendering, scoped low trust, absorb writes, batch behavior."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_write, policy
from app import transcript_import as ti
from app.activity import ActivityLog
from tests.fakes import World

FACT_LINE = "FACT fact 队列统一用 Redis 做缓冲"


@pytest.fixture(autouse=True)
def _allowed_transcript_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ti.ALLOWED_ROOTS_ENV, str(tmp_path))


def _write(root: Path, name: str, blob: str) -> Path:
    path = root / name
    path.write_text(blob, encoding="utf-8")
    return path


def _long_text() -> str:
    return "user: we moved the queue to redis in production\n" * 5


# --- 转写 ------------------------------------------------------------------


def test_render_claude_records_keep_only_speech_text() -> None:
    record = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "text", "text": "please use redis"},
                {"type": "tool_use", "name": "Read", "input": {}},
            ],
        },
    }
    assistant = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "secret reasoning"},
                {"type": "text", "text": "done"},
            ],
        },
    }
    tool_result = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
    }

    assert ti.render_record(record) == "user: please use redis"
    assert ti.render_record(assistant) == "assistant: done"
    assert ti.render_record(tool_result) is None


def test_render_codex_records_keep_only_messages() -> None:
    user = {"type": "event_msg", "payload": {"type": "user_message", "message": "use redis"}}
    assistant = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "done"}],
        },
    }
    dropped = [
        {"type": "response_item", "payload": {"type": "function_call"}},
        {"type": "response_item", "payload": {"type": "function_call_output"}},
        {"type": "session_meta", "payload": {}},
    ]

    assert ti.render_record(user) == "user: use redis"
    assert ti.render_record(assistant) == "assistant: done"
    assert all(ti.render_record(item) is None for item in dropped)


def test_render_transcript_handles_arrays_plain_lines_and_bad_json() -> None:
    array = json.dumps(
        [
            {"type": "event_msg", "payload": {"type": "user_message", "message": "first"}},
            {"type": "session_meta"},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "second"}},
        ]
    )
    assert ti.render_transcript(array) == "user: first\nuser: second"

    blob = "plain line\n{bad json\n" + json.dumps(
        {"type": "event_msg", "payload": {"type": "user_message", "message": "third"}}
    )
    assert ti.render_transcript(blob) == "plain line\nuser: third"


def test_read_transcript_tail_drops_the_partial_first_line(tmp_path: Path) -> None:
    path = _write(tmp_path, "tail.jsonl", "partial line\n" + "user: kept line\n" * 30)
    blob = ti.read_transcript_tail(path, limit=64)

    assert "partial line" not in blob
    assert "user: kept line" in ti.render_transcript(blob)


def test_list_transcript_files_filters_sorts_and_caps(tmp_path: Path) -> None:
    for name in ("b.JSONL", "a.jsonl", "c.txt", "d.md"):
        _write(tmp_path, name, "x")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "e.jsonl").symlink_to(tmp_path / "a.jsonl")

    files, capped = ti.list_transcript_files(tmp_path, max_files=2)

    assert [path.name for path in files] == ["a.jsonl", "b.JSONL"]
    assert capped is True
    assert all(not path.is_symlink() for path in files)


# --- 低信誉 ----------------------------------------------------------------


def test_import_trust_extra_only_for_the_import_writer() -> None:
    for name in ("import", "Import", "  import  "):
        assert ti.policy.import_trust_extra(name) == {"import"}
    for name in ("hook", "", None, "someone-else"):
        assert ti.policy.import_trust_extra(name) == frozenset()


def test_trust_low_extra_restores_the_previous_set_including_on_errors() -> None:
    before = rt.trust_low_names()
    original = rt.TRUST_LOW

    with rt.trust_low_extra(frozenset({"import"})):
        assert "import" in rt.trust_low_names()
    assert rt.trust_low_names() == before

    with pytest.raises(RuntimeError), rt.trust_low_extra(frozenset({"import"})):
        assert "import" in rt.trust_low_names()
        raise RuntimeError("boom")
    assert rt.trust_low_names() == before

    with rt.trust_low_extra(frozenset()):
        assert rt.trust_low_names() == before
    assert rt.TRUST_LOW is original


# --- 抽取写入 --------------------------------------------------------------


def test_absorb_import_writer_stages_fact_and_restores_names(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "_llm_summary", lambda prompt, system=None, **kwargs: FACT_LINE)
    seen: set[str] = set()
    original_add = ai_memory_write.memory_add

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(rt.trust_low_names())
        return original_add(*args, **kwargs)

    monkeypatch.setattr(ai_memory_write, "memory_add", spy)

    queued = bg.memory_absorb(_long_text(), provenance_writer="import")
    assert queued["queued"] is True
    assert queued["facts"] == 0
    assert "import" not in seen
    result = bg.drain_absorb_job()

    assert result is not None
    assert result["facts"] == 1
    assert "import" in seen
    assert "import" not in rt.trust_low_names()
    stored = next(
        point
        for point in world.points.values()
        if point.get("kind") == "fact" and point.get("data", "").startswith("队列")
    )
    assert stored["kind"] == "fact"
    assert stored["provenance_writer"] == "import"
    assert stored["provenance_method"] == "absorb"
    assert stored["staging"] is True
    assert stored["staging_reason"] == policy.STAGING_LOW_TRUST


def test_absorb_default_writer_stays_hook(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "_llm_summary", lambda prompt, system=None, **kwargs: FACT_LINE)
    seen: set[str] = set()
    original_add = ai_memory_write.memory_add

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(rt.trust_low_names())
        return original_add(*args, **kwargs)

    monkeypatch.setattr(ai_memory_write, "memory_add", spy)

    queued = bg.memory_absorb(_long_text())
    assert queued["queued"] is True
    assert queued["facts"] == 0
    assert seen == set()
    drained = bg.drain_absorb_job()
    assert drained is not None and drained["facts"] == 1

    assert "import" not in seen
    stored = next(point for point in world.points.values() if point.get("kind") == "fact")
    assert stored["provenance_writer"] == "hook"
    assert stored["staging"] is True


def test_absorb_dry_run_previews_without_add_and_caps_prompt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(
        rt,
        "_llm_summary",
        lambda prompt, system=None, **kwargs: prompts.append(prompt) or FACT_LINE,
    )

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("dry_run must not call memory_add")

    monkeypatch.setattr(ai_memory_write, "memory_add", refuse)

    result = bg.memory_absorb("x" * 25000, dry_run=True, provenance_writer="import")

    assert result["facts"] == 0
    assert "preview" in result
    assert "x" * 20000 in prompts[0]
    assert "x" * 20001 not in prompts[0]


# --- 入队与后台抽取 --------------------------------------------------------


def test_absorb_queues_without_calling_the_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(prompt: str, system: str | None = None) -> str:
        del prompt, system
        raise AssertionError("memory_absorb must not run the model on the request")

    monkeypatch.setattr(rt, "_llm_summary", refuse)

    result = bg.memory_absorb(_long_text(), source="hook:precompact")

    assert result["ok"] is True
    assert result["queued"] is True
    assert result["facts"] == 0
    assert result["ids"] == []
    assert world.points == {}


def test_drain_writes_the_fact_and_empties_the_queue(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "_llm_summary", lambda prompt, system=None, **kwargs: FACT_LINE)

    assert bg.memory_absorb(_long_text())["queued"] is True
    assert world.points == {}

    drained = bg.drain_absorb_job()

    assert drained is not None
    assert drained["ok"] is True and drained["facts"] == 1
    assert len(drained["ids"]) == 1
    assert world.points[drained["ids"][0]]["data"].startswith("队列")
    assert bg.drain_absorb_job() is None


def test_short_transcript_is_not_queued(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(prompt: str, system: str | None = None) -> str:
        del prompt, system
        raise AssertionError("short transcripts must not reach the model")

    monkeypatch.setattr(rt, "_llm_summary", refuse)

    result = bg.memory_absorb("user: too short")

    assert result["ok"] is True
    assert result["reason"] == "transcript too short"
    assert "queued" not in result
    assert bg.drain_absorb_job() is None


def test_absorb_job_is_dropped_after_three_failed_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        bg, "_absorb_transcript", lambda *args, **kwargs: {"ok": False, "facts": 0, "ids": []}
    )
    assert bg.memory_absorb(_long_text())["queued"] is True

    for attempt in range(3):
        drained = bg.drain_absorb_job()
        assert drained is not None and drained["ok"] is False
        if attempt < 2:
            _make_absorb_due()

    assert bg.drain_absorb_job() is None


def _make_absorb_due() -> None:
    """A failed job waits ABSORB_RETRY_S; make the retry due now."""
    from app import audit_log

    connection = audit_log.connect(rt.BACKUP_HISTORY_DB)
    try:
        connection.execute("UPDATE absorb_job SET not_before = 0")
    finally:
        connection.close()


# --- 批次 ------------------------------------------------------------------


def test_import_batch_dry_run_uses_fake_absorb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    path = _write(tmp_path, "a.jsonl", _long_text())

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"text": text, **kwargs})
        return {"ok": True, "preview": [{"category": "fact", "text": "one"}]}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("import must not call memory_add directly")

    monkeypatch.setattr(ai_memory_write, "memory_add", refuse)

    result = ti.memory_import_transcripts(str(path), dry_run=True)

    assert result["ok"] is True
    assert result["facts"] == 1
    assert result["ids"] == []
    assert calls[0]["dry_run"] is True
    assert calls[0]["source"] == "import:transcript"
    assert calls[0]["provenance_writer"] == "import"
    assert "user: we moved" in calls[0]["text"]


def test_import_batch_non_dry_run_uses_fake_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, "a.jsonl", _long_text())

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        del text, kwargs
        return {"ok": True, "facts": 2, "ids": ["m1", "m2"]}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    result = ti.memory_import_transcripts(str(path))

    assert (result["facts"], result["count"], result["imported"]) == (2, 2, 1)
    assert result["ids"] == ["m1", "m2"]
    assert "preview" not in result
    assert "we moved the queue" not in repr(result)


def test_import_batch_skips_short_files_but_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "short.jsonl", "user: too short")
    _write(tmp_path, "long.jsonl", _long_text())
    seen: list[str] = []

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        seen.append(text)
        return {"ok": True, "facts": 1, "ids": ["m1"]}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    result = ti.memory_import_transcripts(str(tmp_path))

    assert result["skipped"] == 1
    assert result["imported"] == 1
    assert len(seen) == 1


def test_import_batch_continues_after_absorb_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a.jsonl", "b.jsonl", "c.jsonl"):
        _write(tmp_path, name, _long_text())
    calls = 0

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        del text, kwargs
        calls += 1
        if calls == 1:
            raise RuntimeError("model down")
        if calls == 2:
            return {"ok": False, "error": "skipped"}
        return {"ok": True, "facts": 1, "ids": ["m3"]}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    result = ti.memory_import_transcripts(str(tmp_path))

    assert result["ok"] is True
    assert result["skipped"] == 2
    assert result["imported"] == 1


def test_import_batch_rejects_bad_paths_and_allows_an_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        del text, kwargs
        raise AssertionError("bad paths must not reach absorb")

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    for bad in ("", "  ", "bad\x00path", str(tmp_path / "missing")):
        result = ti.memory_import_transcripts(bad)
        assert result["ok"] is False
        assert "user:" not in result.get("error", "")

    empty = tmp_path / "empty"
    empty.mkdir()
    result = ti.memory_import_transcripts(str(empty))
    assert (result["ok"], result["files"]) == (True, 0)


def test_import_batch_rejects_paths_outside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.jsonl"
    outside.write_text(_long_text(), encoding="utf-8")
    try:
        result = ti.memory_import_transcripts(str(outside))
        assert result["ok"] is False
        assert result["error"] == "transcript path is outside allowed roots"

        link = tmp_path / "link.jsonl"
        link.symlink_to(outside)
        result = ti.memory_import_transcripts(str(link))
        assert result["ok"] is False
        assert result["error"] == "transcript path is outside allowed roots"

        root = tmp_path / "dir"
        root.mkdir()
        (root / "ok.jsonl").write_text(_long_text(), encoding="utf-8")
        (root / "escape.jsonl").symlink_to(outside)
        files, _ = ti.list_transcript_files(root)
        assert [path.name for path in files] == ["ok.jsonl"]
    finally:
        outside.unlink(missing_ok=True)


def test_import_batch_caps_file_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(ti.IMPORT_MAX_FILES + 2):
        _write(tmp_path, f"{index:03d}.jsonl", _long_text())
    calls = 0

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        del text, kwargs
        calls += 1
        return {"ok": True, "facts": 0, "ids": []}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    result = ti.memory_import_transcripts(str(tmp_path))

    assert result["truncated"] is True
    assert calls == ti.IMPORT_MAX_FILES


def test_import_batch_passes_long_text_without_self_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, "a.txt", "user: " + "很长的对话 " * 6000)
    lengths: list[int] = []

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        lengths.append(len(text))
        return {"ok": True, "facts": 0, "ids": []}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)

    ti.memory_import_transcripts(str(path))

    assert lengths and lengths[0] > 20000


def test_import_batch_activity_record_has_no_dialogue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path, "a.jsonl", _long_text())

    def fake_absorb(text: str, **kwargs: Any) -> dict[str, Any]:
        del text, kwargs
        return {"ok": True, "facts": 2, "ids": ["m1"]}

    monkeypatch.setattr(bg, "memory_absorb", fake_absorb)
    journal_dir = tmp_path / "activity"
    journal_dir.mkdir()
    monkeypatch.setattr(rt, "ACTIVITY", ActivityLog(journal_dir, enabled=True))

    result = ti.memory_import_transcripts(str(path))

    assert result["count"] == 2
    blob = "".join(p.read_text(encoding="utf-8") for p in journal_dir.glob("*.jsonl"))
    assert "we moved the queue" not in blob
    assert "m1" not in blob
