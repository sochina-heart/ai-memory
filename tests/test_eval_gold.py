"""评测题面同步：affected / remap / validate / rollback，默认 dry-run。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from app import eval_gold
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "eval_recall_script", ROOT / "scripts" / "eval-recall.py"
)
assert _spec and _spec.loader
eval_recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_recall)


@pytest.fixture(autouse=True)
def _no_live_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)


def _questions(path: Path, items: list[dict[str, Any]]) -> Path:
    path.write_text(
        json.dumps({"items": items, "abstain": ["无人记录的问题"]}, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    return path


def test_affected_and_remap_dry_run_list_old_and_new_ids(tmp_path: Path, world: World) -> None:
    questions = _questions(
        tmp_path / "questions.json",
        [{"id": "old-gold", "question": "旧题", "project": "ai-memory"}],
    )
    world.add("new-gold", "新记忆")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"old-gold": "new-gold"}), encoding="utf-8")
    affected_out = tmp_path / "affected.json"
    remap_out = tmp_path / "remap.json"
    before = questions.read_text(encoding="utf-8")

    assert eval_recall.affected(questions, ["old-gold"], affected_out) == 0
    assert eval_recall.remap(questions, mapping, remap_out, apply=False) == 0

    affected = json.loads(affected_out.read_text(encoding="utf-8"))
    plan = json.loads(remap_out.read_text(encoding="utf-8"))
    assert affected["count"] == 1
    assert affected["affected"][0]["id"] == "old-gold"
    assert plan["applied"] is False
    assert plan["changes"][0]["old_id"] == "old-gold"
    assert plan["changes"][0]["new_id"] == "new-gold"
    assert questions.read_text(encoding="utf-8") == before


def test_remap_fails_when_the_map_is_ambiguous_or_the_target_is_hidden(
    tmp_path: Path, world: World
) -> None:
    questions = _questions(
        tmp_path / "questions.json",
        [{"id": "old-gold", "question": "旧题"}],
    )
    world.add("new-gold", "新记忆", superseded_by="later")
    ambiguous = tmp_path / "ambiguous.json"
    ambiguous.write_text(
        json.dumps({"maps": [{"old": "old-gold", "new": "a"}, {"old": "old-gold", "new": "b"}]}),
        encoding="utf-8",
    )
    hidden = tmp_path / "hidden.json"
    hidden.write_text(json.dumps({"old-gold": "new-gold"}), encoding="utf-8")

    assert eval_recall.remap(questions, ambiguous, tmp_path / "amb-out.json", apply=True) == 1
    assert eval_recall.remap(questions, hidden, tmp_path / "hid-out.json", apply=True) == 1
    body = json.loads(questions.read_text(encoding="utf-8"))
    assert body["items"][0]["id"] == "old-gold"


def test_remap_apply_backs_up_atomically_and_rollback_restores(
    tmp_path: Path, world: World
) -> None:
    questions = _questions(
        tmp_path / "questions.json",
        [{"id": "old-gold", "question": "旧题保持原文", "category": "fact"}],
    )
    original = questions.read_text(encoding="utf-8")
    world.add("new-gold", "新记忆")
    mapping = tmp_path / "map.json"
    mapping.write_text(json.dumps({"old-gold": "new-gold"}), encoding="utf-8")
    out = tmp_path / "remap.json"

    assert eval_recall.remap(questions, mapping, out, apply=True) == 0

    report = json.loads(out.read_text(encoding="utf-8"))
    backup = Path(report["backup"])
    written = json.loads(questions.read_text(encoding="utf-8"))
    assert report["applied"] is True
    assert backup.is_file()
    assert backup.name.startswith("questions.json.bak-")
    assert written["items"][0]["id"] == "new-gold"
    assert written["items"][0]["question"] == "旧题保持原文"
    assert written["abstain"] == ["无人记录的问题"]
    leftovers = list(tmp_path.glob(".questions.json.*.tmp"))
    assert leftovers == []

    assert eval_recall.rollback(questions, backup) == 0
    assert questions.read_text(encoding="utf-8") == original


def test_validate_blocks_when_gold_is_not_visible(tmp_path: Path, world: World) -> None:
    questions = _questions(
        tmp_path / "questions.json",
        [{"id": "missing-gold", "question": "看不见的 gold"}],
    )
    out = tmp_path / "validate.json"

    assert eval_recall.validate_questions(questions, out) == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert any("不可见" in item or "missing-gold" in item for item in report["errors"])


def test_gold_helpers_and_scripts_do_not_delete_directories() -> None:
    files = [
        ROOT / "app" / "eval_gold.py",
        ROOT / "app" / "scope_govern.py",
        ROOT / "scripts" / "eval-recall.py",
        ROOT / "scripts" / "scope-govern.py",
        ROOT / "scripts" / "conflict-batch.py",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "rmtree" not in text
        assert "rm -rf" not in text
        assert "shutil.rmtree" not in text
    assert "never deletes directories" in (ROOT / "app" / "eval_gold.py").read_text(
        encoding="utf-8"
    )
    assert callable(eval_gold.backup_questions)
