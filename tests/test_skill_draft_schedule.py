"""技能草稿定时任务：开关、到期判断、后台一轮的筛选与记录、页面与运行入口。

不连 Qdrant：`world` 夹具的 FakeQdrant 提供点位，草稿目录与运行记录库都指到
tmp_path。`SKILL_DRAFT_LLM` 关掉并把 `rt._llm_summary` 换成会失败的桩，任何用例
都不该调到真模型。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, schedule_plan, schedule_state, skill_drafts
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]
BODY = "备份当天目标：\n1. 收集备份路径\n2. 写成一条记录"
SECRET_BODY = "密码：abcd1234efgh5678"


def _no_model(*_args: Any, **_kwargs: Any) -> str:
    raise AssertionError("定时技能草稿不该调用对话模型")


def _workflow(
    world: World,
    point_id: str,
    *,
    success: int = 3,
    fail: int = 0,
    text: str = BODY,
    **extra: Any,
) -> None:
    payload: dict[str, Any] = {
        "category": "workflow",
        "success_count": success,
        "fail_count": fail,
    }
    payload.update(extra)
    world.add(point_id, text, **payload)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    drafts = tmp_path / "drafts"
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_DIR", str(drafts))
    monkeypatch.setattr(rt, "SKILL_DRAFT_DIR", "")
    monkeypatch.setattr(rt, "SKILL_DRAFT", False)
    monkeypatch.setattr(rt, "SKILL_DRAFT_INTERVAL", 86400)
    monkeypatch.setattr(rt, "SKILL_DRAFT_MIN", 3)
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", False)
    monkeypatch.setattr(rt, "STAGGER_MINUTES", 10)
    monkeypatch.setattr(rt, "_llm_summary", _no_model)
    monkeypatch.setattr(skill_drafts, "_BUSY", False)
    monkeypatch.setattr(skill_drafts, "_THREAD", None)
    return drafts


def _join() -> None:
    thread = skill_drafts._THREAD
    if thread is None:
        return
    thread.join(10.0)
    assert not thread.is_alive(), "后台草稿线程没有在超时前结束"


def _rows() -> list[dict[str, Any]]:
    return schedule_state.snapshot().get("skill_draft", [])


def _state() -> dict[str, Any]:
    path = skill_drafts._state_path()
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def test_switch_off_never_starts_and_never_touches_the_draft_folder(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(
        skill_drafts, "memory_skill_drafts", lambda: calls.append(True) or {"ok": True, "count": 0}
    )
    _workflow(world, "w1")

    skill_drafts.maybe_due()

    assert calls == []
    assert skill_drafts.running() is False
    assert not isolated.exists()
    assert not skill_drafts._state_path().exists()
    assert _rows() == []


def test_first_pass_starts_a_thread_and_records_the_count(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    _workflow(world, "w1")
    _workflow(world, "w2", fail=1)
    _workflow(world, "w3", success=2)
    _workflow(world, "w4", text=SECRET_BODY)

    skill_drafts.maybe_due()
    _join()

    assert sorted(path.name for path in isolated.iterdir()) == ["w1.md"]
    assert (isolated / "w1.md").read_text(encoding="utf-8") == (
        f"confirmed: false\nsource_id: w1\n\n{BODY}\n"
    )
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert rows[0]["text"] == "写出 1 份"
    assert rows[0]["stats"]["count"] == 1
    assert rows[0]["stats"]["ids"] == ["w1"]
    assert world.memory.add_calls == []
    assert _state()["last_finished"]
    assert skill_drafts.running() is False


def test_scheduled_pass_filters_like_the_manual_tool(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    _workflow(world, "w1")
    _workflow(world, "w2", success=4)
    _workflow(world, "w3", fail=2)
    _workflow(world, "w4", success=2)
    _workflow(world, "w5", text=SECRET_BODY)
    _workflow(world, "w6", category="decision")
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "w1.md").write_text(
        "confirmed: true\nsource_id: w1\n\n用户改过的\n", encoding="utf-8"
    )

    skill_drafts.maybe_due()
    _join()

    scheduled = sorted(path.name for path in isolated.iterdir())
    assert scheduled == ["w1.md", "w2.md"]
    assert (isolated / "w1.md").read_text(encoding="utf-8") == (
        "confirmed: true\nsource_id: w1\n\n用户改过的\n"
    )
    rows = _rows()
    assert rows[0]["text"] == "写出 1 份"
    assert rows[0]["stats"]["count"] == 1
    assert rows[0]["stats"]["ids"] == ["w2"]

    for path in isolated.iterdir():
        path.unlink()
    manual = skill_drafts.memory_skill_drafts()

    assert sorted(manual["ids"]) == ["w1", "w2"]
    assert sorted(path.name for path in isolated.iterdir()) == ["w1.md", "w2.md"]
    assert world.memory.add_calls == []


def test_interval_gate_uses_the_plan_wait(monkeypatch: pytest.MonkeyPatch, isolated: Path) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT_INTERVAL", 3600)
    wait = schedule_plan.wait_seconds("skill_draft", 3600)
    assert wait == 3600 + schedule_plan.stagger_seconds("skill_draft")
    path = skill_drafts._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(seconds_ago: float) -> None:
        stamp = (datetime.now().astimezone() - timedelta(seconds=seconds_ago)).isoformat(
            timespec="seconds"
        )
        path.write_text(json.dumps({"last_finished": stamp}) + "\n", encoding="utf-8")

    write(wait - 5)
    assert skill_drafts._due(skill_drafts._read_state()) is False

    write(wait + 5)
    assert skill_drafts._due(skill_drafts._read_state()) is True

    write(1)
    started: list[bool] = []
    monkeypatch.setattr(
        skill_drafts,
        "start",
        lambda: started.append(True) or {"ok": True, "text": "技能草稿已开始"},
    )
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    skill_drafts.maybe_due()
    assert started == []


def test_a_finished_pass_blocks_the_next_one_inside_the_interval(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    _workflow(world, "w1")
    skill_drafts.maybe_due()
    _join()
    assert _state()["last_finished"]

    started: list[bool] = []
    monkeypatch.setattr(
        skill_drafts,
        "start",
        lambda: started.append(True) or {"ok": True, "text": "技能草稿已开始"},
    )
    skill_drafts.maybe_due()

    assert started == []
    assert len(_rows()) == 1


def test_a_busy_round_keeps_the_clock_from_starting_a_second_pass(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    monkeypatch.setattr(skill_drafts, "_BUSY", True)
    started: list[bool] = []
    monkeypatch.setattr(
        skill_drafts,
        "start",
        lambda: started.append(True) or {"ok": True, "text": "技能草稿已开始"},
    )

    skill_drafts.maybe_due()

    assert started == []
    assert _rows() == []
    assert not skill_drafts._state_path().exists()


def test_start_refuses_without_qdrant_and_while_busy(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    assert skill_drafts.start() == {"ok": False, "error": "skill draft requires Qdrant"}
    assert skill_drafts._THREAD is None

    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(skill_drafts, "_BUSY", True)

    assert skill_drafts.start() == {"ok": False, "error": "技能草稿进行中"}
    assert skill_drafts.running() is True


def test_a_refused_start_records_the_failure_and_marks_the_round_finished(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    skill_drafts.maybe_due()

    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["text"] == "技能草稿失败，详见日志"
    assert rows[0]["stats"]["error"] == "skill draft requires Qdrant"
    assert _state()["last_finished"]


def test_a_failed_round_records_the_failure_sentence(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(
        skill_drafts,
        "memory_skill_drafts",
        lambda: {"ok": False, "error": "qdrant is down"},
    )

    skill_drafts._worker()

    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["text"] == "技能草稿失败，详见日志"
    assert rows[0]["stats"] == {"error": "qdrant is down"}
    assert _state()["last_finished"]
    assert skill_drafts.running() is False


def test_schedules_page_lists_the_skill_draft_job(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "skill_draft")

    assert job["label"] == "技能草稿"
    assert job["group"] == "审核"
    assert job["switch"] == "skill_draft"
    assert job["enabled"] is False
    assert [field["name"] for field in job["fields"]] == ["skill_draft_interval"]
    assert job["values"] == {"skill_draft_interval": rt.SKILL_DRAFT_INTERVAL}
    assert "写出未确认草稿" in job["cadence"]
    assert "LLM 增强" not in job["cadence"]
    assert job["next_at"] == ""
    assert job["running"] is False

    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", True)
    _status, payload = dashboard._schedules_read()
    job = next(item for item in payload["jobs"] if item["key"] == "skill_draft")
    assert job["enabled"] is True
    assert job["next_at"]
    assert "LLM 增强" in job["cadence"]


def test_next_run_adds_the_priority_stagger(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", True)
    monkeypatch.setattr(rt, "SKILL_DRAFT_INTERVAL", 86400)
    now = datetime.fromisoformat("2026-12-25T12:00:00+08:00")

    expected = now + timedelta(seconds=schedule_plan.stagger_seconds("skill_draft"))

    assert dashboard._schedule_next("skill_draft", None, now) == expected.isoformat(
        timespec="minutes"
    )
    later = dashboard._schedule_next("skill_draft", "2026-12-25T00:00:00+08:00", now)
    assert later == (
        datetime.fromisoformat("2026-12-25T00:00:00+08:00")
        + timedelta(seconds=86400 + schedule_plan.stagger_seconds("skill_draft"))
    ).isoformat(timespec="minutes")


def test_running_flag_is_true_while_the_background_pass_goes(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_pass() -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台草稿"
        return {"ok": True, "count": 0, "ids": [], "elapsed_ms": 1.0}

    monkeypatch.setattr(skill_drafts, "memory_skill_drafts", slow_pass)
    try:
        started = skill_drafts.start()
        assert started == {"ok": True, "text": "技能草稿已开始"}
        assert entered.wait(5.0)
        assert skill_drafts.running() is True

        _status, payload = dashboard._schedules_read()
        flags = {job["key"]: job["running"] for job in payload["jobs"]}
        assert flags["skill_draft"] is True
        assert [key for key, running in flags.items() if running] == ["skill_draft"]
        assert schedule_state.snapshot()["skill_draft"] == []
    finally:
        release.set()
        _join()

    assert skill_drafts.running() is False
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["text"] == "写出 0 份"
    assert rows[0]["stats"]["count"] == 0


def test_run_route_starts_the_module_and_returns_at_once(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    entered, release = threading.Event(), threading.Event()

    def slow_pass() -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台草稿"
        return {"ok": True, "count": 0, "ids": [], "elapsed_ms": 1.0}

    monkeypatch.setattr(skill_drafts, "memory_skill_drafts", slow_pass)
    try:
        status, payload = dashboard._schedules_run({"key": "skill_draft"})

        assert status == 200
        assert payload["ran"] == {"key": "skill_draft", "ok": True, "text": "技能草稿已开始"}
        assert payload["ok"] is True
        assert entered.wait(5.0)
        job = next(item for item in payload["jobs"] if item["key"] == "skill_draft")
        assert job["running"] is True
        assert job["last"] is None
        assert schedule_state.snapshot()["skill_draft"] == []
    finally:
        release.set()
        _join()

    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["text"] == "写出 0 份"


def test_run_route_surfaces_a_refused_start(
    monkeypatch: pytest.MonkeyPatch, isolated: Path
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    status, payload = dashboard._schedules_run({"key": "skill_draft"})

    assert status == 200
    assert payload["ran"] == {
        "key": "skill_draft",
        "ok": False,
        "text": "skill draft requires Qdrant",
    }
    assert payload["ok"] is False
    assert payload["error"] == "skill draft requires Qdrant"


def test_review_page_button_ignores_the_schedule_switch(
    monkeypatch: pytest.MonkeyPatch, isolated: Path, world: World
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT", False)
    _workflow(world, "w1")

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == ["w1"]
    assert (isolated / "w1.md").is_file()


def test_review_page_posts_the_tool_directly() -> None:
    panel = (ROOT / "web" / "src" / "components" / "SkillDraftsPanel.tsx").read_text(
        encoding="utf-8"
    )
    page = (ROOT / "web" / "src" / "pages" / "ReviewQueuePage.tsx").read_text(encoding="utf-8")

    assert "postTool('memory_skill_drafts'" in panel
    assert "生成草稿" in panel
    assert "/dashboard/schedules" not in panel
    assert "<SkillDraftsPanel />" in page
