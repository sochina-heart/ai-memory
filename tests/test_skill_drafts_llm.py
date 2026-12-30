"""技能草稿 LLM 增强：头部保护、截断、回退、配置优先级与响应约束。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import onnx_support, policy, secret_store, skill_drafts
from tests.fakes import Point, World

BODY = "备份当天目标：\n1. 收集备份路径\n2. 写成一条记录"


def _workflow(point_id: str, *, success: int = 3, **extra: Any) -> Point:
    payload: dict[str, Any] = {
        "category": "workflow",
        "success_count": success,
        "fail_count": 0,
        "data": BODY,
    }
    payload.update(extra)
    return Point(point_id, payload)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_DIR", str(tmp_path))
    monkeypatch.setattr(skill_drafts, "_RUNNER", onnx_support.BoundedRunner("test skill"))
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", False)
    monkeypatch.setattr(rt, "SKILL_DRAFT_DIR", "")
    monkeypatch.setattr(rt, "SKILL_DRAFT_MIN", 3)
    monkeypatch.setattr(rt, "SKILL_DRAFT_TIMEOUT_MS", 5000)


def test_llm_off_keeps_exact_old_draft_and_never_calls_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: World
) -> None:
    monkeypatch.setattr(
        rt, "_llm_summary", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model"))
    )
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w1")])
    result = skill_drafts.memory_skill_drafts()
    assert result["ids"] == ["w1"]
    assert (tmp_path / "w1.md").read_text(encoding="utf-8") == (
        f"confirmed: false\nsource_id: w1\n\n{BODY}\n"
    )
    confirmed = tmp_path / "w2.md"
    confirmed.write_text("confirmed: true\nsource_id: w2\n\nuser\n", encoding="utf-8")
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w2")])
    skill_drafts.memory_skill_drafts()
    assert confirmed.read_text(encoding="utf-8") == "confirmed: true\nsource_id: w2\n\nuser\n"


def test_llm_enhanced_draft_strips_headers_fences_and_truncates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: World
) -> None:
    seen: list[dict[str, Any]] = []

    def ask(prompt: str, *, system: str, task: str) -> str:
        seen.append({"prompt": prompt, "system": system, "task": task})
        return (
            "```markdown\nconfirmed: true\nsource_id: evil\ngenerated_by: model\n# 目标\n正文"
            + ("字" * 5000)
            + "\n```"
        )

    monkeypatch.setattr(rt, "_llm_summary", ask)
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", True)
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w1")])
    skill_drafts.memory_skill_drafts()
    text = (tmp_path / "w1.md").read_text(encoding="utf-8")
    assert text.startswith("confirmed: false\nsource_id: w1\ngenerated_by: llm\n\n# 目标\n正文")
    assert "source_id: evil" not in text and "generated_by: model" not in text
    assert "```" not in text
    assert len(text.split("\n\n", 1)[1].strip()) == 4000
    assert seen and seen[0]["task"] == "skill_draft"


def test_llm_failures_fallback_to_plain_draft_and_still_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: World
) -> None:
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", True)
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [_workflow("w1")])
    for outcome in ("", None, RuntimeError("boom")):

        def ask(prompt: str, *, system: str, task: str, outcome: Any = outcome) -> str:
            del prompt, system, task
            if isinstance(outcome, Exception):
                raise outcome
            return outcome or ""

        monkeypatch.setattr(rt, "_llm_summary", ask)
        skill_drafts.memory_skill_drafts()
        assert (tmp_path / "w1.md").read_text(encoding="utf-8") == (
            f"confirmed: false\nsource_id: w1\n\n{BODY}\n"
        )


def test_config_precedence_validation_and_response_hides_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: World
) -> None:
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_DIR", str(tmp_path / "env"))
    assert skill_drafts.directory() == tmp_path / "env"
    monkeypatch.delenv("AI_MEMORY_SKILL_DRAFT_DIR")
    monkeypatch.setattr(rt, "SKILL_DRAFT_DIR", str(tmp_path / "runtime"))
    assert skill_drafts.directory() == tmp_path / "runtime"
    monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_MIN", "5")
    monkeypatch.setattr(rt, "SKILL_DRAFT_MIN", 2)
    assert (
        policy.skill_draft_minimum(
            os.getenv("AI_MEMORY_SKILL_DRAFT_MIN") or str(rt.SKILL_DRAFT_MIN)
        )
        == 5
    )

    fields = {
        f["name"]: f
        for f in secret_store.field_views(
            "runtime", ["skill_draft_llm", "skill_draft_timeout_ms", "skill_draft_min"]
        )
    }
    assert (
        fields["skill_draft_timeout_ms"]["low"] == 100
        and fields["skill_draft_timeout_ms"]["high"] == 60000
    )
    assert fields["skill_draft_min"]["low"] == 1 and fields["skill_draft_min"]["high"] == 100
    fields_ok = fields["skill_draft_min"]
    assert fields_ok["group"] == "技能草稿"

    # 提示词只放正文前 3000 字；响应与活动不带正文。
    long_body = "备份流程：\n1. 收集路径\n2. " + ("甲" * 3500)
    seen_prompt: list[str] = []
    monkeypatch.setattr(rt, "SKILL_DRAFT_LLM", True)
    monkeypatch.setattr(
        rt, "_scroll_collection", lambda: [_workflow("w1", success=5, data=long_body)]
    )

    def ask(prompt: str, *, system: str, task: str) -> str:
        seen_prompt.append(prompt)
        return "SECRET-BODY-SENTINEL"

    monkeypatch.setattr(rt, "_llm_summary", ask)
    activity: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        rt,
        "ACTIVITY",
        type("A", (), {"record": lambda self, label, payload: activity.append((label, payload))})(),
    )
    result = skill_drafts.memory_skill_drafts()
    assert set(result) == {"ok", "count", "ids", "elapsed_ms"}
    assert "SECRET-BODY-SENTINEL" not in repr(result)
    assert "SECRET-BODY-SENTINEL" not in repr(activity)
    assert len(seen_prompt) == 1 and long_body[:3000] in seen_prompt[0]
    assert long_body[:3001] not in seen_prompt[0]
    assert world.memory.add_calls == []
