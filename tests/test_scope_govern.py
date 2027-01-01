"""伪项目 scope 治理：默认 dry-run，确认后可按 manifest 回滚。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import policy, scope_govern
from tests.fakes import World

_WORKDIR = policy.project_user_id("workdir")


def _write_golds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: list[str]) -> Path:
    folder = tmp_path / "eval"
    folder.mkdir()
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(folder))
    path = folder / "eval-questions.json"
    path.write_text(
        json.dumps({"items": [{"id": memory_id, "question": "q"} for memory_id in ids]}),
        encoding="utf-8",
    )
    return path


def test_scope_govern_defaults_to_dry_run_and_rolls_back_from_manifest(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_golds(tmp_path, monkeypatch, [])
    world.add("w1", "workdir leftover", user_id=_WORKDIR, project="workdir")
    mapping = {"workdir": {"target": "global"}}
    before = dict(world.points["w1"])

    dry = scope_govern.apply(["workdir"], mapping=mapping, confirm=False)
    assert dry["applied"] is False
    assert world.points["w1"]["scope_id"] == _WORKDIR
    assert world.points["w1"]["project"] == "workdir"

    manifest = tmp_path / "manifest.json"
    applied = scope_govern.apply(["workdir"], mapping=mapping, confirm=True, manifest_path=manifest)
    assert applied["applied"] is True
    assert applied["moved"] == 1
    assert world.points["w1"]["scope_id"] == "global"
    assert manifest.is_file()

    preview = scope_govern.rollback(manifest, confirm=False)
    assert preview["applied"] is False
    assert world.points["w1"]["scope_id"] == "global"

    restored = scope_govern.rollback(manifest, confirm=True)
    assert restored["applied"] is True
    assert restored["restored"] == 1
    assert world.points["w1"]["scope_id"] == before["scope_id"]
    assert world.points["w1"]["project"] == before["project"]


def test_scope_apply_refuses_eval_gold_and_unreadable_gold_file(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_golds(tmp_path, monkeypatch, ["w1"])
    world.add("w1", "workdir leftover", user_id=_WORKDIR, project="workdir")
    mapping = {"workdir": {"target": "global"}}

    blocked = scope_govern.apply(["workdir"], mapping=mapping, confirm=True)
    assert blocked["ok"] is False
    assert blocked["applied"] is False
    assert "w1" in blocked["eval_gold_ids"]
    assert world.points["w1"]["scope_id"] == _WORKDIR

    path.write_text("{bad", encoding="utf-8")
    unread = scope_govern.inventory(["workdir"], mapping=mapping)
    assert unread["ok"] is False
    assert "无法核对评测 gold" in unread["error"]
    refused = scope_govern.apply(["workdir"], mapping=mapping, confirm=True)
    assert refused["ok"] is False
    assert world.points["w1"]["scope_id"] == _WORKDIR
