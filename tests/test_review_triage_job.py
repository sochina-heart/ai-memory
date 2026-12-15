"""Triage pass: queue reading, corpus indexing, bucket counts, and apply."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import policy, review_queue
from app import review_triage_job as job
from tests.fakes import World

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)
SUMMARY = "2026-12-12 的 workbuddy 记录集中在 WSL 环境调整与工具链排障，没有新增功能"
FACT = "前端部署到 服务器 统一用 scripts/deploy-frontend.sh，私钥走 SSH_KEY 环境变量"
COMMAND = "/srv/<deploy-user>/data/document/ai-memory"


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    fake = World()
    monkeypatch.setattr(rt, "QDRANT_CLIENT", fake.qdrant)
    monkeypatch.setattr(rt, "COLLECTION", "ai-memory")
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "reviews.sqlite")
    return fake


def _queue(memory_id: str, *, tool: str = "absorb", payload: dict | None = None) -> None:
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool=tool,
        memory_id=memory_id,
        user_id="project:abc",
        project="demo",
        now=NOW,
    )
    if payload is not None:
        payload.setdefault("user_id", "project:abc")
        rt.QDRANT_CLIENT.world.points[memory_id] = payload


def test_pass_buckets_rows_and_writes_a_report(world: World, tmp_path: Path) -> None:
    _queue(
        "s1",
        tool="summary",
        payload={"source": "daily_summary", "category": "summary", "data": SUMMARY},
    )
    _queue("f1", payload={"category": "fact", "data": FACT})
    _queue("c1", payload={"category": "fact", "data": COMMAND})
    _queue("m1")  # no point behind it

    result = job.run(dry_run=True, directory=tmp_path / "reports")

    assert result["pending"] == 4
    assert result["counts"] == {"accept": 1, "reject": 2, "suggest": 1, "hold": 0}
    assert result["applied"] == {}
    report = Path(result["report"])
    assert report.is_file()
    assert "## accept（1）" in report.read_text(encoding="utf-8")


def test_visible_corpus_skips_staged_and_hidden_points(world: World) -> None:
    for point_id, extra in (
        ("v1", {}),
        ("s1", {"staging": True}),
        ("h1", {"invalid_at": "2026-12-01T00:00:00+00:00"}),
    ):
        world.points[point_id] = {"user_id": "project:abc", "data": FACT, **extra}

    corpus = job.visible_corpus(["project:abc"])

    assert corpus["count"] == 1
    assert list(corpus["digest"].values()) == ["v1"]


def test_exact_duplicate_of_a_visible_memory_rejects(world: World) -> None:
    world.points["v1"] = {"user_id": "project:abc", "data": FACT}
    _queue("f1", payload={"category": "fact", "data": FACT})

    result = job.run(dry_run=True, directory=Path(rt.BACKUP_HISTORY_DB).parent / "reports")

    assert result["counts"] == {"accept": 0, "reject": 1, "suggest": 0, "hold": 0}
    records = (Path(rt.BACKUP_HISTORY_DB).parent / "reports").glob("triage-*.json")
    payload = next(iter(records)).read_text(encoding="utf-8")
    assert "duplicate_exact" in payload


def test_triage_runs_once_per_day(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app import ai_memory_background as bg

    state = tmp_path / "triage-state.json"
    monkeypatch.setattr(bg, "_triage_state_path", lambda: state)
    monkeypatch.setattr(rt, "TRIAGE_CLOCK", (4, 30))
    before = datetime(2026, 12, 13, 4, 29, tzinfo=UTC)
    after = datetime(2026, 12, 13, 4, 31, tzinfo=UTC)

    assert not bg._triage_due(before)
    assert bg._triage_due(after)
    state.write_text('{"last_run": "2026-12-13"}', encoding="utf-8")
    assert not bg._triage_due(after)
    next_day = datetime(2026, 12, 14, 4, 31, tzinfo=UTC)
    assert bg._triage_due(next_day)


def test_parse_clock_and_buckets_fall_back_instead_of_raising() -> None:
    assert policy.parse_clock("04:30", (0, 0)) == (4, 30)
    assert policy.parse_clock("23:59", (0, 0)) == (23, 59)
    assert policy.parse_clock("24:10", (1, 1)) == (1, 1)
    assert policy.parse_clock("half past four", (1, 1)) == (1, 1)
    assert policy.parse_clock("", (1, 1)) == (1, 1)
    assert policy.parse_triage_buckets("reject, accept ,bogus") == ("reject", "accept")
    assert policy.parse_triage_buckets("") == ("reject", "accept")
    assert policy.parse_triage_buckets("suggest") == ("suggest",)
