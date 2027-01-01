"""队列行指向的点已经不在库里时的行为。

背景：`fakes.world` 曾经没有隔离 `BACKUP_HISTORY_DB`，跑测试那台机器的活库里
留下过 `srv1` / `srv2` / `sum1` 三条假记忆。它们是残留的队列行——正文取不到，
采纳和驳回都会报 `memory not found`，页面上永远点不动，只能等 TTL 归档。
这里钉住三件事：非 UUID 的 id 不去问 Qdrant、驳回能在点已消失时把行结掉、
采纳仍然明确失败。
"""

from __future__ import annotations

import logging
import sqlite3

import pytest

from app import ai_memory_runtime as rt
from app import review_api, review_queue
from tests.fakes import World

NOW = "2026-12-13T05:03:00+00:00"


@pytest.fixture()
def review_db(world: World, monkeypatch: pytest.MonkeyPatch, tmp_path) -> str:
    database = tmp_path / "reviews.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    review_queue.enqueue(
        database,
        tool="distill",
        memory_id="srv1",
        user_id="global",
        project="",
    )
    return "srv1"


def _status(path, memory_id: str) -> str:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT status FROM review_item WHERE memory_id = ?", (memory_id,)
        ).fetchone()[0]
    finally:
        connection.close()


def test_reject_settles_a_row_whose_point_is_gone(review_db: str) -> None:
    code, payload = review_api.decide({"memory_id": review_db, "decision": "reject"})
    assert code == 200
    assert payload["status"] == "rejected"
    assert payload["gone"] is True
    assert _status(rt.BACKUP_HISTORY_DB, review_db) == "rejected"


def test_accept_still_fails_when_the_point_is_gone(review_db: str) -> None:
    code, payload = review_api.decide({"memory_id": review_db, "decision": "accept"})
    assert code == 404
    assert payload["error"] == "memory not found"
    # 采纳要清 staging，点都没了就无从清起，行必须留在 pending
    assert _status(rt.BACKUP_HISTORY_DB, review_db) == "pending"


def test_ids_that_qdrant_would_reject_never_reach_it() -> None:
    bad = ["", "  ", "srv1", "sum1", "not-a-uuid", "1-2-3-4-5"]
    good = ["092d72e5-096c-40a4-9ce2-5b54242bb4c3", "42"]
    assert [value for value in bad if rt.usable_point_id(value)] == []
    assert all(rt.usable_point_id(value) for value in good)


def test_batch_load_drops_bad_ids_instead_of_failing_the_whole_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Boom:
        def retrieve(self, **_kwargs):  # pragma: no cover - 脏 id 不该走到这里
            raise AssertionError("retrieve 不该收到无法解析的 id")

    from app import dashboard

    monkeypatch.setattr(rt, "QDRANT_CLIENT", Boom())
    # 整页正文靠逐个 /dashboard/memories/<id> 取，脏 id 必须当场 404
    assert dashboard._memory("srv1") == (404, {"ok": False, "error": "memory not found"})


class _Point:
    def __init__(self, point_id: str) -> None:
        self.id = point_id
        self.payload = {"data": "x"}


def test_batch_retry_keeps_good_ids_when_one_cannot_be_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一条脏 id 会把整批 retrieve 打成 400，重试要保住别的行。"""

    class Picky:
        def retrieve(self, ids=None, **_kwargs):
            if len(ids) > 1:
                raise RuntimeError("value srv1 is not a valid point ID")
            if ids == ["good"]:
                return [_Point("good")]
            raise RuntimeError("value srv1 is not a valid point ID")

    monkeypatch.setattr(rt, "QDRANT_CLIENT", Picky())
    assert list(rt._load_points(["good", "srv1"])) == ["good"]


def _qdrant_typed(client: object) -> object:
    """Make a stub look like the live Qdrant client to `_load_point`."""
    type(client).__module__ = "qdrant_client.qdrant_client"
    return client


def test_qdrant_client_skips_topic_card_id_without_retrieve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Boom:
        def retrieve(self, **_kwargs):  # pragma: no cover - 主题卡任务 id 不该走到这里
            raise AssertionError("retrieve 不该收到 topic_card:fact")

    monkeypatch.setattr(rt, "QDRANT_CLIENT", _qdrant_typed(Boom()))
    assert rt._load_point("topic_card:fact") is None


def test_qdrant_client_still_retrieves_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    wanted = "092d72e5-096c-40a4-9ce2-5b54242bb4c3"
    seen: list[list[str]] = []

    class Ok:
        def retrieve(self, ids=None, **_kwargs):
            seen.append(list(ids or []))
            return [_Point(wanted)]

    monkeypatch.setattr(rt, "QDRANT_CLIENT", _qdrant_typed(Ok()))
    point = rt._load_point(wanted)
    assert point is not None
    assert point.id == wanted
    assert seen == [[wanted]]


def test_qdrant_retrieve_failure_still_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    wanted = "092d72e5-096c-40a4-9ce2-5b54242bb4c3"

    class Down:
        def retrieve(self, **_kwargs):
            raise RuntimeError("qdrant is down")

    monkeypatch.setattr(rt, "QDRANT_CLIENT", _qdrant_typed(Down()))
    with caplog.at_level(logging.ERROR, logger="ai-memory-mcp"):
        assert rt._load_point(wanted) is None
    assert f"point retrieve failed for {wanted}" in caplog.text
