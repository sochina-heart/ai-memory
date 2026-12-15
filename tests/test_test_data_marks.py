"""测试数据的标记：写进去能认出来，认出来能定点删掉。

2026-12-13 的那三条 `srv1` / `srv2` / `sum1` 是猜出来的——靠 id 不像 UUID。
猜是个坏办法：真正的记性也可能是任意 id，而假数据也可能长得合规。这里钉住
两层标记：进程级 `origin='test'` 落在队列行上，用户级 `test:` 前缀落在
Qdrant payload 上，以及只删带标记的行的清理脚本。
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app import data_origin, review_archive, review_queue
from scripts import purge_test_data
from tests import marks

NOW = datetime(2026, 12, 13, 5, 0, tzinfo=UTC)


def test_origin_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_ORIGIN", raising=False)
    assert data_origin.current() == data_origin.APP
    monkeypatch.setenv("AI_MEMORY_ORIGIN", "test")
    assert data_origin.current() == data_origin.TEST


def test_unknown_origin_falls_back_to_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """shell 里一个拼错的值不能把真实记忆标成测试数据。"""
    monkeypatch.setenv("AI_MEMORY_ORIGIN", "prod")
    assert data_origin.current() == data_origin.APP


def test_the_suite_runs_marked_as_test() -> None:
    assert data_origin.current() == data_origin.TEST


def test_enqueue_stamps_the_test_origin(tmp_path) -> None:
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(database, tool="distill", memory_id="mem-1", user_id="global", project="")

    row = review_queue.get(database, "mem-1")

    assert row is not None
    assert row["origin"] == marks.TEST_ORIGIN


def test_enqueue_defaults_to_app_outside_a_test_run(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AI_MEMORY_ORIGIN", raising=False)
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(database, tool="distill", memory_id="mem-1", user_id="global", project="")

    row = review_queue.get(database, "mem-1")

    assert row is not None
    assert row["origin"] == data_origin.APP


def test_caller_may_force_an_origin(tmp_path) -> None:
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(
        database,
        tool="distill",
        memory_id="mem-1",
        user_id="global",
        project="",
        origin=data_origin.APP,
    )

    row = review_queue.get(database, "mem-1")

    assert row is not None
    assert row["origin"] == data_origin.APP


def test_archive_keeps_the_origin(tmp_path) -> None:
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(
        database, tool="distill", memory_id="mem-1", user_id="global", project="", now=NOW
    )

    review_archive.expire(database, hours=1, now=NOW + timedelta(hours=2))

    archived = review_archive.listing(database)
    assert [row["memory_id"] for row in archived["records"]] == ["mem-1"]
    assert archived["records"][0]["origin"] == marks.TEST_ORIGIN


def test_restore_keeps_the_origin(tmp_path) -> None:
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(
        database, tool="distill", memory_id="mem-1", user_id="global", project="", now=NOW
    )
    review_archive.expire(database, hours=1, now=NOW + timedelta(hours=2))
    archive_id = review_archive.listing(database)["records"][0]["id"]

    ok, error = review_archive.restore(database, archive_id)

    assert (ok, error) == (True, None)
    row = review_queue.get(database, "mem-1")
    assert row is not None
    assert row["origin"] == marks.TEST_ORIGIN


def test_test_user_is_idempotent() -> None:
    assert marks.test_user("alice") == "test:alice"
    assert marks.test_user("test:alice") == "test:alice"
    assert marks.test_user("") == "test:global"
    assert marks.is_test_user("test:alice")
    assert not marks.is_test_user("alice")


@pytest.fixture()
def seeded(tmp_path):
    database = tmp_path / "queue.sqlite"
    review_queue.enqueue(
        database,
        tool="distill",
        memory_id="srv1",
        user_id="global",
        project="",
        origin=marks.TEST_ORIGIN,
    )
    review_queue.enqueue(
        database,
        tool="distill",
        memory_id="real-1",
        user_id="global",
        project="",
        origin=data_origin.APP,
    )
    return database


def test_scan_finds_only_the_marked_row(seeded) -> None:
    found = purge_test_data._scan_sqlite(seeded, bad_ids=False)

    assert [row["memory_id"] for row in found["review_item"]] == ["srv1"]
    assert review_queue.get(seeded, "real-1") is not None


def test_bad_ids_widens_the_scan(seeded) -> None:
    found = purge_test_data._scan_sqlite(seeded, bad_ids=True)

    assert {row["memory_id"] for row in found["review_item"]} == {"srv1", "real-1"}


def test_apply_removes_only_what_the_scan_found(seeded) -> None:
    found = purge_test_data._scan_sqlite(seeded, bad_ids=False)

    removed = purge_test_data._apply_sqlite(seeded, found)

    assert removed == 1
    assert review_queue.get(seeded, "srv1") is None
    assert review_queue.get(seeded, "real-1") is not None


def test_scan_tolerates_a_database_without_the_queue_tables(tmp_path) -> None:
    database = tmp_path / "empty.sqlite"
    sqlite3.connect(database).close()
    found = purge_test_data._scan_sqlite(database, bad_ids=True)

    assert found == {
        "review_item": [],
        "review_archive": [],
        "distill_queue": [],
        "retrieval_gap": [],
    }
