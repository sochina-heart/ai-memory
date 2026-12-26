"""共享页预算、库盘点、日终分段和页面旋钮。

清理、工作流复查、日终总结和库盘点共用一套页预算，游标停在取满的那一页开头；
盘点没走完时看板继续实时滚动。这里不连真 Qdrant、不调模型，控制台密钥库都用
临时文件。
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import (
    collection_scan,
    dashboard,
    memory_health,
    schedule_plan,
    schedule_state,
    secret_store,
)
from tests import marks
from tests.fakes import World

ALICE = marks.test_user("alice")
FAR = float("inf")
KEY = "wrapping-key-for-tests"

# reload_operator_switches 会改写这些全局量；热加载用例结束后整份还原。
_RUNTIME_GLOBALS = (
    "REVIEW_GATE",
    "REVIEW_SCOPE",
    "REVIEW_TTL_HOURS",
    "TRIAGE",
    "TRIAGE_INTERVAL",
    "TRIAGE_BUCKETS",
    "TRIAGE_LIMIT",
    "RERANK_BUCKET_LEARN",
    "TRUST_DEFAULT",
    "TRUST_LOW",
    "TRUST_HIGH",
    "GAP_COSINE_MIN",
    "GAP_RRF_MIN",
    "GAP_KEEP_DAYS",
    "EVOLVE",
    "DAILY_SUMMARY",
    "COLD",
    "PURGE",
    "SUMMARY_AT",
    "BACKFILL_INTERVAL",
    "EVOLVE_INTERVAL",
    "COLD_INTERVAL",
    "PURGE_INTERVAL",
    "WORKFLOW_REVIEW_SWEEP",
    "WORKFLOW_REVIEW_SWEEP_INTERVAL",
    "WORKFLOW_REVIEW_TTL_DAYS",
    "WORKFLOW_REVIEW_BATCH",
    "SCAN_PAGE",
    "SCAN_PAGES",
    "SCAN_GAP",
    "TALLY",
    "TALLY_INTERVAL",
    "LOG_LEVEL",
    "WRITE_LOCK_TIMEOUT",
    "WRITE_LOCK_WARN_S",
    "HYBRID_RRF_K",
    "HYBRID_W_DENSE",
    "HYBRID_W_BM25",
    "HYBRID_W_ENTITY",
    "MMR_LAMBDA",
    "DENSE_MIN_SCORE",
    "ABSTAIN_COSINE_MIN",
    "MAX_QUERY_CHARS",
    "HYBRID_ENABLED",
    "HYBRID_POOL",
    "HYBRID_MAX_POOL",
    "HYBRID_MAX_SCOPES",
    "BM25_CJK_UNIGRAM",
    "DEDUPE_ENABLED",
    "DEDUPE_COSINE",
    "CORE_MAX_CHARS",
    "EMBED_CACHE_TTL",
    "SUMMARY_MAX_ITEMS",
    "SUMMARY_MAX_SCOPES",
    "BRIEF_CACHE_TTL",
    "BRIEF_CACHE_MAX",
    "BRIEF_HALF_LIFE_DAYS",
    "ACCESS_HALF_LIFE",
)


@pytest.fixture()
def restore_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    saved_environ = dict(os.environ)
    for name in _RUNTIME_GLOBALS:
        monkeypatch.setattr(rt, name, getattr(rt, name))
    monkeypatch.setattr(bg, "_tally_next", bg._tally_next)
    monkeypatch.setattr(bg, "_workflow_review_next", bg._workflow_review_next)
    monkeypatch.setattr(rt.ACTIVITY, "enabled", rt.ACTIVITY.enabled)
    monkeypatch.setattr(rt.HYBRID_CACHE, "_ttl", rt.HYBRID_CACHE._ttl)
    monkeypatch.setattr(rt.logger, "level", rt.logger.level)
    yield
    os.environ.clear()
    os.environ.update(saved_environ)


@pytest.fixture()
def secret_store_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, restore_runtime: None
) -> Path:
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file = tmp_path / "secrets.key"
    key_file.write_text(f"{KEY}\n", encoding="utf-8")
    key_file.chmod(0o600)
    return tmp_path / "secrets.sqlite"


def _open_store(database: Path) -> secret_store.SecretStore:
    return secret_store.SecretStore.open(database, KEY)


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _yesterday() -> date:
    return (datetime.now().astimezone() - timedelta(days=1)).date()


def _local_noon(day: date) -> str:
    tz = datetime.now().astimezone().tzinfo
    assert tz is not None
    return datetime.combine(day, datetime.min.time().replace(hour=12), tzinfo=tz).isoformat()


# --- 一、共享页预算 ---------------------------------------------------------


def test_scan_budget_defaults_when_the_keys_are_unset(
    monkeypatch: pytest.MonkeyPatch, restore_runtime: None
) -> None:
    for name in (
        "AI_MEMORY_SCAN_PAGE",
        "AI_MEMORY_SCAN_PAGES",
        "AI_MEMORY_SCAN_GAP",
        "AI_MEMORY_TALLY",
        "AI_MEMORY_TALLY_INTERVAL",
    ):
        monkeypatch.delenv(name, raising=False)

    rt.reload_operator_switches()

    assert rt.SCAN_PAGE == 256
    assert rt.SCAN_PAGES == 4
    assert rt.SCAN_GAP == 2
    assert rt.TALLY is True
    assert rt.TALLY_INTERVAL == 3600


# --- 一、清理（purge）的页预算 ----------------------------------------------


def _old_superseded(world: World, point_id: str) -> str:
    return world.add(
        point_id,
        f"superseded memory {point_id}",
        user_id=ALICE,
        superseded_by="live",
        invalid_at=_days_ago(400),
    )


def _young_superseded(world: World, point_id: str) -> str:
    return world.add(
        point_id,
        f"young superseded memory {point_id}",
        user_id=ALICE,
        superseded_by="live",
        invalid_at=_days_ago(10),
    )


def test_purge_keeps_the_page_start_when_the_limit_is_filled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "PURGE", True)
    monkeypatch.setattr(rt, "SCAN_PAGE", 2)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    _old_superseded(world, "gone1")
    _old_superseded(world, "gone2")

    first = bg._purge_pass(1)

    assert first.taken == 1
    assert first.wrapped is False
    assert "gone1" not in world.points
    assert "gone2" in world.points
    assert "purge" not in rt._SCAN_CURSORS

    second = bg._purge_pass(1)

    assert second.taken == 1
    assert second.wrapped is True
    assert "gone2" not in world.points


def test_purge_advances_to_the_next_page_after_a_whole_page_of_skips(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "PURGE", True)
    monkeypatch.setattr(rt, "SCAN_PAGE", 2)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    _young_superseded(world, "young1")
    _young_superseded(world, "young2")
    _old_superseded(world, "old1")

    first = bg._purge_pass(4)

    assert first.taken == 0
    assert first.wrapped is False
    assert rt._SCAN_CURSORS["purge"] == 2

    second = bg._purge_pass(4)

    assert second.taken == 1
    assert second.wrapped is True
    assert "old1" not in world.points
    assert "purge" not in rt._SCAN_CURSORS


def test_purge_keeps_the_cursor_when_scroll_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "PURGE", True)
    monkeypatch.setattr(rt, "SCAN_PAGE", 2)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    rt._SCAN_CURSORS["purge"] = 7
    world.qdrant.fail_scroll = True

    result = bg._purge_pass(3)

    assert result.taken == 0
    assert result.failed is True
    assert rt._SCAN_CURSORS["purge"] == 7


def _purge_tick(
    monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> tuple[float, float, float, float, bool]:
    """One maintenance turn with only purge due."""

    def purge_pass(limit: int = rt.PURGE_BATCH) -> Any:
        del limit
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(rt, "PURGE", True)
    monkeypatch.setattr(rt, "EVOLVE", False)
    monkeypatch.setattr(rt, "COLD", False)
    monkeypatch.setattr(rt, "TALLY", False)
    monkeypatch.setattr(bg, "_workflow_review_next", FAR)
    monkeypatch.setattr(bg, "_purge_pass", purge_pass)
    return bg._run_due_maintenance(
        next_backfill=FAR,
        next_evolve=FAR,
        next_cold=FAR,
        next_purge=0.0,
    )


def test_purge_maintenance_waits_the_job_interval_after_a_full_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    stamps = _purge_tick(monkeypatch, collection_scan.Pass(2, True, False, 1))

    assert stamps[3] == pytest.approx(
        started + rt.PURGE_INTERVAL + schedule_plan.stagger_seconds("purge"), abs=5
    )
    assert stamps[4] is True
    latest = schedule_state.snapshot()["purge"][0]
    assert latest["text"] == "清理 2 条"
    assert latest["ok"] is True


def test_purge_maintenance_resumes_after_the_scan_gap(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    stamps = _purge_tick(monkeypatch, collection_scan.Pass(2, False, False, 1))

    assert stamps[3] == pytest.approx(started + rt.SCAN_GAP, abs=5)
    assert stamps[4] is True
    assert schedule_state.snapshot()["purge"][0]["text"] == "清理 2 条 · 续扫"


def test_purge_maintenance_retries_after_five_minutes_on_a_failed_scroll(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    stamps = _purge_tick(monkeypatch, collection_scan.Pass(0, False, True, 1))

    assert stamps[3] == pytest.approx(started + 300, abs=5)
    latest = schedule_state.snapshot()["purge"][0]
    assert latest["text"] == "清理失败"
    assert latest["ok"] is False


def test_purge_maintenance_still_waits_an_hour_when_the_pass_raises(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = time.monotonic()
    stamps = _purge_tick(monkeypatch, RuntimeError("purge blew up"))

    assert stamps[3] == pytest.approx(started + 3600, abs=5)
    latest = schedule_state.snapshot()["purge"][0]
    assert latest["text"] == "清理失败"
    assert latest["ok"] is False


# --- 二、清理与复查的过滤 ---------------------------------------------------


def test_purge_reads_past_a_thousand_plain_points(world: World) -> None:
    for index in range(1000):
        world.add(f"plain{index}", f"plain memory {index}", user_id=ALICE)
    _old_superseded(world, "gone")

    result = bg._purge_pass(4)

    assert result.taken == 1
    assert world.qdrant.scrolls == 1
    assert "gone" not in world.points


def test_purge_removes_a_long_expired_point_and_keeps_unmarked_ones(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "PURGE", True)
    expired = (datetime.now(UTC) - timedelta(days=400)).date().isoformat()
    world.add("expired1", "expired memory", user_id=ALICE, expiration_date=expired)
    world.add("plain1", "still active memory", user_id=ALICE)

    result = bg._purge_pass(10)

    assert result.taken == 1
    assert "expired1" not in world.points
    assert "plain1" in world.points


def _review_mark(world: World, point_id: str, *, days: float = 31) -> str:
    return world.add(
        point_id,
        f"workflow memory {point_id}",
        user_id=ALICE,
        category="workflow",
        workflow_review="recheck",
        workflow_review_at=_days_ago(days),
    )


def test_workflow_sweep_reads_past_a_thousand_unmarked_points(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP", True)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_TTL_DAYS", 30)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_BATCH", 64)
    for index in range(1000):
        world.add(f"plain{index}", f"plain memory {index}", user_id=ALICE)
    _review_mark(world, "old1")

    stats = bg._sweep_workflow_review()

    assert stats == {
        "scanned": 1,
        "cleared_recheck": 1,
        "promoted": 0,
        "cleared_pending": 0,
    }
    assert world.qdrant.scrolls == 1
    assert "workflow_review" not in world.points["old1"]


def test_workflow_sweep_counts_young_marks_and_clears_old_ones(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP", True)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_TTL_DAYS", 30)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_BATCH", 1)
    _review_mark(world, "young1", days=5)
    _review_mark(world, "old1", days=40)

    stats, result = bg._workflow_pass()

    assert stats["scanned"] == 2
    assert stats["cleared_recheck"] == 1
    assert result.wrapped is True
    assert world.points["young1"]["workflow_review"] == "recheck"
    assert "workflow_review" not in world.points["old1"]


def test_workflow_sweep_takes_one_while_the_write_lock_is_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP", True)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_TTL_DAYS", 30)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_BATCH", 1)
    _review_mark(world, "old1", days=40)
    _review_mark(world, "old2", days=41)

    assert rt.WRITE_LOCK.acquire(blocking=False)
    try:
        stats, result = bg._workflow_pass()
    finally:
        rt.WRITE_LOCK.release()

    assert result.taken == 1
    assert stats["cleared_recheck"] == 0
    assert world.points["old1"]["workflow_review"] == "recheck"
    assert world.points["old2"]["workflow_review"] == "recheck"


# --- 三、日终总结的分段 -----------------------------------------------------


def _summary_point(world: World, point_id: str, text: str, day: date) -> str:
    return world.add(point_id, text, user_id=ALICE, created_at=_local_noon(day))


def test_summary_slice_waits_for_the_cursor_to_round_before_the_model(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = _yesterday()
    _summary_point(world, "s1", "先把迁移跑完", day)
    _summary_point(world, "s2", "再重启网关", day)
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    calls: list[str] = []
    monkeypatch.setattr(
        rt, "_llm_summary", lambda prompt, system=None, **kwargs: calls.append(prompt) or ""
    )

    assert bg._summary_slice(day) == (False, False, None)
    assert calls == []

    finished, failed, result = bg._summary_slice(day)

    assert (finished, failed) == (True, False)
    assert len(calls) == 1
    assert result is not None
    assert result["ok"] is True


def test_summary_slice_keeps_folded_buckets_and_resumes_the_failed_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = _yesterday()
    for index in range(3):
        _summary_point(world, f"s{index}", f"memory {index}", day)
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 2)
    folded: list[int] = []
    monkeypatch.setattr(
        bg,
        "_commit_summary",
        lambda day, batches: (
            folded.append(sum(len(batch["items"]) for batch in batches)) or {"ok": True, "count": 0}
        ),
    )
    original = world.qdrant.scroll
    calls = {"n": 0}

    def flaky(**kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("qdrant is down")
        return original(**kwargs)

    monkeypatch.setattr(world.qdrant, "scroll", flaky)

    assert bg._summary_slice(day) == (False, True, None)
    assert bg._summary_walk_buckets is not None
    assert sum(len(bucket["items"]) for bucket in bg._summary_walk_buckets.values()) == 1
    assert rt._SCAN_CURSORS["summary"] == 1

    offsets: list[Any] = []

    def healthy(**kwargs: Any) -> Any:
        offsets.append(kwargs.get("offset"))
        return original(**kwargs)

    monkeypatch.setattr(world.qdrant, "scroll", healthy)
    monkeypatch.setattr(rt, "SCAN_PAGES", 4)

    finished, failed, _result = bg._summary_slice(day)

    assert (finished, failed) == (True, False)
    assert offsets == [1, 2]
    assert folded == [3]


def test_manual_summary_still_reads_the_whole_day_in_one_go(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = _yesterday()
    _summary_point(world, "s1", "先把迁移跑完", day)
    _summary_point(world, "s2", "再重启网关", day)
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    monkeypatch.setattr(
        rt, "_llm_summary", lambda prompt, system=None, **kwargs: "迁移和网关都已经跑通。"
    )

    result = bg.run_schedule_now("summary")

    assert result == {"ok": True, "text": f"{day.isoformat()} 存 1 条"}
    assert "续扫" not in result["text"]


def test_summary_reset_drops_the_walk_and_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bg, "_summary_walk_day", date(2026, 1, 1))
    monkeypatch.setattr(bg, "_summary_walk_buckets", {"alice": {"items": []}})
    rt._SCAN_CURSORS["summary"] = 3

    bg._summary_reset()

    assert bg._summary_walk_day is None
    assert bg._summary_walk_buckets is None
    assert "summary" not in rt._SCAN_CURSORS


# --- 四、库盘点快照 ---------------------------------------------------------


def _publish(world: World) -> dict[str, Any]:
    for _ in range(10):
        finished, failed, _pages = collection_scan.tally_slice()
        assert failed is False
        if finished:
            snapshot = collection_scan.published()
            assert snapshot is not None
            return snapshot
    raise AssertionError("tally did not finish")


def test_a_partial_tally_leaves_the_dashboard_on_live_scrolls(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    world.add("a1", "alpha memory", user_id=ALICE, project="alpha")
    world.add("b1", "beta memory", user_id=ALICE, project="beta")

    assert collection_scan.tally_slice() == (False, False, 1)
    assert collection_scan.published() is None

    status, payload = dashboard._projects()

    assert status == 200
    assert [row["project"] for row in payload["projects"]] == ["alpha", "beta"]
    assert "as_of" not in payload


def test_a_finished_tally_freezes_every_dashboard_reader(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    world.add("a1", "alpha memory", user_id=ALICE, project="alpha")
    world.add("b1", "beta memory", user_id=ALICE, project="beta")

    snapshot = _publish(world)
    at = snapshot["at"]
    for section in ("health", "feedback", "workflows", "projects"):
        assert snapshot[section]["as_of"] == at

    world.add("late", "gamma memory", user_id=ALICE, project="gamma")
    scrolls = world.qdrant.scrolls
    for reader in (
        dashboard._projects,
        dashboard._memory_board,
        dashboard._feedback,
        dashboard._workflows,
    ):
        status, payload = reader()
        assert status == 200
        assert payload["as_of"] == at
    assert world.qdrant.scrolls == scrolls

    _status, projects = dashboard._projects()
    assert [row["project"] for row in projects["projects"]] == ["alpha", "beta"]


def test_memory_health_keeps_counting_the_live_library(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    world.add("a1", "alpha memory", user_id=ALICE)
    world.add("b1", "beta memory", user_id=ALICE)

    _publish(world)
    world.add("late", "gamma memory", user_id=ALICE)

    health = memory_health.scan()

    assert health["never_accessed"] == 3
    assert "as_of" not in health


def test_the_tally_skips_cold_staging_but_lists_uppercase_workflows(
    world: World,
) -> None:
    world.add(
        "cold1",
        "cold staged memory",
        user_id=ALICE,
        staging=True,
        staging_reason="low_trust",
        storage_tier="cold",
    )
    world.add("wf1", "workflow memory", user_id=ALICE, category="Workflow")

    snapshot = _publish(world)

    assert snapshot["health"]["staging"] == {"total": 0, "by_reason": {}}
    assert [row["id"] for row in snapshot["workflows"]["workflows"]] == ["wf1"]


def test_a_failed_tally_keeps_what_it_already_folded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 2)
    world.add("p1", "first memory", user_id=ALICE)
    world.add("p2", "second memory", user_id=ALICE)
    original = world.qdrant.scroll
    calls = {"n": 0}

    def flaky(**kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("qdrant is down")
        return original(**kwargs)

    monkeypatch.setattr(world.qdrant, "scroll", flaky)

    assert collection_scan.tally_slice() == (False, True, 1)
    assert collection_scan.published() is None

    monkeypatch.setattr(world.qdrant, "scroll", original)

    finished, failed, _pages = collection_scan.tally_slice()

    assert (finished, failed) == (True, False)
    snapshot = collection_scan.published()
    assert snapshot is not None
    assert snapshot["health"]["never_accessed"] == 2


def test_manual_tally_reports_partial_and_finished(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    world.add("p1", "first memory", user_id=ALICE)
    world.add("p2", "second memory", user_id=ALICE)

    assert bg.run_schedule_now("tally") == {"ok": True, "text": "续扫 1 页"}
    assert bg.run_schedule_now("tally") == {"ok": True, "text": "盘点完成"}

    world.qdrant.fail_scroll = True

    assert bg.run_schedule_now("tally") == {"ok": False, "text": "盘点失败"}


def test_tally_maintenance_reports_progress_and_its_interval(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "TALLY", True)
    monkeypatch.setattr(rt, "EVOLVE", False)
    monkeypatch.setattr(rt, "COLD", False)
    monkeypatch.setattr(rt, "PURGE", False)
    monkeypatch.setattr(bg, "_workflow_review_next", FAR)
    monkeypatch.setattr(rt, "SCAN_PAGE", 1)
    monkeypatch.setattr(rt, "SCAN_PAGES", 1)
    world.add("p1", "first memory", user_id=ALICE)
    world.add("p2", "second memory", user_id=ALICE)

    def tick() -> tuple[float, float, float, float, bool]:
        monkeypatch.setattr(bg, "_tally_next", 0.0)
        return bg._run_due_maintenance(
            next_backfill=FAR,
            next_evolve=FAR,
            next_cold=FAR,
            next_purge=FAR,
        )

    started = time.monotonic()
    ran = tick()[4]

    assert ran is True
    assert bg._tally_next == pytest.approx(started + rt.SCAN_GAP, abs=5)
    assert schedule_state.snapshot()["tally"][0]["text"] == "续扫 1 页"

    started = time.monotonic()
    tick()

    assert bg._tally_next == pytest.approx(
        started + rt.TALLY_INTERVAL + schedule_plan.stagger_seconds("tally"), abs=5
    )
    assert schedule_state.snapshot()["tally"][0]["text"] == "盘点完成"

    world.qdrant.fail_scroll = True
    started = time.monotonic()
    tick()

    assert bg._tally_next == pytest.approx(started + 300, abs=5)
    latest = schedule_state.snapshot()["tally"][0]
    assert latest["text"] == "盘点失败"
    assert latest["ok"] is False


# --- 五、页面上的旋钮 -------------------------------------------------------


def test_the_four_jobs_carry_the_scan_knobs(world: World) -> None:
    status, payload = dashboard._schedules_read()

    assert status == 200
    jobs = {job["key"]: job for job in payload["jobs"]}
    for key in ("purge", "workflow_review", "tally", "summary"):
        names = {field["name"] for field in jobs[key]["fields"]}
        assert {"scan_page", "scan_pages", "scan_gap"} <= names
    tally = jobs["tally"]
    assert tally["switch"] == "tally"
    assert tally["label"] == "库盘点"
    assert tally["enabled"] is False
    assert "每轮 4×256" in tally["cadence"]
    assert "每轮 4×256" in jobs["summary"]["cadence"]

    fields = {field.name: field for field in secret_store.KINDS["runtime"].public}
    for name in ("scan_page", "scan_pages", "scan_gap", "tally", "tally_interval"):
        assert fields[name].group == "定时任务"


def test_saving_the_scan_budget_lands_without_a_restart(
    world: World,
    secret_store_paths: Path,
) -> None:
    store = _open_store(secret_store_paths)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, payload = dashboard._schedules_config(
        {
            "key": "purge",
            "values": {"scan_page": 64, "scan_pages": 2, "scan_gap": 0},
        }
    )

    assert status == 200
    assert payload["restart_required"] is False
    assert "apply_error" not in payload
    assert (rt.SCAN_PAGE, rt.SCAN_PAGES, rt.SCAN_GAP) == (64, 2, 0)
    tally = next(job for job in payload["jobs"] if job["key"] == "tally")
    assert tally["values"]["scan_page"] == 64
    assert tally["values"]["scan_pages"] == 2
    assert tally["values"]["scan_gap"] == 0


def test_out_of_range_scan_knobs_keep_the_runtime_as_it_was(
    world: World,
    secret_store_paths: Path,
) -> None:
    store = _open_store(secret_store_paths)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    cases = (
        ("purge", {"scan_page": 31}, "不能小于 32"),
        ("purge", {"scan_page": 1025}, "不能大于 1024"),
        ("tally", {"scan_pages": 0}, "不能小于 1"),
        ("tally", {"scan_pages": 33}, "不能大于 32"),
        ("workflow_review", {"scan_gap": -1}, "不能小于 0"),
        ("summary", {"scan_gap": 301}, "不能大于 300"),
        ("tally", {"tally_interval": 299}, "不能小于 300"),
        ("tally", {"tally_interval": 86401}, "不能大于 86400"),
    )
    for key, values, needle in cases:
        before = (rt.SCAN_PAGE, rt.SCAN_PAGES, rt.SCAN_GAP, rt.TALLY_INTERVAL)
        status, payload = dashboard._schedules_config({"key": key, "values": values})
        assert status == 400, (key, values, payload)
        assert needle in payload["error"], (key, values, payload)
        assert (rt.SCAN_PAGE, rt.SCAN_PAGES, rt.SCAN_GAP, rt.TALLY_INTERVAL) == before
