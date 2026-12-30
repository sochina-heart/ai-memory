"""技能草稿：只给稳定 workflow 写本地草稿，不回写记忆，不连 Qdrant。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import policy, skill_drafts
from tests.fakes import Point, World

BODY = "备份当天目标：\n1. 收集备份路径\n2. 写成一条记录"


class _Activity:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict[str, Any]]] = []

    def record(self, label: str, payload: dict[str, Any]) -> None:
        self.rows.append((label, dict(payload)))


@pytest.fixture()
def folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_DIR", str(tmp_path))
    return tmp_path


def _workflow(point_id: str, *, success: int, fail: int = 0, **extra: Any) -> Point:
    payload: dict[str, Any] = {
        "category": "workflow",
        "success_count": success,
        "fail_count": fail,
        "data": BODY,
    }
    payload.update(extra)
    return Point(point_id, payload)


def test_only_enough_successes_with_no_failures_write_a_draft(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    points = [
        _workflow("w1", success=3),
        _workflow("w2", success=2),
        _workflow("w3", success=3, fail=1),
    ]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    result = skill_drafts.memory_skill_drafts()

    assert result["ok"] is True
    assert result["count"] == 1
    assert result["ids"] == ["w1"]
    text = (folder / "w1.md").read_text(encoding="utf-8")
    assert text == f"confirmed: false\nsource_id: w1\n\n{BODY}\n"
    assert not (folder / "w2.md").exists()
    assert not (folder / "w3.md").exists()


def test_minimum_is_configurable(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_MIN", "4")
    points = [_workflow("w3", success=3), _workflow("w4", success=4)]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == ["w4"]
    assert not (folder / "w3.md").exists()
    assert (folder / "w4.md").is_file()


def test_confirmed_file_is_left_untouched(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    original = "confirmed: true\nsource_id: w1\n\n由用户改过的内容\n"
    (folder / "w1.md").write_text(original, encoding="utf-8")
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w1", success=3)])

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == []
    assert (folder / "w1.md").read_text(encoding="utf-8") == original


def test_response_and_activity_have_no_memory_text_and_no_add(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    activity = _Activity()
    monkeypatch.setattr(rt, "ACTIVITY", activity)
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w1", success=3)])

    result = skill_drafts.memory_skill_drafts()

    assert set(result) == {"ok", "count", "ids", "elapsed_ms"}
    assert BODY not in repr(result)
    assert BODY not in repr(activity.rows)
    assert world.memory.add_calls == []


def test_hidden_workflow_is_skipped(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    hidden = _workflow("hidden", success=3, superseded_by="later-id")
    assert policy.is_hidden(hidden.payload) is True
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [hidden])

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == []
    assert not (folder / "hidden.md").exists()
