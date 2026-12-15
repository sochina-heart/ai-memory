"""Reconcile Markdown into document memories: keys, screening, and alignment."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import (
    ai_memory_background,
    ai_memory_write,
    doc_ingest_history,
    document_ingest,
    document_parser,
)
from app.activity import ActivityLog
from tests.doc_fakes import FakeQueue, IngestHarness, screen_result
from tests.fakes import World

SECRET = "sk-abcdefghijklmnopqrstuvwxyz"


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _bump(path: Path) -> None:
    """Move the timestamp forward so a same-tick rewrite is still visible."""
    moment = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(moment, moment))


def _stamps(database: Path, root: Path) -> dict[str, tuple[str, int]]:
    return doc_ingest_history.load_file_mtimes(database, doc_dir=str(root), project="")


def test_new_file_adds_each_chunk_with_document_flags(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "guide/setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)

    result = ingest.scan()

    assert result["ok"] is True
    assert result["added"] == 1
    call = ingest.add_calls[0]
    assert call["text"] == "# 安装\n\n正文内容"
    assert call["split"] is False
    assert call["dedupe"] is False
    assert call["source"] == "document"
    assert call["provenance_method"] == "document"
    assert call["category"] == "fact"
    assert call["document_path"] == "guide/setup.md"
    assert call["provenance_ref"] == "guide/setup.md#安装#1"


def test_document_source_is_never_queued_for_distill(
    world: World, monkeypatch: Any, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    monkeypatch.setattr(
        document_parser, "snapshot", lambda: (document_parser.HeadingParser(), root)
    )
    monkeypatch.setattr(doc_ingest_history, "record", lambda *a, **kw: 1)
    monkeypatch.setattr(document_ingest.rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")

    result = document_ingest.memory_ingest_documents()

    assert result["added"] == 1
    assert world.distilled == []
    payload = {"source": "document", "kind": "episode", "data": "正文内容"}
    assert ai_memory_background._is_distill_episode(payload) is False
    point_id = next(iter(world.points))
    ai_memory_write._redistill_updated(point_id)
    assert world.distilled == []


def test_secret_policy_redacts_or_rejects_a_chunk(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n密钥 " + SECRET + "\n")
    ingest.use(root)
    ref = "setup.md#安装#1"
    old_id = ingest.existing("setup.md", ref, "旧正文")

    def redact(text: str) -> Any:
        return screen_result("redact", text.replace(SECRET, "[REDACTED:openai]"))

    ingest.screen_override = redact
    result = ingest.scan()

    assert result["ok"] is True
    assert "[REDACTED:openai]" in ingest.update_calls[0]["text"]
    assert SECRET not in ingest.update_calls[0]["text"]
    assert ingest.record_calls[-1]["items"][0]["redacted"] is True
    assert ingest.update_calls[0]["memory_id"] == old_id

    ingest.add_calls.clear()
    ingest.delete_calls.clear()
    _bump(root / "setup.md")
    ingest.screen_override = lambda text: screen_result("reject", text)
    result = ingest.scan()

    assert result["ok"] is False
    assert ingest.add_calls == []
    assert ingest.delete_calls == []
    assert any(item["error"] == "含凭证" for item in ingest.record_calls[-1]["items"])


def test_code_fence_secrets_use_the_same_screen(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", f"# 示例\n\n```bash\nexport TOKEN={SECRET}\n```\n")
    ingest.use(root)

    def redact(text: str) -> Any:
        return screen_result("redact", text.replace(SECRET, "[REDACTED:openai]"))

    ingest.screen_override = redact
    ingest.scan()

    assert any(SECRET in text for text in ingest.screen_calls)
    assert ingest.add_calls
    assert all(SECRET not in call["text"] for call in ingest.add_calls)


def test_unchanged_second_scan_skips_without_embedding(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)

    first = ingest.scan()
    second = ingest.scan()

    assert first["added"] == 1
    assert second["skipped"] == 1
    assert len(ingest.add_calls) == 1
    assert all(item["action"] == "skipped" for item in ingest.record_calls[-1]["items"])


def test_changed_text_updates_the_same_memory_id(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)

    ingest.scan()
    original_id = "new1"
    _write(root, "setup.md", "# 安装\n\n正文改了\n")
    _bump(root / "setup.md")
    result = ingest.scan()

    assert result["updated"] == 1
    assert ingest.update_calls[0]["memory_id"] == original_id
    assert ingest.update_calls[0]["text"] == "# 安装\n\n正文改了"
    assert len(ingest.add_calls) == 1


def test_missing_section_is_deleted_after_writes(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 甲\n\n内容甲\n\n# 乙\n\n内容乙\n")
    ingest.use(root)
    ingest.scan()
    removed_id = "new2"

    _write(root, "setup.md", "# 甲\n\n内容甲\n")
    _bump(root / "setup.md")
    result = ingest.scan()

    assert result["skipped"] == 1
    assert result["deleted"] == 1
    assert ingest.delete_calls == [removed_id]
    assert ingest.events[-1] == "delete"


def test_rejected_chunk_keeps_other_stale_keys(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 甲\n\n内容甲\n\n# 乙\n\n密钥 " + SECRET + "\n")
    ingest.use(root)
    stale_id = ingest.existing("setup.md", "setup.md#丙#1", "已消失的小节")
    ingest.screen_override = lambda text: (
        screen_result("reject", text) if SECRET in text else screen_result("store", text)
    )

    result = ingest.scan()

    assert result["rejected"] == 1
    assert ingest.delete_calls == []
    assert stale_id in [point.id for point in ingest.points]


def test_vanished_file_deletes_only_its_own_project_memory(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)
    ingest.scan()
    _write(root, "other.md", "# 其他\n\n正文\n")
    (root / "setup.md").unlink()

    # Other scopes are outside this scan's user ids, so neither is loaded.
    other_dir = ingest.existing(
        "other-dir/setup.md",
        "other-dir/setup.md#安装#1",
        "另一目录",
        user_id="project:other-dir",
    )
    other_project = ingest.existing("setup.md", "setup.md#安装#1", "另一项目", user_id="project:x")
    result = ingest.scan()

    assert result["deleted"] >= 1
    assert other_dir in [point.id for point in ingest.points]
    assert other_project in [point.id for point in ingest.points]
    assert all(call != other_dir and call != other_project for call in ingest.delete_calls)


def test_renamed_heading_deletes_the_old_key_and_adds_a_new_one(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 旧标题\n\n正文\n")
    ingest.use(root)
    ingest.scan()
    old_id = "new1"

    _write(root, "setup.md", "# 新标题\n\n正文\n")
    _bump(root / "setup.md")
    result = ingest.scan()

    assert result["added"] == 1
    assert result["deleted"] == 1
    assert ingest.delete_calls == [old_id]
    assert ingest.add_calls[-1]["provenance_ref"] == "setup.md#新标题#1"


def test_unchanged_scan_neither_reads_nor_screens_the_file_again(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)
    reads: list[str] = []
    real_read = Path.read_text

    def counting_read(self: Path, *args: Any, **kwargs: Any) -> str:
        reads.append(str(self))
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read)
    first = ingest.scan()
    screened = len(ingest.screen_calls)
    second = ingest.scan()

    assert first["added"] == 1
    assert second["skipped"] == 1
    assert len(reads) == 1
    assert len(ingest.screen_calls) == screened
    stamps = _stamps(tmp_path / "history.sqlite", root)
    assert stamps == {"setup.md": ("heading", (root / "setup.md").stat().st_mtime_ns)}


def test_new_timestamp_with_the_same_bytes_rereads_but_does_not_add_again(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)
    ingest.scan()
    before = (root / "setup.md").stat().st_mtime_ns
    screened = len(ingest.screen_calls)

    _bump(root / "setup.md")
    bumped = (root / "setup.md").stat().st_mtime_ns
    result = ingest.scan()

    assert bumped != before
    assert result["skipped"] == 1
    assert result["added"] == 0
    assert len(ingest.add_calls) == 1
    assert len(ingest.screen_calls) == screened + 1
    stamps = _stamps(tmp_path / "history.sqlite", root)
    assert stamps == {"setup.md": ("heading", bumped)}


def test_strategy_change_rereads_a_file_whose_timestamp_did_not_change(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)
    ingest.scan()
    mtime_ns = (root / "setup.md").stat().st_mtime_ns
    screened = len(ingest.screen_calls)

    ingest.use(root, "fixed")
    result = ingest.scan()

    assert (root / "setup.md").stat().st_mtime_ns == mtime_ns
    assert len(ingest.screen_calls) > screened
    assert result["skipped"] == 1
    stamps = _stamps(tmp_path / "history.sqlite", root)
    assert stamps == {"setup.md": ("fixed", mtime_ns)}


def test_first_scan_rejecting_a_secret_stores_no_file_mtime(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n密钥 " + SECRET + "\n")
    ingest.use(root)
    ingest.screen_override = lambda text: screen_result("reject", text)

    first = ingest.scan()
    screened = len(ingest.screen_calls)
    second = ingest.scan()

    assert first["rejected"] == 1
    assert second["rejected"] == 1
    assert _stamps(tmp_path / "history.sqlite", root) == {}
    assert len(ingest.screen_calls) == screened + 1


def test_deleting_the_file_drops_its_file_mtime(ingest: IngestHarness, tmp_path: Path) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)
    ingest.scan()

    assert _stamps(tmp_path / "history.sqlite", root)
    (root / "setup.md").unlink()
    result = ingest.scan()

    assert result["deleted"] == 1
    assert _stamps(tmp_path / "history.sqlite", root) == {}


@pytest.mark.parametrize("when", ["read", "write"])
def test_mtime_changed_mid_scan_defers_the_timestamp_and_rereads_next_time(
    ingest: IngestHarness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    when: str,
) -> None:
    root = tmp_path / "docs"
    path = root / "setup.md"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)
    original_mtime = path.stat().st_mtime_ns
    real_read = Path.read_text
    real_add = ingest.add
    changed = [False]

    def racing_read(self: Path, *args: Any, **kwargs: Any) -> str:
        text = real_read(self, *args, **kwargs)
        if when == "read" and self == path and not changed[0]:
            changed[0] = True
            _bump(path)
        return text

    def racing_add(text: str, **kwargs: Any) -> dict[str, Any]:
        result = real_add(text, **kwargs)
        if when == "write" and not changed[0]:
            changed[0] = True
            _bump(path)
        return result

    monkeypatch.setattr(Path, "read_text", racing_read)
    monkeypatch.setattr(document_ingest.write, "memory_add", racing_add)

    first = ingest.scan()
    raced_mtime = path.stat().st_mtime_ns

    assert changed[0] is True
    assert raced_mtime != original_mtime
    assert first["added"] == 1
    assert _stamps(tmp_path / "history.sqlite", root) == {}

    screened = len(ingest.screen_calls)
    second = ingest.scan()

    assert second["skipped"] == 1
    assert len(ingest.add_calls) == 1
    assert len(ingest.screen_calls) == screened + 1
    assert _stamps(tmp_path / "history.sqlite", root) == {"setup.md": ("heading", raced_mtime)}


def test_unreadable_file_keeps_its_memories_and_its_old_timestamp(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    path = root / "setup.md"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)
    ingest.scan()
    stamped = _stamps(tmp_path / "history.sqlite", root)
    memory_id = "new1"
    screened = len(ingest.screen_calls)

    _bump(path)
    future_mtime = path.stat().st_mtime_ns
    real_read = Path.read_text

    def failing_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == path:
            raise OSError("unreadable")
        return real_read(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", failing_read)
        result = ingest.scan()

    assert result["ok"] is False
    assert any(
        item["action"] == "rejected" and item["error"] == "无法读取"
        for item in ingest.record_calls[-1]["items"]
    )
    assert ingest.delete_calls == []
    assert memory_id in [point.id for point in ingest.points]
    assert _stamps(tmp_path / "history.sqlite", root) == stamped

    again = ingest.scan()

    assert again["skipped"] == 1
    assert memory_id in [point.id for point in ingest.points]
    assert len(ingest.add_calls) == 1
    assert len(ingest.screen_calls) > screened
    assert _stamps(tmp_path / "history.sqlite", root) == {"setup.md": ("heading", future_mtime)}


def test_explicit_call_reads_only_the_requested_suffix_and_keeps_the_global(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    _write(root, "notes.txt", "# 笔记\n\n正文\n")
    _write(root, "top.md", "# 顶层\n\n正文\n")
    ingest.use(root)
    monkeypatch.setattr(document_parser._registry, "_suffixes", ("md",))
    before = document_parser.suffixes()

    result = document_ingest.ingest_documents(
        strategy="heading",
        doc_dir=str(root),
        suffixes="txt",
        profile="notes",
        trigger="manual",
    )

    assert result["ok"] is True
    assert [call["document_path"] for call in ingest.add_calls] == ["notes.txt"]
    assert document_parser.suffixes() == before == ("md",)
    assert ingest.record_calls[-1]["profile"] == "notes"
    assert ingest.record_calls[-1]["trigger"] == "manual"


def test_explicit_call_without_suffixes_reads_markdown_only(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    _write(root, "notes.txt", "# 笔记\n\n正文\n")
    _write(root, "top.md", "# 顶层\n\n正文\n")
    ingest.use(root)

    result = document_ingest.ingest_documents(
        strategy="heading", doc_dir=str(root), profile="p", trigger="schedule"
    )

    assert result["ok"] is True
    assert [call["document_path"] for call in ingest.add_calls] == ["top.md"]


def test_explicit_call_rejects_a_non_utf8_file_without_raising(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "broken.md").write_bytes(b"\xff\xfe not utf-8")
    ingest.use(root)

    result = document_ingest.ingest_documents(
        strategy="heading", doc_dir=str(root), profile="p", trigger="schedule"
    )

    assert result["ok"] is False
    assert any(
        item["action"] == "rejected" and item["error"] == "无法读取"
        for item in ingest.record_calls[-1]["items"]
    )
    assert ingest.add_calls == []


def test_explicit_profile_respects_mtime_on_the_next_scan(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    path = root / "setup.md"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)

    def run() -> dict[str, Any]:
        return document_ingest.ingest_documents(
            strategy="heading",
            doc_dir=str(root),
            profile="p",
            trigger="once",
        )

    first = run()
    memory_id = ingest.points[0].id
    assert first["added"] == 1

    second = run()
    assert second["skipped"] == 1
    assert second["added"] == 0
    assert len(ingest.add_calls) == 1

    _bump(path)
    _write(root, "setup.md", "# 安装\n\n改过的正文\n")
    _bump(path)
    third = run()

    assert third["updated"] == 1
    assert [call["memory_id"] for call in ingest.update_calls] == [memory_id]


def test_no_argument_scan_uses_the_snapshot_and_global_suffixes_with_tool_trigger(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    _write(root, "notes.txt", "# 笔记\n\n正文\n")
    _write(root, "top.md", "# 顶层\n\n正文\n")
    ingest.use(root)
    monkeypatch.setattr(document_parser._registry, "_suffixes", ("txt",))
    snapshot_calls: list[bool] = []
    snapshot = document_parser.snapshot

    def counting_snapshot() -> Any:
        snapshot_calls.append(True)
        return snapshot()

    monkeypatch.setattr(document_parser, "snapshot", counting_snapshot)

    result = ingest.scan()

    assert result["ok"] is True
    assert snapshot_calls == [True]
    assert [call["document_path"] for call in ingest.add_calls] == ["notes.txt"]
    assert ingest.record_calls[-1]["trigger"] == "tool"


def test_explicit_call_requires_strategy_and_directory_together(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)

    for kwargs in ({"strategy": "heading"}, {"doc_dir": str(root)}):
        result = document_ingest.ingest_documents(**kwargs)
        assert result["ok"] is False
        assert result["error"] == "策略和目录要一起给出"

    assert ingest.add_calls == []
    assert all(item["action"] != "added" for call in ingest.record_calls for item in call["items"])


def test_explicit_call_with_empty_suffixes_reads_markdown_only(
    ingest: IngestHarness, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    _write(root, "notes.txt", "# 笔记\n\n正文\n")
    _write(root, "top.md", "# 顶层\n\n正文\n")
    ingest.use(root)

    result = document_ingest.ingest_documents(
        strategy="heading", doc_dir=str(root), suffixes="", profile="p"
    )

    assert result["ok"] is True
    assert [call["document_path"] for call in ingest.add_calls] == ["top.md"]


# --- redaction journal: document ingest -------------------------------------

_REDACTED = "[REDACTED:assignment]"


def _redact_here(value: str) -> Any:
    amount = value.count("abcdefgh1234") + value.count("watertiger5678")
    cleaned = value.replace("abcdefgh1234", _REDACTED).replace("watertiger5678", _REDACTED)
    return replace(screen_result("redact", cleaned), redaction_counts={"assignment": amount})


@pytest.fixture()
def async_queue(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    queue = FakeQueue()
    monkeypatch.setattr(document_ingest.rt, "_DOC_INGEST_QUEUE", queue)
    monkeypatch.setattr(document_ingest.rt, "_DOC_INGEST_ASYNC", True)
    return queue


def test_reconcile_file_carries_counts_until_the_caller_takes_them(
    ingest: IngestHarness,
) -> None:
    parser = document_parser.HeadingParser()
    ingest.screen_override = _redact_here

    report, items = document_ingest._reconcile_file(
        None,
        parser,
        "setup.md",
        "# 安装\n\ntoken: abcdefgh1234 and secret: watertiger5678 in the runbook\n",
        {},
    )

    assert report["rejected"] == 0
    assert report["redaction_counts"] == {"assignment": 2}
    assert all(item["redacted"] is True for item in items)

    ingest.screen_override = lambda value: screen_result("store", value)
    clean, _items = document_ingest._reconcile_file(
        None, parser, "setup.md", "# 安装\n\nplain text\n", {}
    )

    assert clean["redaction_counts"] == {}


def test_two_redacted_files_are_summed_in_the_request_record(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "a.md", "# A\n\ntoken: abcdefgh1234 in the runbook\n")
    _write(root, "b.md", "# B\n\nsecret: watertiger5678 in the runbook\n")
    ingest.use(root)
    ingest.screen_override = _redact_here
    journal = ActivityLog(tmp_path / "activity", keep_days=7)
    monkeypatch.setattr(document_ingest.rt, "ACTIVITY", journal)

    result = ingest.scan()

    assert result["ok"] is True
    assert result["redacted"] is True
    assert result["redaction_counts"] == {"assignment": 2}
    assert all("redaction_counts" not in report for report in result["files"])
    events = journal.read_day(datetime.now(UTC).date())
    assert len(events) == 1
    assert events[0]["tool"] == "memory_ingest_documents"
    assert events[0]["redactions"] == {"assignment": 2}
    raw = "".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "activity").glob("*.jsonl")
    )
    assert "abcdefgh1234" not in raw
    assert "watertiger5678" not in raw


def test_queued_file_takes_counts_off_the_report_without_a_second_record(
    ingest: IngestHarness,
    async_queue: FakeQueue,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\ntoken: abcdefgh1234 in the runbook\n")
    ingest.use(root)
    ingest.screen_override = _redact_here
    journal = ActivityLog(tmp_path / "activity", keep_days=7)
    monkeypatch.setattr(document_ingest.rt, "ACTIVITY", journal)
    reports: list[dict[str, Any]] = []
    real_reconcile = document_ingest._reconcile_file

    def capture(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        report, items = real_reconcile(*args, **kwargs)
        reports.append(report)
        return report, items

    monkeypatch.setattr(document_ingest, "_reconcile_file", capture)

    result = ingest.scan()
    assert result["status"] == "queued"
    recorded = len(journal.read_day(datetime.now(UTC).date()))

    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    assert reports
    assert "redaction_counts" not in reports[0]
    assert len(journal.read_day(datetime.now(UTC).date())) == recorded
