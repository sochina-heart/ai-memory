"""技能草稿：只给稳定 workflow 写本地草稿，不回写记忆，不连 Qdrant。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import dashboard, policy, skill_drafts
from tests.fakes import Point, World

ROOT = Path(__file__).resolve().parents[1]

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


def test_access_count_can_qualify_when_successes_are_zero(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    points = [
        _workflow("a3", success=0, access_count=3),
        _workflow("a2", success=0, access_count=2),
        _workflow("s3", success=3, access_count=0),
        _workflow("fail", success=0, fail=1, access_count=5),
    ]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == ["a3", "s3"]
    assert (folder / "a3.md").is_file()
    assert (folder / "s3.md").is_file()
    assert not (folder / "a2.md").exists()
    assert not (folder / "fail.md").exists()


def test_access_count_minimum_is_configurable(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_MIN", "4")
    points = [
        _workflow("a3", success=0, access_count=3),
        _workflow("a4", success=0, access_count=4),
    ]
    monkeypatch.setattr(rt, "_scroll_collection", lambda: points)

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == ["a4"]
    assert not (folder / "a3.md").exists()
    assert (folder / "a4.md").is_file()


def test_hidden_workflow_stays_out_even_with_enough_accesses(
    monkeypatch: pytest.MonkeyPatch, folder: Path, world: World
) -> None:
    hidden = _workflow("hidden-access", success=0, access_count=5, superseded_by="later-id")
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [hidden])

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == []
    assert not (folder / "hidden-access.md").exists()


def test_list_and_read_drafts_hide_headers_and_reject_bad_ids(folder: Path) -> None:
    (folder / "w1.md").write_text(f"confirmed: false\nsource_id: w1\n\n{BODY}\n", encoding="utf-8")
    (folder / "w2.md").write_text(
        "confirmed: true\nsource_id: w2\n\n已确认正文\n", encoding="utf-8"
    )

    listed = skill_drafts.list_drafts()
    by_id = {row["id"]: row for row in listed["records"]}

    assert listed["ok"] is True
    assert listed["count"] == 2
    assert by_id["w1"]["source_id"] == "w1"
    assert by_id["w1"]["confirmed"] is False
    assert by_id["w1"]["excerpt"]
    assert by_id["w1"]["updated_at"]
    assert BODY not in repr(listed)
    assert by_id["w2"]["confirmed"] is True

    status, detail = skill_drafts.read_draft("w1")
    assert status == 200
    assert detail["text"] == BODY
    assert "confirmed:" not in detail["text"]
    assert "source_id:" not in detail["text"]

    bad_status, bad = skill_drafts.read_draft("../w1")
    missing_status, missing = skill_drafts.read_draft("missing")
    assert (bad_status, bad["ok"]) == (400, False)
    assert (missing_status, missing["ok"]) == (404, False)


def test_skill_draft_dashboard_routes_are_get_only() -> None:
    assert dashboard.methods_for("/dashboard/skill-drafts") == "GET, OPTIONS"
    assert dashboard.methods_for("/dashboard/skill-drafts/w1") == "GET, OPTIONS"
    assert dashboard.methods_for("/dashboard/skill-drafts/a/b") is None


def test_review_panel_lists_excerpt_status_and_opens_detail() -> None:
    panel = (ROOT / "web" / "src" / "components" / "SkillDraftsPanel.tsx").read_text(
        encoding="utf-8"
    )

    assert "<th>摘要</th>" in panel
    assert "<th>状态</th>" in panel
    assert "查看" in panel
    assert "row.excerpt" in panel
    assert "openDetail(row)" in panel
    assert "detail.text" in panel
    assert "<th>UUID</th>" not in panel
    assert "sourceLabel(row)" in panel
    assert "sourceIdsOf(detail)" in panel


def _store_workflow(
    world: World,
    point_id: str,
    *,
    text: str = BODY,
    project: str = "ai-memory",
    vector: list[float] | None = None,
    **extra: Any,
) -> None:
    world.add(
        point_id,
        text,
        category="workflow",
        success_count=extra.pop("success", 3),
        fail_count=extra.pop("fail", 0),
        project=project,
        **extra,
    )
    if vector is not None:
        world.vectors[point_id] = vector


def test_same_project_similar_workflows_merge_into_one_draft(folder: Path, world: World) -> None:
    _store_workflow(world, "w1", vector=[1.0, 0.0])
    _store_workflow(world, "w2", text=BODY + "\n补充", vector=[0.99, 0.01])

    result = skill_drafts.memory_skill_drafts()

    assert result["count"] == 1
    draft_id = result["ids"][0]
    assert draft_id.startswith("g-")
    text = (folder / f"{draft_id}.md").read_text(encoding="utf-8")
    assert "source_ids: w1,w2" in text
    assert BODY in text
    assert "补充" in text
    assert not (folder / "w1.md").exists()
    listed = skill_drafts.list_drafts()["records"][0]
    assert listed["source_ids"] == ["w1", "w2"]
    assert listed["source_count"] == 2
    status, detail = skill_drafts.read_draft(draft_id)
    assert status == 200
    assert detail["source_ids"] == ["w1", "w2"]
    assert detail["source_count"] == 2


def test_different_projects_do_not_merge_even_with_the_same_vector(
    folder: Path, world: World
) -> None:
    _store_workflow(world, "w1", project="ai-memory", vector=[1.0, 0.0])
    _store_workflow(world, "w2", project="other", vector=[1.0, 0.0])

    result = skill_drafts.memory_skill_drafts()

    assert sorted(result["ids"]) == ["w1", "w2"]
    assert (folder / "w1.md").is_file()
    assert (folder / "w2.md").is_file()


def test_transitive_similarity_does_not_merge_three_workflows(folder: Path, world: World) -> None:
    _store_workflow(world, "w1", vector=[1.0, 0.0])
    _store_workflow(world, "w2", vector=[0.8, 0.6])
    _store_workflow(world, "w3", vector=[0.28, 0.96])

    result = skill_drafts.memory_skill_drafts()

    assert "w3" in result["ids"]
    assert (folder / "w3.md").is_file()
    merged = [draft_id for draft_id in result["ids"] if draft_id.startswith("g-")]
    assert len(merged) == 1
    text = (folder / f"{merged[0]}.md").read_text(encoding="utf-8")
    assert "source_ids: w1,w2" in text
    assert "w3" not in text.split("\n\n", 1)[0]


def test_missing_vectors_still_write_one_file_per_memory(folder: Path, world: World) -> None:
    _store_workflow(world, "w1")
    _store_workflow(world, "w2")

    result = skill_drafts.memory_skill_drafts()

    assert sorted(result["ids"]) == ["w1", "w2"]
    assert (folder / "w1.md").is_file()
    assert (folder / "w2.md").is_file()


def test_confirmed_sources_stay_out_of_new_drafts(folder: Path, world: World) -> None:
    original = "confirmed: true\nsource_id: w1\nsource_ids: w1,w2\n\n由用户改过的内容\n"
    (folder / "g-old.md").write_text(original, encoding="utf-8")
    _store_workflow(world, "w1", vector=[1.0, 0.0])
    _store_workflow(world, "w2", vector=[1.0, 0.0])
    _store_workflow(world, "w3", vector=[0.0, 1.0])

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == ["w3"]
    assert (folder / "g-old.md").read_text(encoding="utf-8") == original
    assert not (folder / "w1.md").exists()
    assert not (folder / "w2.md").exists()


def test_regenerate_drops_unconfirmed_files_missing_from_this_pass(
    folder: Path, world: World
) -> None:
    (folder / "stale.md").write_text(
        "confirmed: false\nsource_id: stale\n\n旧草稿\n", encoding="utf-8"
    )
    _store_workflow(world, "w1")

    skill_drafts.memory_skill_drafts()

    assert (folder / "w1.md").is_file()
    assert not (folder / "stale.md").exists()


def test_one_line_memo_does_not_write_a_draft(folder: Path, world: World) -> None:
    _store_workflow(world, "memo", text="改文件用临时文件 + os.replace 原子替换。")

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == []
    assert not (folder / "memo.md").exists()


def test_ordered_frontend_start_and_numbered_steps_write_drafts(folder: Path, world: World) -> None:
    _store_workflow(
        world,
        "front",
        text="启动前端：在项目目录先执行 npm install，再执行 npm run dev。",
    )
    _store_workflow(world, "steps", text="备份当天目标：\n1. 收集备份路径\n2. 写成一条记录")

    result = skill_drafts.memory_skill_drafts()

    assert sorted(result["ids"]) == ["front", "steps"]
    assert (folder / "front.md").is_file()
    assert (folder / "steps.md").is_file()


def test_ip_addresses_and_decimals_are_not_step_numbers(folder: Path, world: World) -> None:
    _store_workflow(world, "addr", text="服务器地址是 10.147.17.23，成功率 59.8%。")

    result = skill_drafts.memory_skill_drafts()

    assert result["ids"] == []
    assert not (folder / "addr.md").exists()
    assert policy.looks_like_skill_draft("服务器地址是 10.147.17.23，成功率 59.8%。") is False


def test_regenerate_drops_memo_drafts_and_keeps_confirmed_files(folder: Path, world: World) -> None:
    memo = "confirmed: false\nsource_id: memo\n\n改文件用临时文件 + os.replace 原子替换。\n"
    confirmed = "confirmed: true\nsource_id: kept\n\n已确认草稿\n"
    (folder / "memo.md").write_text(memo, encoding="utf-8")
    (folder / "kept.md").write_text(confirmed, encoding="utf-8")
    _store_workflow(world, "memo", text="改文件用临时文件 + os.replace 原子替换。")
    _store_workflow(world, "w1")

    skill_drafts.memory_skill_drafts()

    assert not (folder / "memo.md").exists()
    assert (folder / "kept.md").read_text(encoding="utf-8") == confirmed
    assert (folder / "w1.md").is_file()
