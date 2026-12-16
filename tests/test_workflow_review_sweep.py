"""工作流复查清理与冷藏暂存计数。

功能在 app/。这里只用内存 SQLite 和 fake Qdrant，不连真 Qdrant、不调模型。
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import ai_memory_background as bg
from app import ai_memory_reflect as reflect
from app import ai_memory_runtime as rt
from app import dashboard, memory_health, policy, schedule_state, secret_store
from tests.fakes import Point, World

TEXT = "部署流程：先跑迁移，再重启网关"
_KEY = "wrapping-key-for-tests"
_FAR = float("inf")

_ENV_KEYS = (
    "AI_MEMORY_WORKFLOW_REVIEW_SWEEP",
    "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL",
    "AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS",
    "AI_MEMORY_WORKFLOW_REVIEW_BATCH",
)

# apply_live_config("runtime") 会把没保存的键从环境里拿掉，reload 随之把所有
# 全局改回代码默认值。用例结束后逐项还原，别把默认值漏给后面的用例。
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
def restore_runtime(monkeypatch: pytest.MonkeyPatch):
    """热加载写环境变量、改写模块全局，结束后整份还原。"""
    saved_environ = dict(os.environ)
    for name in _RUNTIME_GLOBALS:
        monkeypatch.setattr(rt, name, getattr(rt, name))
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
    """临时密钥库。open_default 读环境里的路径和密钥文件。"""
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file = tmp_path / "secrets.key"
    key_file.write_text(f"{_KEY}\n", encoding="utf-8")
    key_file.chmod(0o600)
    return tmp_path / "secrets.sqlite"


@pytest.fixture()
def sweep(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """只让工作流复查这一项到期；其它维护任务先关掉。"""
    monkeypatch.setattr(rt, "COLLECTION", "ai-memory")
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP", True)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP_INTERVAL", 86400)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_TTL_DAYS", 30)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_BATCH", 64)
    monkeypatch.setattr(rt, "EVOLVE", False)
    monkeypatch.setattr(rt, "DAILY_SUMMARY", False)
    monkeypatch.setattr(rt, "COLD", False)
    monkeypatch.setattr(rt, "PURGE", False)
    monkeypatch.setattr(bg, "_workflow_review_next", 0.0)
    return world


def _open_store(database: Path) -> secret_store.SecretStore:
    return secret_store.SecretStore.open(database, _KEY)


def _maintenance(**overrides: float):
    """跑一拍维护：没有覆盖的任务都排到很久以后。"""
    stamps = {
        "next_backfill": _FAR,
        "next_evolve": _FAR,
        "next_cold": _FAR,
        "next_purge": _FAR,
    }
    stamps.update(overrides)
    return bg._run_due_maintenance(**stamps)


def _reviewed(
    world: World,
    point_id: str = "p1",
    *,
    mark: str = "recheck",
    days: float = 31,
    **extra,
) -> str:
    stamp = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    world.add(
        point_id,
        TEXT,
        category="workflow",
        workflow_review=mark,
        workflow_review_at=stamp,
        **extra,
    )
    return point_id


# --- 默认值与热加载 ---------------------------------------------------------


def test_defaults_when_the_four_switches_are_unset(
    monkeypatch: pytest.MonkeyPatch, restore_runtime: None
) -> None:
    for name in _ENV_KEYS:
        monkeypatch.delenv(name, raising=False)

    rt.reload_operator_switches()

    assert rt.WORKFLOW_REVIEW_SWEEP is True
    assert rt.WORKFLOW_REVIEW_SWEEP_INTERVAL == 86400
    assert rt.WORKFLOW_REVIEW_TTL_DAYS == 30
    assert rt.WORKFLOW_REVIEW_BATCH == 64


def test_the_schedules_page_shows_the_job_and_its_knobs(sweep: World) -> None:
    status, payload = dashboard._schedules_read()

    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "workflow_review")
    assert job["switch"] == "workflow_review_sweep"
    assert job["enabled"] is True
    assert job["values"] == {
        "workflow_review_sweep_interval": 86400,
        "workflow_review_ttl_days": 30,
        "workflow_review_batch": 64,
        "scan_page": 256,
        "scan_pages": 4,
        "scan_gap": 2,
    }
    views = {field["name"]: field for field in job["fields"]}
    for name, low, high in (
        ("workflow_review_sweep_interval", 3600, 31622400),
        ("workflow_review_ttl_days", 1, 3650),
        ("workflow_review_batch", 1, 1024),
    ):
        assert (views[name]["low"], views[name]["high"]) == (low, high)
    assert "工作流复查" in job["label"]
    assert "超过 30 天" in job["cadence"]
    assert "每轮 4×256" in job["cadence"]


def test_the_runtime_kind_lists_the_four_workflow_fields() -> None:
    spec = secret_store.KINDS["runtime"]
    fields = {field.name: field for field in spec.public}

    assert fields["workflow_review_sweep"].input == "bool"
    assert fields["workflow_review_sweep"].group == "定时任务"
    for name, low, high in (
        ("workflow_review_sweep_interval", 3600, 31622400),
        ("workflow_review_ttl_days", 1, 3650),
        ("workflow_review_batch", 1, 1024),
    ):
        field = fields[name]
        assert field.input == "int"
        assert (field.low, field.high) == (low, high)
        assert field.group == "定时任务"


def test_saving_the_three_knobs_lands_without_a_restart(secret_store_paths: Path) -> None:
    store = _open_store(secret_store_paths)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, payload = dashboard._schedules_config(
        {
            "key": "workflow_review",
            "values": {
                "workflow_review_sweep_interval": 7200,
                "workflow_review_ttl_days": 7,
                "workflow_review_batch": 8,
            },
        }
    )

    assert status == 200
    assert payload["restart_required"] is False
    assert "apply_error" not in payload
    assert rt.WORKFLOW_REVIEW_SWEEP_INTERVAL == 7200
    assert rt.WORKFLOW_REVIEW_TTL_DAYS == 7
    assert rt.WORKFLOW_REVIEW_BATCH == 8
    job = next(item for item in payload["jobs"] if item["key"] == "workflow_review")
    assert job["values"] == {
        "workflow_review_sweep_interval": 7200,
        "workflow_review_ttl_days": 7,
        "workflow_review_batch": 8,
        "scan_page": 256,
        "scan_pages": 4,
        "scan_gap": 2,
    }


def test_switching_it_off_after_a_reload_stops_the_sweep_and_its_record(
    sweep: World,
    secret_store_paths: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reviewed(sweep)
    store = _open_store(secret_store_paths)
    try:
        store.save("runtime", "default", {"workflow_review_sweep": False}, {}, select=True)
    finally:
        store.close()

    assert bg.apply_live_config("runtime") == (True, None)
    assert rt.WORKFLOW_REVIEW_SWEEP is False
    # reload 会把没保存的节奏重置成默认值；本用例只看复查这一项。
    for name in ("EVOLVE", "COLD", "PURGE", "DAILY_SUMMARY"):
        monkeypatch.setattr(rt, name, False)

    _maintenance()

    assert sweep.points["p1"]["workflow_review"] == "recheck"
    assert schedule_state.snapshot()["workflow_review"] == []


def test_a_shorter_interval_pulls_the_next_pass_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moment = time.monotonic()
    monkeypatch.setattr(bg, "_workflow_review_next", moment + 7200)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP_INTERVAL", 3600)

    bg._pull_workflow_review_deadline(moment)
    assert bg._workflow_review_next == pytest.approx(moment + 3600)

    monkeypatch.setattr(bg, "_workflow_review_next", moment + 3600)
    monkeypatch.setattr(rt, "WORKFLOW_REVIEW_SWEEP_INTERVAL", 86400)
    bg._pull_workflow_review_deadline(moment)
    assert bg._workflow_review_next == pytest.approx(moment + 3600)


def test_out_of_range_values_are_refused_then_clamped(
    monkeypatch: pytest.MonkeyPatch,
    secret_store_paths: Path,
) -> None:
    store = _open_store(secret_store_paths)
    try:
        for values in (
            {"workflow_review_sweep_interval": 3599},
            {"workflow_review_ttl_days": 0},
            {"workflow_review_batch": 1025},
        ):
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", values, {}, select=True)
    finally:
        store.close()

    monkeypatch.setenv("AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL", "999999999")
    monkeypatch.setenv("AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS", "9999")
    monkeypatch.setenv("AI_MEMORY_WORKFLOW_REVIEW_BATCH", "0")
    rt.reload_operator_switches()

    assert rt.WORKFLOW_REVIEW_SWEEP_INTERVAL == 31622400
    assert rt.WORKFLOW_REVIEW_TTL_DAYS == 3650
    assert rt.WORKFLOW_REVIEW_BATCH == 1


def test_saved_values_survive_a_restart_and_land_in_the_globals(
    secret_store_paths: Path,
) -> None:
    store = _open_store(secret_store_paths)
    try:
        store.save(
            "runtime",
            "default",
            {
                "workflow_review_sweep_interval": 10800,
                "workflow_review_ttl_days": 45,
                "workflow_review_batch": 16,
            },
            {},
            select=True,
        )
    finally:
        store.close()

    reopened = _open_store(secret_store_paths)
    try:
        public, _secret = reopened.get_selected("runtime")
    finally:
        reopened.close()

    assert public["workflow_review_sweep_interval"] == 10800
    assert public["workflow_review_ttl_days"] == 45
    assert public["workflow_review_batch"] == 16

    assert bg.apply_live_config("runtime") == (True, None)
    assert rt.WORKFLOW_REVIEW_SWEEP_INTERVAL == 10800
    assert rt.WORKFLOW_REVIEW_TTL_DAYS == 45
    assert rt.WORKFLOW_REVIEW_BATCH == 16


# --- 复查标记 ---------------------------------------------------------------


def test_feedback_stamps_the_mark_and_a_later_success_clears_both_fields(
    world: World,
) -> None:
    world.add("wf1", TEXT, category="workflow")

    reflect.memory_feedback("wf1", verdict="wrong")
    second = reflect.memory_feedback("wf1", verdict="wrong")

    assert second["workflow_review"] == "recheck"
    payload = world.points["wf1"]
    assert payload["workflow_review"] == "recheck"
    assert policy.parse_ts(payload["workflow_review_at"]) is not None

    reflect.memory_feedback("wf1", verdict="useful")

    payload = world.points["wf1"]
    assert "workflow_review" not in payload
    assert "workflow_review_at" not in payload
    assert payload["fail_count"] == 2


def test_both_marks_are_written_with_a_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reflect, "_task_slot_state", lambda user_id, text: "other")
    promoting = {
        "category": "workflow",
        "data": TEXT,
        "user_id": "project:abc",
        "used_count": 3,
        "success_count": 2,
        "fail_count": 0,
    }

    fields, promote, clear = reflect._workflow_stats(promoting, success_delta=1)

    assert promote is None
    assert clear is False
    assert fields["workflow_review"] == "promote_pending"
    assert policy.parse_ts(fields["workflow_review_at"]) is not None

    failed = {"category": "workflow", "data": TEXT, "fail_count": 1, "success_count": 0}
    fields, _promote, _clear = reflect._workflow_stats(failed, fail_delta=1)

    assert fields["workflow_review"] == "recheck"
    assert policy.parse_ts(fields["workflow_review_at"]) is not None


def test_an_expired_recheck_drops_the_mark_but_keeps_everything_else(
    sweep: World,
) -> None:
    _reviewed(sweep, fail_count=2, success_count=0, storage_tier="cold")
    before_conflicts = memory_health.scan()["conflicts"]
    assert before_conflicts == 1

    stats = bg._sweep_workflow_review()

    payload = sweep.points["p1"]
    assert stats == {
        "scanned": 1,
        "cleared_recheck": 1,
        "promoted": 0,
        "cleared_pending": 0,
    }
    assert "workflow_review" not in payload
    assert "workflow_review_at" not in payload
    assert payload["data"] == TEXT
    assert payload["storage_tier"] == "cold"
    assert (payload["fail_count"], payload["success_count"]) == (2, 0)
    assert policy.workflow_recheck(payload) is True
    assert memory_health.scan()["conflicts"] == before_conflicts - 1


def test_marks_younger_than_the_ttl_stay_byte_for_byte(sweep: World) -> None:
    _reviewed(sweep, "young-recheck", mark="recheck", days=10)
    _reviewed(sweep, "young-promote", mark="promote_pending", days=5)
    before = {
        "young-recheck": dict(sweep.points["young-recheck"]),
        "young-promote": dict(sweep.points["young-promote"]),
    }

    stats = bg._sweep_workflow_review()

    assert stats["scanned"] == 2
    assert stats["cleared_recheck"] == 0
    assert stats["promoted"] == 0
    assert stats["cleared_pending"] == 0
    assert sweep.points["young-recheck"] == before["young-recheck"]
    assert sweep.points["young-promote"] == before["young-promote"]


def test_an_empty_task_slot_promotes_then_the_mark_goes(
    sweep: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reviewed(sweep, mark="promote_pending")
    monkeypatch.setattr(reflect, "_task_slot_state", lambda user_id, text: "empty")
    seen: list[object] = []

    def promote(job: object) -> str:
        seen.append(job)
        return "promoted"

    monkeypatch.setattr(reflect, "_promote_workflow", promote)

    stats = bg._sweep_workflow_review()

    assert stats["promoted"] == 1
    assert [job.memory_id for job in seen] == ["p1"]
    assert "workflow_review" not in sweep.points["p1"]
    assert "workflow_review_at" not in sweep.points["p1"]
    assert sweep.points["p1"]["data"] == TEXT


def test_a_slot_holding_other_text_drops_the_mark_without_promoting(
    sweep: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reviewed(sweep, mark="promote_pending")
    monkeypatch.setattr(reflect, "_task_slot_state", lambda user_id, text: "other")
    calls: list[object] = []
    monkeypatch.setattr(reflect, "_promote_workflow", lambda job: calls.append(job) or "promoted")

    stats = bg._sweep_workflow_review()

    assert stats["cleared_pending"] == 1
    assert stats["promoted"] == 0
    assert calls == []
    assert "workflow_review" not in sweep.points["p1"]


def test_an_unreadable_slot_keeps_the_mark_for_the_next_pass(
    sweep: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reviewed(sweep, mark="promote_pending")
    monkeypatch.setattr(reflect, "_task_slot_state", lambda user_id, text: "unknown")
    calls: list[object] = []
    monkeypatch.setattr(reflect, "_promote_workflow", lambda job: calls.append(job) or "promoted")

    stats = bg._sweep_workflow_review()

    assert stats["cleared_pending"] == 0
    assert stats["promoted"] == 0
    assert calls == []
    assert sweep.points["p1"]["workflow_review"] == "promote_pending"


def test_age_prefers_the_mark_then_the_write_times_and_skips_garbage(
    sweep: World,
) -> None:
    now = datetime(2026, 12, 13, tzinfo=UTC)

    def days_ago(days: float) -> str:
        return (now - timedelta(days=days)).isoformat()

    assert bg._review_age_days(
        {
            "workflow_review_at": days_ago(10),
            "updated_at": days_ago(20),
            "created_at": days_ago(30),
        },
        now,
    ) == pytest.approx(10)
    assert bg._review_age_days(
        {"updated_at": days_ago(20), "created_at": days_ago(30)}, now
    ) == pytest.approx(20)
    assert bg._review_age_days({"created_at": days_ago(30)}, now) == pytest.approx(30)
    assert (
        bg._review_age_days(
            {
                "workflow_review_at": "nope",
                "updated_at": "nope",
                "created_at": "nope",
            },
            now,
        )
        is None
    )

    sweep.add(
        "p1",
        TEXT,
        workflow_review="recheck",
        workflow_review_at="nope",
        updated_at="nope",
        created_at="nope",
    )
    stats = bg._sweep_workflow_review()

    assert stats["scanned"] == 1
    assert stats["cleared_recheck"] == 0
    assert sweep.points["p1"]["workflow_review"] == "recheck"


def test_a_busy_write_lock_defers_the_point_until_the_next_pass(sweep: World) -> None:
    _reviewed(sweep)

    rt.WRITE_LOCK.acquire()
    try:
        first = bg._sweep_workflow_review()
    finally:
        rt.WRITE_LOCK.release()

    assert first["cleared_recheck"] == 0
    assert sweep.points["p1"]["workflow_review"] == "recheck"

    second = bg._sweep_workflow_review()

    assert second["cleared_recheck"] == 1
    assert "workflow_review" not in sweep.points["p1"]


def test_an_empty_pass_is_recorded_as_cleared_zero(sweep: World) -> None:
    _maintenance()

    status, payload = dashboard._schedules_read()

    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "workflow_review")
    assert job["last"]["ok"] is True
    assert job["last"]["text"] == "清理 0 条"
    assert job["last"]["stats"] == {
        "scanned": 0,
        "cleared_recheck": 0,
        "promoted": 0,
        "cleared_pending": 0,
    }


def test_a_failed_scroll_fails_this_row_and_the_other_job_still_records(
    sweep: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "COLD", True)
    monkeypatch.setattr(rt, "COLD_SCROLL_PAGES", 0)
    sweep.qdrant.fail_scroll = True

    _maintenance(next_cold=0.0)

    history = schedule_state.snapshot()
    assert [row["text"] for row in history["cold"]] == ["标记 0 条"]
    assert history["cold"][0]["ok"] is True
    assert history["workflow_review"][0]["ok"] is False
    assert history["workflow_review"][0]["text"] == "清理失败"


def test_a_broken_history_database_does_not_undo_the_cleanup(
    sweep: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reviewed(sweep)
    # 目录不能被 sqlite 打开：record 自己会吞掉错误。
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path)

    _maintenance()

    assert "workflow_review" not in sweep.points["p1"]
    assert "workflow_review_at" not in sweep.points["p1"]


# --- 暂存计数 ---------------------------------------------------------------


def test_cold_staged_points_stay_out_of_the_staging_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(
        rt,
        "_scroll_collection",
        lambda: [
            Point(
                "cold1",
                {
                    "staging": True,
                    "staging_reason": "low_trust",
                    "storage_tier": "cold",
                },
            ),
            Point(
                "hot1",
                {
                    "staging": True,
                    "staging_reason": "low_trust",
                    "storage_tier": "hot",
                },
            ),
        ],
    )

    result = memory_health.scan()

    assert result["staging"] == {"total": 1, "by_reason": {"low_trust": 1}}


def test_staged_points_without_a_cold_tier_are_still_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(
        rt,
        "_scroll_collection",
        lambda: [
            Point("blank", {"staging": True}),
            Point("hot", {"staging": True, "staging_reason": "confidence"}),
        ],
    )

    result = memory_health.scan()

    assert result["staging"] == {"total": 2, "by_reason": {"confidence": 2}}


def test_the_cold_job_keeps_the_staging_fields(
    sweep: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweep.add(
        "p1",
        TEXT,
        staging=True,
        staging_reason="low_trust",
        created_at=(datetime.now(UTC) - timedelta(days=90)).isoformat(),
    )
    monkeypatch.setattr(rt, "COLD", True)

    bg._mark_cold_batch()

    payload = sweep.points["p1"]
    assert payload["storage_tier"] == "cold"
    assert payload["staging"] is True
    assert payload["staging_reason"] == "low_trust"
    assert payload["data"] == TEXT
