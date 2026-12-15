"""Reflexion-style evaluate + self-reflect planners (no I/O).

The client is the Actor. This service runs Evaluator and Self-Reflection,
then stores verbal lessons tagged with source `__self_evo__`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app import policy

SELF_EVO_SOURCE = "__self_evo__"
KIND_LESSON = "lesson"

_EVAL_RE = re.compile(
    r"^EVAL\s+(pass|fail|partial)\s+(\d+(?:\.\d+)?)\s+(.+\S)\s*$",
    re.IGNORECASE,
)
_LESSON_RE = re.compile(
    r"^LESSON\s+(preference|decision|gotcha|fact|workflow)\s+(.+\S)\s*$",
    re.IGNORECASE,
)
_CITE_RE = re.compile(r"^CITE\s+(\S+)\s*$", re.IGNORECASE)

EVALUATOR_PROMPT = (
    "你是 Evaluator。根据任务轨迹和结果，只输出一行：\n"
    "EVAL pass|fail|partial 0到1的分数 一句原因\n"
    "不要编造轨迹里没有的细节。无法判断时用 partial 和 0.5。"
)

REFLECT_PROMPT = (
    "你是 Self-Reflection。根据评估和轨迹，写出可复用的教训。"
    "每行一种：\n"
    "LESSON 类别 一句自包含教训\n"
    "CITE 被引用的记忆id（可选，只能引用给定列表里的 id）\n"
    "类别只能是 preference、decision、gotcha、fact、workflow。"
    "没有教训时只回复 NONE。不保存密钥。"
)


@dataclass(frozen=True)
class Evaluation:
    verdict: str
    score: float
    reason: str


@dataclass(frozen=True)
class Lesson:
    category: str
    text: str


@dataclass(frozen=True)
class ReflectPlan:
    evaluation: Evaluation
    lessons: list[Lesson]
    cite_ids: list[str]


def parse_evaluation(raw: str, *, keep_secrets: bool = False) -> Evaluation | None:
    for line in (raw or "").splitlines():
        text = line.strip()
        if not text:
            continue
        match = _EVAL_RE.match(text)
        if not match:
            continue
        verdict = match.group(1).lower()
        try:
            score = float(match.group(2))
        except ValueError:
            score = 0.5
        score = max(0.0, min(1.0, score))
        reason = match.group(3).strip()
        if not keep_secrets and policy.contains_secret(reason):
            return None
        return Evaluation(verdict, score, reason)
    return None


def parse_reflection(
    raw: str, *, allowed_cites: Sequence[str] = (), keep_secrets: bool = False
) -> tuple[list[Lesson], list[str]]:
    allowed = {item.strip() for item in allowed_cites if item and str(item).strip()}
    lessons: list[Lesson] = []
    cites: list[str] = []
    seen_text: set[str] = set()
    for line in (raw or "").splitlines():
        text = line.strip()
        if not text or text.upper() == "NONE":
            continue
        if match := _LESSON_RE.match(text):
            category = match.group(1).lower()
            lesson = match.group(2).strip()
            if not lesson or policy.looks_like_command(lesson):
                continue
            if not keep_secrets and policy.contains_secret(lesson):
                continue
            norm = policy.norm_text(lesson)
            if norm in seen_text:
                continue
            seen_text.add(norm)
            lessons.append(Lesson(category, lesson))
            continue
        if match := _CITE_RE.match(text):
            cite_id = match.group(1).strip()
            if cite_id in allowed and cite_id not in cites:
                cites.append(cite_id)
    return lessons, cites


def build_eval_prompt(*, trajectory: str, outcome: str, success: bool | None) -> str:
    hint = "未知"
    if success is True:
        hint = "成功"
    elif success is False:
        hint = "失败"
    return (
        f"结果提示: {hint}\n\n"
        f"轨迹:\n{(trajectory or '').strip()[:3000]}\n\n"
        f"结果:\n{(outcome or '').strip()[:1500]}"
    )


def build_reflect_prompt(
    *,
    evaluation: Evaluation,
    trajectory: str,
    outcome: str,
    cited: Sequence[str] = (),
) -> str:
    lines = [
        f"评估: EVAL {evaluation.verdict} {evaluation.score:.2f} {evaluation.reason}",
        "",
        "轨迹:",
        (trajectory or "").strip()[:2000] or "（无）",
        "",
        "结果:",
        (outcome or "").strip()[:1000] or "（无）",
        "",
        "可引用记忆 id:",
    ]
    if cited:
        lines.extend(f"- {item}" for item in cited[:24])
    else:
        lines.append("- （无）")
    return "\n".join(lines)


def plan_reflection(
    eval_raw: str,
    reflect_raw: str,
    *,
    allowed_cites: Sequence[str] = (),
    keep_secrets: bool = False,
) -> ReflectPlan | None:
    evaluation = parse_evaluation(eval_raw, keep_secrets=keep_secrets)
    if evaluation is None:
        return None
    allowed = [item.strip() for item in allowed_cites if item and str(item).strip()]
    lessons, model_cites = parse_reflection(
        reflect_raw, allowed_cites=allowed, keep_secrets=keep_secrets
    )
    # Client-provided cites always count; model may add more from the allow-list.
    cites = list(dict.fromkeys([*allowed, *model_cites]))
    return ReflectPlan(evaluation=evaluation, lessons=lessons, cite_ids=cites)
