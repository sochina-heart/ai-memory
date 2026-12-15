"""Review triage: bucket rules, token overlap, and counts."""

from __future__ import annotations

from app import review_triage as triage
from app.review_triage import ACCEPT, HOLD, REJECT, SUGGEST

FACT = {
    "category": "fact",
    "data": "deploy uses the runtime venv on 3.14 and never the system python",
}
SUMMARY = {"source": "daily_summary", "category": "summary", "data": "一天里改了三处部署脚本"}


def _judge(payload: dict, text: str | None = None, **kwargs) -> triage.Verdict:
    body = text if text is not None else triage.text_of(payload)
    return triage.judge(tool=kwargs.pop("tool", "absorb"), payload=payload, text=body, **kwargs)


def test_daily_summary_accepts_without_reading() -> None:
    verdict = _judge(SUMMARY, tool="summary")
    assert verdict.bucket == ACCEPT
    assert verdict.reason == "summary_not_ranked"


def test_missing_and_hidden_points_reject() -> None:
    assert _judge({}, missing=True).reason == "point_missing"
    assert _judge(FACT, hidden=True).reason == "hidden"


def test_command_and_path_lines_reject() -> None:
    assert (
        _judge({"category": "command", "data": "systemctl restart ai-memory-mcp"}).bucket == REJECT
    )
    assert _judge({"category": "fact", "data": "/srv/data/document"}).reason == ("command_line")


def test_short_and_core_rows_reject() -> None:
    assert _judge({"category": "fact", "data": "好的"}).reason == "too_short"
    assert _judge({"category": "gotcha", "core": True, "data": "who: he 是谁"}).reason == (
        "core_slot"
    )


def test_duplicates_reject_and_close_calls_hold() -> None:
    assert _judge(FACT, duplicate_kind="queue", duplicate_of="x").reason == "duplicate_in_queue"
    assert _judge(FACT, duplicate_kind="exact", duplicate_of="x").bucket == REJECT
    near = _judge(FACT, duplicate_kind="near", duplicate_of="x", duplicate_score=0.91)
    assert near.reason == "duplicate_near" and near.score == 0.91
    close = _judge(FACT, duplicate_kind="near", duplicate_of="x", duplicate_score=0.71)
    assert close.bucket == HOLD and close.reason == "possible_duplicate"


def test_long_and_low_confidence_rows_hold() -> None:
    long_text = "fact " * 200
    assert _judge({"category": "fact", "data": long_text}).reason == "too_long"
    low = _judge({"category": "fact", "data": FACT["data"], "provenance_confidence": 0.1})
    assert low.reason == "low_confidence"


def test_novel_fact_suggests_and_unknown_holds() -> None:
    assert _judge(FACT).bucket == SUGGEST
    decided = _judge({"category": "decision", "data": "先把基线补齐再谈合入"})
    assert decided.bucket == SUGGEST
    assert _judge({"category": "noise", "data": FACT["data"]}).reason == "unclassified"
    assert _judge({"category": "", "data": FACT["data"]}).reason == "unclassified"


def test_tokens_use_cjk_bigrams_and_jaccard_is_symmetric() -> None:
    left = triage.tokens("部署脚本在 服务器 上运行")
    right = triage.tokens("部署脚本在 服务器 上跑")
    assert "部署" in left
    assert 0.5 < triage.jaccard(left, right) < 1.0
    assert triage.jaccard(left, right) == triage.jaccard(right, left)
    assert triage.jaccard(left, frozenset()) == 0.0


def test_tally_counts_every_bucket() -> None:
    verdicts = [
        triage.Verdict(ACCEPT, "summary_not_ranked"),
        triage.Verdict(REJECT, "too_short"),
        triage.Verdict(SUGGEST, "novel_fact"),
    ]
    assert triage.tally(verdicts) == {ACCEPT: 1, REJECT: 1, SUGGEST: 1, HOLD: 0}
