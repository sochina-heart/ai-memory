"""Triage pass: queue reading, corpus indexing, bucket counts, and apply."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import ai_memory_runtime as rt
from app import policy, review_queue
from app import review_triage_job as job
from tests.fakes import World

NOW = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)
SUMMARY = "2026-12-12 的 workbuddy 记录集中在 WSL 环境调整与工具链排障，没有新增功能"
FACT = "前端部署到 服务器 统一用 scripts/deploy-frontend.sh，私钥走 SSH_KEY 环境变量"
COMMAND = "/srv/deploy/data/document/ai-memory"


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    fake = World()
    monkeypatch.setattr(rt, "QDRANT_CLIENT", fake.qdrant)
    monkeypatch.setattr(rt, "COLLECTION", "ai-memory")
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "reviews.sqlite")
    return fake


def _queue(memory_id: str, *, tool: str = "absorb", payload: dict | None = None) -> None:
    review_queue.enqueue(
        rt.BACKUP_HISTORY_DB,
        tool=tool,
        memory_id=memory_id,
        user_id="project:abc",
        project="demo",
        now=NOW,
    )
    if payload is not None:
        payload.setdefault("scope_id", "project:abc")
        rt.QDRANT_CLIENT.world.points[memory_id] = payload


def test_pass_buckets_rows_and_writes_a_report(world: World, tmp_path: Path) -> None:
    _queue(
        "s1",
        tool="summary",
        payload={"source": "daily_summary", "category": "summary", "data": SUMMARY},
    )
    _queue("f1", payload={"category": "fact", "data": FACT})
    _queue("c1", payload={"category": "fact", "data": COMMAND})
    _queue("m1")  # no point behind it

    result = job.run(dry_run=True, directory=tmp_path / "reports")

    assert result["pending"] == 4
    assert result["counts"] == {"accept": 1, "reject": 2, "suggest": 1, "hold": 0}
    assert result["applied"] == {}
    report = Path(result["report"])
    assert report.is_file()
    assert "## accept（1）" in report.read_text(encoding="utf-8")


def test_visible_corpus_skips_staged_and_hidden_points(world: World) -> None:
    for point_id, extra in (
        ("v1", {}),
        ("s1", {"staging": True}),
        ("h1", {"invalid_at": "2026-12-01T00:00:00+00:00"}),
    ):
        world.points[point_id] = {"user_id": "project:abc", "data": FACT, **extra}

    corpus = job.visible_corpus(["project:abc"])

    assert corpus["count"] == 1
    assert list(corpus["digest"].values()) == ["v1"]


def test_exact_duplicate_of_a_visible_memory_rejects(world: World) -> None:
    world.points["v1"] = {"user_id": "project:abc", "data": FACT}
    _queue("f1", payload={"category": "fact", "data": FACT})

    result = job.run(dry_run=True, directory=Path(rt.BACKUP_HISTORY_DB).parent / "reports")

    assert result["counts"] == {"accept": 0, "reject": 1, "suggest": 0, "hold": 0}
    payload = (Path(rt.BACKUP_HISTORY_DB).parent / "reports" / "latest.json").read_text(
        encoding="utf-8"
    )
    assert "duplicate_exact" in payload


def test_triage_due_follows_the_interval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app import ai_memory_background as bg
    from app import schedule_plan

    state = tmp_path / "triage-state.json"
    monkeypatch.setattr(bg, "_triage_state_path", lambda: state)
    monkeypatch.setattr(rt, "TRIAGE_INTERVAL", 86400)
    stagger = schedule_plan.stagger_seconds("triage")
    day = datetime(2026, 12, 13, 4, 30, tzinfo=UTC)

    # No state file: the first pass is always due.
    assert not state.exists()
    assert bg._triage_due(day)

    # A bare date is the old daily 04:30 slot, local to the caller's zone,
    # plus the priority stagger for the job.
    state.write_text('{"last_run": "2026-12-13"}', encoding="utf-8")
    assert not bg._triage_due(datetime(2026, 12, 13, 4, 31, tzinfo=UTC))
    due = datetime(2026, 12, 14, 4, 30, tzinfo=UTC) + timedelta(seconds=stagger)
    assert not bg._triage_due(due - timedelta(minutes=1))
    assert bg._triage_due(due)

    # An ISO stamp is used as-is: a day plus stagger later is due.
    state.write_text('{"last_run": "2026-12-13T04:30:00+00:00"}', encoding="utf-8")
    due = datetime(2026, 12, 14, 4, 30, tzinfo=UTC) + timedelta(seconds=stagger)
    assert not bg._triage_due(due - timedelta(minutes=1))
    assert bg._triage_due(due)

    # A half-day interval is due once twelve hours plus stagger have passed.
    monkeypatch.setattr(rt, "TRIAGE_INTERVAL", 43200)
    due = datetime(2026, 12, 13, 16, 30, tzinfo=UTC) + timedelta(seconds=stagger)
    assert not bg._triage_due(due - timedelta(minutes=1))
    assert bg._triage_due(due)


def test_parse_clock_and_buckets_fall_back_instead_of_raising() -> None:
    assert policy.parse_clock("04:30", (0, 0)) == (4, 30)
    assert policy.parse_clock("23:59", (0, 0)) == (23, 59)
    assert policy.parse_clock("24:10", (1, 1)) == (1, 1)
    assert policy.parse_clock("half past four", (1, 1)) == (1, 1)
    assert policy.parse_clock("", (1, 1)) == (1, 1)
    assert policy.parse_triage_buckets("reject, accept ,bogus") == ("reject", "accept")
    assert policy.parse_triage_buckets("") == ("reject", "accept")
    assert policy.parse_triage_buckets("suggest") == ("suggest",)


def test_suggest_auto_ok_safe_tools_ignore_confidence() -> None:
    # absorb / pii / fact_audit accept is safe unread, so confidence is irrelevant.
    for tool in ("absorb", "pii", "fact_audit"):
        assert job._suggest_auto_ok({"tool": tool, "confidence": None}, 0.6)
        assert job._suggest_auto_ok({"tool": tool, "confidence": 0.1}, 0.6)


def test_suggest_auto_ok_other_tools_need_confidence() -> None:
    assert job._suggest_auto_ok({"tool": "distill", "confidence": 0.6}, 0.6)
    assert job._suggest_auto_ok({"tool": "distill", "confidence": 0.9}, 0.6)
    assert not job._suggest_auto_ok({"tool": "distill", "confidence": 0.59}, 0.6)
    assert not job._suggest_auto_ok({"tool": "distill", "confidence": None}, 0.6)


def _record(memory_id: str, tool: str, confidence: float | None) -> dict:
    return {
        "memory_id": memory_id,
        "bucket": "suggest",
        "tool": tool,
        "confidence": confidence,
    }


def test_apply_suggest_accepts_only_safe_or_high_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_decide(body: dict) -> tuple[int, dict]:
        calls.append(body["memory_id"])
        return 200, {"ok": True}

    monkeypatch.setattr(job.review_api, "decide", fake_decide)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    records = [
        _record("a", "absorb", None),
        _record("b", "distill", 0.8),
        _record("c", "distill", 0.4),
        _record("d", "distill", None),
        _record("e", "pii", None),
    ]

    outcomes = job.apply(records, ("suggest",))

    assert set(calls) == {"a", "b", "e"}
    assert outcomes["accepted"] == 3
    assert outcomes["failed"] == 0


def test_apply_suggest_threshold_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_decide(body: dict) -> tuple[int, dict]:
        calls.append(body["memory_id"])
        return 200, {"ok": True}

    monkeypatch.setattr(job.review_api, "decide", fake_decide)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.9)

    outcomes = job.apply([_record("b", "distill", 0.8)], ("suggest",))

    assert calls == []
    assert outcomes["accepted"] == 0


def test_apply_default_buckets_never_touch_suggest(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_decide(body: dict) -> tuple[int, dict]:
        calls.append(body["memory_id"])
        return 200, {"ok": True}

    monkeypatch.setattr(job.review_api, "decide", fake_decide)

    outcomes = job.apply([_record("a", "absorb", None)], ("reject", "accept"))

    assert calls == []
    assert outcomes["accepted"] == 0


def test_evaluate_records_provenance_confidence(world: World) -> None:
    _queue("f1", payload={"category": "fact", "data": FACT, "provenance_confidence": 0.7})
    _queue("f2", payload={"category": "fact", "data": FACT + " 另一条不同的事实内容"})

    records, _ = job.evaluate(job.pending_rows(rt.BACKUP_HISTORY_DB))

    by_id = {record["memory_id"]: record for record in records}
    assert by_id["f1"]["confidence"] == 0.7
    assert by_id["f2"]["confidence"] is None


def test_run_appends_to_rolling_archive_and_keeps_latest(world: World, tmp_path: Path) -> None:
    from app import report_archive

    _queue("f1", payload={"category": "fact", "data": FACT})
    directory = tmp_path / "reports"

    job.run(dry_run=True, directory=directory)
    _queue("f2", payload={"category": "fact", "data": FACT + " 又一条不同的事实"})
    job.run(dry_run=True, directory=directory)

    assert (directory / "latest.json").is_file()
    assert (directory / "latest.md").is_file()
    assert not list(directory.glob("triage-*.json"))  # no one-file-per-pass anymore
    assert len(report_archive.records(directory, "triage")) == 2


def test_migrate_legacy_reports_folds_and_removes_originals(world: World, tmp_path: Path) -> None:
    from app import report_archive

    directory = tmp_path / "reports"
    directory.mkdir(parents=True)
    (directory / "triage-20261201T000000Z.json").write_text('{"counts": {"reject": 1}}')
    (directory / "triage-20261201T000000Z.md").write_text("# old")
    (directory / "triage-20261202T000000Z.json").write_text('{"counts": {"reject": 2}}')
    (directory / "latest.json").write_text('{"counts": {}}')

    folded = job.migrate_legacy_reports(directory)

    assert folded == 2
    assert not list(directory.glob("triage-*.json"))
    assert not list(directory.glob("triage-*.md"))
    assert (directory / "latest.json").is_file()
    rows = report_archive.records(directory, "triage")
    assert {r["_archive"]["id"] for r in rows} == {"20261201T000000Z", "20261202T000000Z"}


def _llm_records() -> list[dict]:
    return [
        {
            "memory_id": "h1",
            "tool": "distill",
            "bucket": "hold",
            "reason": "规则拿不准",
            "confidence": None,
            "text": "待复核",
        },
        {
            "memory_id": "s_none",
            "tool": "distill",
            "bucket": "suggest",
            "reason": "像新事实",
            "confidence": None,
            "text": "待复核",
        },
        {
            "memory_id": "s_low",
            "tool": "distill",
            "bucket": "suggest",
            "reason": "像新事实",
            "confidence": 0.3,
            "text": "低置信",
        },
        {
            "memory_id": "s_high",
            "tool": "distill",
            "bucket": "suggest",
            "reason": "像新事实",
            "confidence": 0.9,
            "text": "高置信",
        },
        {
            "memory_id": "safe1",
            "tool": "absorb",
            "bucket": "suggest",
            "reason": "安全工具",
            "confidence": None,
            "text": "安全",
        },
        {
            "memory_id": "accept1",
            "tool": "distill",
            "bucket": "accept",
            "reason": "可接受",
            "confidence": None,
            "text": "接受",
        },
    ]


def test_triage_llm_off_is_noop_and_rule_flow_still_applies(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app import triage_llm
    from tests.fakes import FakeLLM

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", False)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    fake = FakeLLM()
    records = _llm_records()
    stats = triage_llm.review_records(records, llm=fake)

    assert stats["enabled"] is False
    assert stats["reviewed"] == 0 and stats["updated"] == 0
    assert fake.calls == []
    assert all(row.get("confidence_source") != "llm" for row in records)

    calls: list[dict] = []

    def fake_decide(body: dict) -> tuple[int, dict]:
        calls.append(body)
        return 200, {"ok": True}

    monkeypatch.setattr(job.review_api, "decide", fake_decide)
    monkeypatch.setattr(triage_llm, "_invoke", lambda prompt, llm: _boom("off"))
    _queue("c1", tool="absorb", payload={"category": "fact", "data": COMMAND})
    directory = tmp_path / "reports"
    result = job.run(dry_run=False, directory=directory)

    assert result["pending"] == 1
    assert result["applied"]["rejected"] == 1
    assert calls == [{"memory_id": "c1", "decision": "reject"}]
    body = json.loads((directory / "latest.json").read_text(encoding="utf-8"))
    assert body["meta"]["llm"]["enabled"] is False
    assert body["records"][0]["confidence_source"] != "llm"


def _boom(label: str):
    raise AssertionError(label)


def test_triage_llm_only_reviews_eligible_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.8)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 8)
    prompts: list[str] = []

    def fake_invoke(prompt: str, llm: object) -> str:
        prompts.append(prompt)
        return '{"items": []}'

    monkeypatch.setattr(triage_llm, "_invoke", fake_invoke)
    records = _llm_records()
    stats = triage_llm.review_records(records)

    assert stats["enabled"] is True
    assert stats["reviewed"] == 3
    assert len(prompts) == 1
    prompt = prompts[0]
    for memory_id in ("h1", "s_none", "s_low"):
        assert f"memory_id={memory_id}" in prompt
    for memory_id in ("s_high", "safe1", "accept1"):
        assert f"memory_id={memory_id}" not in prompt


def test_triage_llm_rewrites_bucket_confidence_and_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 8)
    monkeypatch.setattr(rt, "LLM_MODEL", "test-model")
    records = _llm_records()[:2]
    raw = json.dumps(
        {
            "items": [
                {
                    "memory_id": "h1",
                    "bucket": "suggest",
                    "confidence": 0.77,
                    "reason": "模型认为是可接受的新事实",
                },
                {
                    "memory_id": "s_none",
                    "bucket": "reject",
                    "confidence": 0.22,
                    "reason": "与其他条目重复",
                },
            ]
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(triage_llm, "_invoke", lambda prompt, llm: raw)
    stats = triage_llm.review_records(records)

    assert stats["updated"] == 2
    first, second = records
    assert first["bucket"] == "suggest"
    assert first["reason"] == "模型认为是可接受的新事实"
    assert first["confidence"] == 0.77
    assert first["confidence_source"] == "llm"
    assert first["rule_bucket"] == "hold"
    assert first["rule_reason"] == "规则拿不准"
    assert first["llm_reason"] == "模型认为是可接受的新事实"
    assert first["llm_model"] == "test-model"
    assert first["llm_prompt_version"] == "triage-v1"
    assert second["bucket"] == "reject"
    assert second["confidence"] == 0.22


def test_triage_llm_timeout_and_errors_keep_rule_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 1)

    records = _llm_records()[:1]
    monkeypatch.setattr(rt, "TRIAGE_LLM_TIMEOUT_MS", 100)

    def slow(prompt: str, llm: object) -> str:
        time.sleep(0.25)
        return '{"items": []}'

    monkeypatch.setattr(triage_llm, "_invoke", slow)
    stats = triage_llm.review_records(records)
    assert stats["failed"] == 1 and stats["updated"] == 0
    assert records[0]["bucket"] == "hold"
    assert records[0]["reason"] == "规则拿不准"
    assert "confidence_source" not in records[0]

    # One exception in a batch must not stop later batches or alter their row.
    two = _llm_records()[:2]
    calls = {"n": 0}

    def flaky(prompt: str, llm: object) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("model down")
        return json.dumps(
            {
                "items": [
                    {
                        "memory_id": "s_none",
                        "bucket": "suggest",
                        "confidence": 0.7,
                        "reason": "第二批成功",
                    }
                ]
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(rt, "TRIAGE_LLM_TIMEOUT_MS", 2000)
    monkeypatch.setattr(triage_llm, "_invoke", flaky)
    stats = triage_llm.review_records(two)
    assert stats["failed"] == 1 and stats["updated"] == 1
    assert two[0]["bucket"] == "hold" and "confidence_source" not in two[0]
    assert two[1]["bucket"] == "suggest" and two[1]["confidence"] == 0.7

    # Unparseable JSON behaves like a failed batch.
    three = _llm_records()[:1]
    monkeypatch.setattr(triage_llm, "_invoke", lambda prompt, llm: "not json at all")
    stats = triage_llm.review_records(three)
    assert stats["failed"] == 1 and stats["updated"] == 0
    assert three[0]["bucket"] == "hold" and three[0]["reason"] == "规则拿不准"


def test_triage_llm_clears_secret_or_pii_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 8)
    records = _llm_records()[:2]
    raw = json.dumps(
        {
            "items": [
                {
                    "memory_id": "h1",
                    "bucket": "accept",
                    "confidence": 0.9,
                    "reason": "password: hunter2hunter2",
                },
                {
                    "memory_id": "s_none",
                    "bucket": "suggest",
                    "confidence": 0.8,
                    "reason": "联系人 a@b.com",
                },
            ]
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(triage_llm, "_invoke", lambda prompt, llm: raw)
    triage_llm.review_records(records)

    for row in records:
        assert row["llm_reason"] == ""
        assert row["reason"] == row["rule_reason"]
        assert "hunter2" not in json.dumps(row, ensure_ascii=False)
        assert "a@b.com" not in json.dumps(row, ensure_ascii=False)


def test_triage_llm_respects_per_run_limit_and_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 3)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 2)
    records = [
        {"memory_id": f"m{i}", "tool": "distill", "bucket": "hold", "reason": "r", "text": "x"}
        for i in range(1, 6)
    ]
    prompts: list[str] = []

    def capture(prompt: str, llm: object) -> str:
        prompts.append(prompt)
        return '{"items": []}'

    monkeypatch.setattr(triage_llm, "_invoke", capture)
    stats = triage_llm.review_records(records)

    assert stats["reviewed"] == 3
    assert len(prompts) == 2
    assert "memory_id=m1" in prompts[0] and "memory_id=m2" in prompts[0]
    assert "memory_id=m3" not in prompts[0]
    assert "memory_id=m3" in prompts[1] and "memory_id=m1" not in prompts[1]
    assert all("memory_id=m4" not in p and "memory_id=m5" not in p for p in prompts)


def test_triage_llm_apply_requires_confidence_and_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import memory_audit

    calls: list[str] = []

    def fake_decide(body: dict) -> tuple[int, dict]:
        calls.append(body["memory_id"])
        return 200, {"ok": True}

    monkeypatch.setattr(job.review_api, "decide", fake_decide)
    monkeypatch.setattr(memory_audit, "remember", lambda *args, **kwargs: None)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)

    def row(memory_id: str, bucket: str, confidence: float) -> dict:
        return {
            "memory_id": memory_id,
            "tool": "distill",
            "bucket": bucket,
            "confidence": confidence,
            "confidence_source": "llm",
        }

    records = [
        row("r_hi", "reject", 0.9),
        row("r_lo", "reject", 0.59),
        row("a_hi", "accept", 0.9),
        row("a_lo", "accept", 0.59),
        row("s_hi", "suggest", 0.9),
        row("s_lo", "suggest", 0.59),
    ]
    outcomes = job.apply(records, ("reject", "accept", "suggest"))

    assert set(calls) == {"r_hi", "a_hi", "s_hi"}
    assert outcomes == {"accepted": 2, "rejected": 1, "failed": 0}

    calls.clear()
    protected = [
        {"memory_id": "c", "tool": "absorb", "bucket": "suggest", "core": True},
        {"memory_id": "p", "tool": "absorb", "bucket": "suggest", "protected": True},
        {"memory_id": "v", "tool": "absorb", "bucket": "suggest", "private": True},
        {"memory_id": "ok", "tool": "absorb", "bucket": "suggest"},
    ]
    outcomes = job.apply(protected, ("suggest",))
    assert calls == ["ok"]
    assert outcomes == {"accepted": 1, "rejected": 0, "failed": 0}


def test_triage_llm_apply_writes_a_separate_audit_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import memory_audit

    audits: list[tuple[str, list[str], str]] = []

    def remember(event: str, ids: list[str], *, tool: str = "") -> None:
        audits.append((event, list(ids), tool))

    monkeypatch.setattr(job.review_api, "decide", lambda body: (200, {"ok": True}))
    monkeypatch.setattr(memory_audit, "remember", remember)
    records = [
        {
            "memory_id": "r1",
            "tool": "distill",
            "bucket": "reject",
            "confidence": 0.9,
            "confidence_source": "llm",
        },
        {
            "memory_id": "a1",
            "tool": "distill",
            "bucket": "accept",
            "confidence": 0.9,
            "confidence_source": "llm",
        },
    ]
    job.apply(records, ("reject", "accept"))

    assert audits == [
        ("triage_llm_rejected", ["r1"], "triage"),
        ("triage_llm_accepted", ["a1"], "triage"),
    ]


def test_triage_report_has_confidence_columns_and_repeatable_llm_answers(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app import triage_llm

    monkeypatch.setattr(rt, "TRIAGE_LLM_REVIEW", True)
    monkeypatch.setattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6)
    monkeypatch.setattr(rt, "TRIAGE_LLM_LIMIT", 20)
    monkeypatch.setattr(rt, "TRIAGE_LLM_BATCH", 8)
    monkeypatch.setattr(rt, "LLM_MODEL", "test-model")
    raw = json.dumps(
        {
            "items": [
                {
                    "memory_id": "f1",
                    "bucket": "suggest",
                    "confidence": 0.85,
                    "reason": "模型稳定判断",
                }
            ]
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(triage_llm, "_invoke", lambda prompt, llm: raw)
    _queue(
        "f1",
        tool="distill",
        payload={"category": "fact", "data": FACT, "provenance_confidence": 0.2},
    )
    directory = tmp_path / "reports"

    first = job.run(dry_run=True, directory=directory)
    first_body = json.loads((directory / "latest.json").read_text(encoding="utf-8"))
    markdown = (directory / "latest.md").read_text(encoding="utf-8")
    second = job.run(dry_run=True, directory=directory)
    second_body = json.loads((directory / "latest.json").read_text(encoding="utf-8"))

    assert first["pending"] == second["pending"] == 1
    assert "| 项目 | 原因 | 置信度 | 来源 |" in markdown
    assert "0.85" in markdown and "| llm |" in markdown
    fields = ("bucket", "confidence", "confidence_source", "reason", "llm_model")
    assert {key: first_body["records"][0][key] for key in fields} == {
        "bucket": "suggest",
        "confidence": 0.85,
        "confidence_source": "llm",
        "reason": "模型稳定判断",
        "llm_model": "test-model",
    }
    assert {key: first_body["records"][0][key] for key in fields} == {
        key: second_body["records"][0][key] for key in fields
    }
    assert first_body["meta"]["llm"]["enabled"] is True
