"""Queued document ingest: hand-off, queue slots, worker writes, and scan history."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import (
    ai_memory_background,
    doc_ingest_history,
    document_ingest,
    document_parser,
    embed_cache,
)
from app import ai_memory_runtime as rt
from app import distill_queue as distill_queue_lib
from app.activity import ActivityLog
from app.dashboard import handle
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


@pytest.fixture()
def async_queue(monkeypatch: pytest.MonkeyPatch) -> FakeQueue:
    queue = FakeQueue()
    monkeypatch.setattr(rt, "_DOC_INGEST_QUEUE", queue)
    monkeypatch.setattr(rt, "_DOC_INGEST_ASYNC", True)
    return queue


@pytest.fixture()
def audit_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    return database


def test_queued_scan_returns_before_writing_and_marks_the_scan_queued(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    ingest.use(root)

    result = ingest.scan()

    assert result["status"] == "queued"
    assert result["ingest_id"]
    assert ingest.add_calls == []
    assert ingest.screen_calls == []
    assert async_queue.depth() == 1
    _user, payload = async_queue.items[0]
    job = json.loads(payload)
    assert job["op"] == "file"
    assert job["path"] == "setup.md"
    assert job["strategy"] == "heading"
    assert "正文内容" not in payload
    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["status"] == "queued"
    assert row["pending"] == 1
    assert row["ok"] is False


def test_document_and_distill_jobs_use_different_slots_on_one_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "queues.sqlite"
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "sqlite")
    monkeypatch.setenv("AI_MEMORY_SQLITE_PATH", str(database))
    doc_queue = document_ingest.open_queue(socket_timeout=1)
    distill_consumer = distill_queue_lib.open_distill_queue("sqlite", sqlite_path=str(database))
    try:
        payload = json.dumps({"op": "file", "path": "setup.md"}, ensure_ascii=False)
        assert doc_queue.put(document_ingest._QUEUE_USER, payload)
        assert distill_consumer.get_nowait() is None

        assert distill_consumer.put("global", "memory-1")
        connection = sqlite3.connect(database)
        try:
            slots = {str(row[0]) for row in connection.execute("SELECT slot FROM distill_queue")}
        finally:
            connection.close()
        assert "ai-memory:docingest" in slots
        assert "ai-memory:distill" in slots

        assert doc_queue.get_nowait() == (document_ingest._QUEUE_USER, payload)
        assert distill_consumer.get_nowait() == ("global", "memory-1")
        assert doc_queue.get_nowait() is None
    finally:
        doc_queue.close()
        distill_consumer.close()


def test_document_embed_cache_uses_its_own_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefixes: list[str] = []
    cache = embed_cache.MemoryEmbedCache(maxsize=8, ttl=lambda: 3600)
    before_query = embed_cache.MemoryEmbedCache(maxsize=8, ttl=lambda: 3600)

    def fake_open(prefix: str, **kwargs: Any) -> Any:
        del kwargs
        prefixes.append(prefix)
        return cache

    monkeypatch.setattr(rt, "EMBED_CACHE", before_query)
    monkeypatch.setattr(rt, "DOC_EMBED_CACHE", cache)
    monkeypatch.setattr(ai_memory_background, "_open_embed_cache", fake_open)
    ai_memory_background._configure_embed_cache()

    assert prefixes == ["ai-memory:embed", "ai-memory:doc-embed"]
    assert rt.EMBED_CACHE is cache
    assert rt.DOC_EMBED_CACHE is cache


def test_consumer_reads_chunks_and_reuses_document_embeddings(
    world: World,
    async_queue: FakeQueue,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    path = root / "setup.md"
    _write(root, "setup.md", "# 安装\n\n正文内容\n")
    document_parser.ensure_registered()
    monkeypatch.setattr(
        document_parser, "snapshot", lambda: (document_parser.HeadingParser(), root)
    )
    monkeypatch.setattr(
        rt, "DOC_EMBED_CACHE", embed_cache.MemoryEmbedCache(maxsize=32, ttl=lambda: 3600)
    )
    embedder = world.memory.embedding_model
    real_embed = embedder.embed
    embeds: list[str] = []

    def counting_embed(text: str, action: str) -> list[float]:
        embeds.append(text)
        return real_embed(text, action)

    monkeypatch.setattr(embedder, "embed", counting_embed)

    first = document_ingest.memory_ingest_documents()
    assert first["status"] == "queued"
    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    assert len(world.memory.add_calls) == 1
    call = world.memory.add_calls[0]
    assert "正文内容" in call["text"]
    assert call["metadata"]["source"] == "document"
    assert embeds == [call["text"]]

    _write(root, "setup.md", "# 安装\n\n正文改了\n")
    _bump(path)
    second = document_ingest.memory_ingest_documents()
    assert second["status"] == "queued"
    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    assert len(world.memory.update_calls) == 1
    update = world.memory.update_calls[0]
    assert update["memory_id"] == call["id"]
    assert "正文改了" in update["text"]
    assert len(embeds) == 2

    world.points.clear()
    world.vectors.clear()
    _bump(path)
    third = document_ingest.memory_ingest_documents()
    assert third["status"] == "queued"
    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    assert len(world.memory.add_calls) == 2
    assert len(embeds) == 2


def test_worker_closes_a_successful_scan_and_saves_the_timestamp(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    path = root / "setup.md"
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)

    result = ingest.scan()
    assert ingest.add_calls == []
    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["status"] == "done"
    assert row["ok"] is True
    assert row["pending"] == 0
    assert row["added"] == 1
    assert _stamps(rt.BACKUP_HISTORY_DB, root) == {"setup.md": ("heading", path.stat().st_mtime_ns)}


def test_worker_marks_a_rejected_file_failed_without_saving_the_timestamp(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", f"# 安装\n\n密钥 {SECRET}\n")
    ingest.use(root)
    ingest.screen_override = lambda text: screen_result("reject", text)
    result = ingest.scan()
    document_ingest.handle_queued(async_queue.items.pop(0)[1])

    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["status"] == "failed"
    assert row["ok"] is False
    assert row["pending"] == 0
    assert row["rejected"] == 1
    assert _stamps(rt.BACKUP_HISTORY_DB, root) == {}


def test_unchanged_file_is_skipped_before_any_job_is_queued(
    ingest: IngestHarness,
    async_queue: FakeQueue,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)

    monkeypatch.setattr(rt, "_DOC_INGEST_ASYNC", False)
    ingest.scan()
    assert len(ingest.add_calls) == 1
    assert async_queue.depth() == 0

    monkeypatch.setattr(rt, "_DOC_INGEST_ASYNC", True)
    second = ingest.scan()

    assert second["skipped"] == 1
    assert second["status"] == "done"
    assert async_queue.depth() == 0
    assert len(ingest.add_calls) == 1
    assert len(ingest.screen_calls) == 1


def test_failed_queue_put_runs_the_job_inline_in_the_same_scan(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", "# 安装\n\n正文\n")
    ingest.use(root)
    async_queue.put_ok = False

    result = ingest.scan()

    assert async_queue.depth() == 0
    assert len(ingest.add_calls) == 1
    assert result["ingest_id"]
    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["added"] == 1
    assert row["pending"] == 0
    assert row["status"] == "done"
    detail = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert all(item["action"] == "added" for item in detail["items"])

    assert result["status"] == "done"
    assert result["ok"] is True
    assert result["added"] == 1
    assert result["updated"] == result["skipped"] == result["deleted"] == result["rejected"] == 0
    assert result["files"] == [
        {"path": "setup.md", "added": 1, "updated": 0, "skipped": 0, "deleted": 0, "rejected": 0}
    ]
    assert "error" not in result


def test_failed_queue_put_of_a_rejected_file_returns_failed(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "setup.md", f"# 安装\n\n密钥 {SECRET}\n")
    ingest.use(root)
    ingest.screen_override = lambda text: screen_result("reject", text)
    async_queue.put_ok = False

    result = ingest.scan()

    assert async_queue.depth() == 0
    assert result["status"] == "failed"
    assert result["ok"] is False
    assert result["rejected"] == 1
    assert result["added"] == 0
    assert result["error"] == "部分块未写入"
    (report,) = [item for item in result["files"] if item["path"] == "setup.md"]
    assert report["rejected"] == 1
    assert report["added"] == 0
    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["status"] == "failed"
    assert row["pending"] == 0
    assert row["rejected"] == 1
    assert _stamps(rt.BACKUP_HISTORY_DB, root) == {}


def test_failed_queue_put_keeps_status_queued_while_another_job_waits(
    ingest: IngestHarness, async_queue: FakeQueue, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "a.md", "# 甲\n\n第一段。\n")
    _write(root, "b.md", "# 乙\n\n第二段。\n")
    ingest.use(root)
    async_queue.fail_puts = 1

    result = ingest.scan()

    assert result["status"] == "queued"
    assert result["ok"] is True
    assert result["added"] == 1
    assert async_queue.depth() == 1
    _user, payload = async_queue.items[0]
    assert json.loads(payload)["path"] == "b.md"
    assert [item["path"] for item in result["files"]] == ["a.md"]
    assert result["files"] == [
        {"path": "a.md", "added": 1, "updated": 0, "skipped": 0, "deleted": 0, "rejected": 0}
    ]
    row = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, result["ingest_id"])
    assert row["pending"] == 1
    assert row["added"] == 1
    assert row["status"] in {"queued", "running"}
    assert [call["document_path"] for call in ingest.add_calls] == ["a.md"]


def test_queue_hot_swap_sends_new_jobs_to_the_new_backend_and_drains_the_old(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old_db = tmp_path / "old.sqlite"
    new_db = tmp_path / "new.sqlite"
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "sqlite")
    monkeypatch.setenv("AI_MEMORY_SQLITE_PATH", str(old_db))
    switch = distill_queue_lib.SwitchableDistillQueue(document_ingest.open_queue(socket_timeout=1))
    monkeypatch.setattr(rt, "_DOC_INGEST_QUEUE", switch)
    old_payload = json.dumps({"op": "file", "path": "old.md"})
    new_payload = json.dumps({"op": "file", "path": "new.md"})

    assert switch.put("docingest", old_payload)
    monkeypatch.setenv("AI_MEMORY_SQLITE_PATH", str(new_db))
    ai_memory_background._configure_doc_ingest_queue()
    assert switch.pending_name == "sqlite"
    assert switch.put("docingest", new_payload)

    def slots(database: Path) -> list[str]:
        connection = sqlite3.connect(database)
        try:
            return [str(row[0]) for row in connection.execute("SELECT slot FROM distill_queue")]
        finally:
            connection.close()

    assert slots(old_db) == ["ai-memory:docingest"]
    assert slots(new_db) == ["ai-memory:docingest"]

    delivered: list[str] = []
    for _ in range(5):
        item = switch.get(0.01)
        if item is not None:
            delivered.append(item[1])

    assert delivered == [old_payload, new_payload]
    assert switch.depth() == 0


def test_doc_ingest_status_filters_only_open_and_finished_scans(
    audit_db: Path,
) -> None:
    started = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)

    def new_row(*, pending: int, rejected: int = 0, error: str = "") -> int:
        ingest_id = doc_ingest_history.start_scan(
            audit_db,
            started_at=started,
            strategy="heading",
            doc_dir="/srv/docs",
            project="",
            files=1,
            added=0,
            updated=0,
            skipped=0,
            deleted=0,
            rejected=rejected,
            error=error,
            pending=pending,
            items=[],
        )
        assert ingest_id is not None
        return ingest_id

    queued = new_row(pending=1)
    running = new_row(pending=1)
    doc_ingest_history.add_counts(audit_db, running, added=1)
    new_row(pending=0)
    failed = new_row(pending=0, rejected=1, error="部分块未写入")

    journal = ActivityLog(audit_db.parent, enabled=False)
    status, payload = handle(
        "GET", "/dashboard/doc-ingests", {"status": "open"}, None, journal=journal
    )
    assert status == 200
    assert [row["id"] for row in payload["records"]] == [running, queued]

    status, payload = handle(
        "GET", "/dashboard/doc-ingests", {"ok": "false"}, None, journal=journal
    )
    assert status == 200
    assert [row["id"] for row in payload["records"]] == [failed]

    status, bad = handle(
        "GET", "/dashboard/doc-ingests", {"status": "unknown"}, None, journal=journal
    )
    assert (status, bad["ok"]) == (400, False)
