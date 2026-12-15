from app.reflexion import (
    SELF_EVO_SOURCE,
    build_eval_prompt,
    parse_evaluation,
    parse_reflection,
    plan_reflection,
)


def test_parse_evaluation_and_lessons() -> None:
    evaluation = parse_evaluation("EVAL fail 0.2 port collision again")
    assert evaluation is not None
    assert evaluation.verdict == "fail"
    assert evaluation.score == 0.2

    lessons, cites = parse_reflection(
        "LESSON gotcha Prefer checking port 6333 before bind\nCITE mem-1\nCITE ghost",
        allowed_cites=["mem-1", "mem-2"],
    )
    assert len(lessons) == 1
    assert lessons[0].category == "gotcha"
    assert cites == ["mem-1"]


def test_plan_reflection_merges_client_cites() -> None:
    planned = plan_reflection(
        "EVAL pass 0.9 worked",
        "LESSON decision Keep hybrid search on\nCITE a2",
        allowed_cites=["a1", "a2"],
    )
    assert planned is not None
    assert planned.evaluation.verdict == "pass"
    assert planned.cite_ids == ["a1", "a2"]
    assert planned.lessons[0].text.startswith("Keep hybrid")
    assert SELF_EVO_SOURCE == "__self_evo__"
    assert "轨迹" in build_eval_prompt(trajectory="did x", outcome="ok", success=True)
