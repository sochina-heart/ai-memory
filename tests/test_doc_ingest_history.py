"""Scan audit rows: which scans are recorded, and what never lands in them."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import doc_ingest_history, document_ingest, document_parser
from app.activity import ActivityLog
from app.dashboard import handle
from tests.doc_fakes import IngestHarness, screen_result

REAL_RECORD = doc_ingest_history.record
SECRET = "sk-abcdefghijklmnopqrstuvwxyz"


@pytest.fixture()
def audit_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(doc_ingest_history, "record", REAL_RECORD)
    return database


def _write(root: Path, text: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "setup.md").write_text(text, encoding="utf-8")


def _bump(path: Path) -> None:
    """Move the timestamp forward so a same-tick rewrite is still visible."""
    moment = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(moment, moment))


def test_success_partial_reject_and_unconfigured_scan_all_record_audits(
    ingest: IngestHarness, audit_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "# 安装\n\n正文\n")
    ingest.use(root)

    success = ingest.scan()
    _bump(root / "setup.md")
    ingest.screen_override = lambda text: screen_result("reject", text)
    partial = ingest.scan()

    def unconfigured() -> Any:
        raise document_parser.ParserError("还没有配置文档目录")

    monkeypatch.setattr(document_parser, "snapshot", unconfigured)
    unconfigured_result = ingest.scan()

    assert success["ok"] is True
    assert partial["ok"] is False
    assert unconfigured_result["ok"] is False
    assert "还没有配置文档目录" in unconfigured_result["error"]
    view = doc_ingest_history.listing(audit_db)
    assert view["pagination"]["total"] == 3
    assert [row["ok"] for row in view["records"]] == [False, False, True]
    assert doc_ingest_history.detail(audit_db, view["records"][1]["id"])["items"]


def test_audit_items_never_copy_chunk_text_or_rejected_secret(
    ingest: IngestHarness, audit_db: Path, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, f"# 安装\n\n密钥 {SECRET}\n")
    ingest.use(root)

    def redact(text: str) -> Any:
        return screen_result("redact", text.replace(SECRET, "[REDACTED:openai]"))

    ingest.screen_override = redact
    ingest.scan()
    _bump(root / "setup.md")
    ingest.screen_override = lambda text: screen_result("reject", text)
    ingest.scan()

    connection = sqlite3.connect(audit_db)
    try:
        rows = connection.execute(
            """
            SELECT document_path, ref, action, memory_id, redacted, error
            FROM doc_ingest_item
            """
        ).fetchall()
    finally:
        connection.close()

    blob = repr(rows)
    assert SECRET not in blob
    assert "密钥 [REDACTED" not in blob
    assert any(row[5] == "含凭证" for row in rows)
    assert any(row[4] == 1 for row in rows)


def test_dashboard_lists_scans_newest_first_and_returns_items(audit_db: Path) -> None:
    started = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)
    for index in (1, 2):
        doc_ingest_history.record(
            audit_db,
            started_at=started,
            finished_at=started,
            ok=True,
            strategy="heading",
            doc_dir="/srv/docs",
            project="",
            files=1,
            added=index,
            updated=0,
            skipped=0,
            deleted=0,
            rejected=0,
            error="",
            items=[{"document_path": "setup.md", "ref": "setup.md#安装#1", "action": "added"}],
        )

    journal = ActivityLog(audit_db.parent, enabled=False)
    status, listing = handle("GET", "/dashboard/doc-ingests", {}, None, journal=journal)
    assert status == 200
    assert [row["id"] for row in listing["records"]] == [2, 1]

    status, detail = handle("GET", "/dashboard/doc-ingests/1", {}, None, journal=journal)
    assert status == 200
    assert detail["record"]["added"] == 1
    assert detail["record"]["items"][0]["ref"] == "setup.md#安装#1"

    status, missing = handle("GET", "/dashboard/doc-ingests/999", {}, None, journal=journal)
    assert (status, missing["ok"]) == (404, False)


def test_dashboard_filters_doc_ingests(audit_db: Path) -> None:
    started = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)

    def add(*, day: int, strategy: str, doc_dir: str, project: str, ok: bool) -> int:
        when = started + timedelta(days=day)
        record_id = doc_ingest_history.record(
            audit_db,
            started_at=when,
            finished_at=when,
            ok=ok,
            strategy=strategy,
            doc_dir=doc_dir,
            project=project,
            files=1,
            added=1,
            updated=0,
            skipped=0,
            deleted=0,
            rejected=0,
            error="",
            items=[],
        )
        assert record_id is not None
        return record_id

    first = add(day=0, strategy="heading", doc_dir="/srv/docs", project="alpha", ok=True)
    second = add(day=1, strategy="paragraph", doc_dir="/srv/other", project="beta", ok=False)
    add(day=2, strategy="heading", doc_dir="/srv/docs", project="gamma", ok=True)

    journal = ActivityLog(audit_db.parent, enabled=False)
    status, payload = handle(
        "GET",
        "/dashboard/doc-ingests",
        {
            "keyword": "beta",
            "ok": "false",
            "strategy": "paragraph",
            "started_after": "2026-12-07T00:00:00Z",
            "started_before": "2026-12-08T00:00:00Z",
        },
        None,
        journal=journal,
    )
    assert status == 200
    assert [row["id"] for row in payload["records"]] == [second]

    status, payload = handle(
        "GET", "/dashboard/doc-ingests", {"keyword": "alpha"}, None, journal=journal
    )
    assert status == 200
    assert [row["id"] for row in payload["records"]] == [first]

    status, payload = handle(
        "GET", "/dashboard/doc-ingests", {"keyword": "heading"}, None, journal=journal
    )
    assert status == 200
    assert payload["pagination"]["total"] == 0

    status, payload = handle(
        "GET", "/dashboard/doc-ingests", {"ok": "maybe"}, None, journal=journal
    )
    assert status == 400


def test_audit_failure_keeps_the_written_memories_and_empty_ingest_id(
    ingest: IngestHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "# 安装\n\n正文\n")
    ingest.use(root)
    monkeypatch.setattr(doc_ingest_history, "record", lambda *a, **kw: None)

    result = document_ingest.memory_ingest_documents()

    assert result["ok"] is True
    assert result["ingest_id"] is None
    assert result["added"] == 1
    assert len(ingest.add_calls) == 1


def test_scan_writes_the_file_mtime_row_the_second_scan_skips_on(
    ingest: IngestHarness, audit_db: Path, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    _write(root, "# 安装\n\n正文\n")
    ingest.use(root)

    ingest.scan()
    second = ingest.scan()

    connection = sqlite3.connect(audit_db)
    try:
        rows = connection.execute(
            """
            SELECT document_path, strategy, mtime_ns
            FROM doc_file_mtime
            WHERE doc_dir = ? AND project = ?
            """,
            (str(root), ""),
        ).fetchall()
    finally:
        connection.close()

    assert second["skipped"] == 1
    assert rows == [("setup.md", "heading", (root / "setup.md").stat().st_mtime_ns)]
    assert isinstance(rows[0][2], int)


def test_file_mtime_roundtrip_keeps_the_nanosecond_integer(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite"
    when = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)
    mtime_ns = 1_700_000_000_123_456_789

    doc_ingest_history.save_file_mtime(
        database,
        doc_dir="/srv/docs",
        project="",
        document_path="setup.md",
        strategy="heading",
        mtime_ns=mtime_ns,
        updated_at=when,
    )

    assert doc_ingest_history.load_file_mtimes(database, doc_dir="/srv/docs", project="") == {
        "setup.md": ("heading", mtime_ns)
    }
    connection = sqlite3.connect(database)
    try:
        stored = connection.execute(
            "SELECT mtime_ns, typeof(mtime_ns) FROM doc_file_mtime"
        ).fetchone()
    finally:
        connection.close()
    assert stored == (mtime_ns, "integer")

    doc_ingest_history.delete_file_mtime(
        database,
        doc_dir="/srv/docs",
        project="",
        document_path="setup.md",
    )
    assert doc_ingest_history.load_file_mtimes(database, doc_dir="/srv/docs", project="") == {}


def test_file_mtime_is_keyed_by_doc_dir_and_project(tmp_path: Path) -> None:
    database = tmp_path / "history.sqlite"
    when = datetime(2026, 12, 6, 9, 30, tzinfo=UTC)

    doc_ingest_history.save_file_mtime(
        database,
        doc_dir="/srv/docs",
        project="alpha",
        document_path="setup.md",
        strategy="heading",
        mtime_ns=11,
        updated_at=when,
    )
    doc_ingest_history.save_file_mtime(
        database,
        doc_dir="/srv/other",
        project="beta",
        document_path="setup.md",
        strategy="fixed",
        mtime_ns=22,
        updated_at=when,
    )

    assert doc_ingest_history.load_file_mtimes(database, doc_dir="/srv/docs", project="alpha") == {
        "setup.md": ("heading", 11)
    }
    assert doc_ingest_history.load_file_mtimes(database, doc_dir="/srv/other", project="beta") == {
        "setup.md": ("fixed", 22)
    }
    assert doc_ingest_history.load_file_mtimes(database, doc_dir="/srv/docs", project="beta") == {}
    assert (
        doc_ingest_history.load_file_mtimes(
            tmp_path / "missing.sqlite", doc_dir="/srv/docs", project=""
        )
        == {}
    )
