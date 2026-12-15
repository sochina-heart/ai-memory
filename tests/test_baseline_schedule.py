"""今晚一次的检索扫测：窗口、60 问重试和审核门禁写入。

用临时密钥库和假的 memory_search，不连 Qdrant、不调模型、不读仓库的 data/。
重试用连续调用 run_once 表达，不真的睡 60 秒。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search, secret_store
from app import baseline_schedule as bs

_ENV_KEYS = (
    "AI_MEMORY_SECRETS_PATH",
    "AI_MEMORY_SECRETS_KEY_FILE",
    "AI_MEMORY_SECRETS_KEY",
    "AI_MEMORY_SECRETS_OVERLAY",
    "AI_MEMORY_BASELINE_ONCE",
    "AI_MEMORY_REVIEW_GATE",
    "AI_MEMORY_SECRET_POLICY",
    "AI_MEMORY_EVOLVE",
    "AI_MEMORY_DAILY_SUMMARY",
    "AI_MEMORY_COLD",
    "AI_MEMORY_PURGE",
    "AI_MEMORY_BACKUP_INTERVAL",
    "AI_MEMORY_ACTIVITY",
    "AI_MEMORY_ACTIVITY_ORIGINS",
    "AI_MEMORY_RERANK_BUCKET_LEARN",
    "AI_MEMORY_TRUST_DEFAULT",
    "AI_MEMORY_TRUST_LOW",
    "AI_MEMORY_TRUST_HIGH",
    "AI_MEMORY_GAP_COSINE_MIN",
    "AI_MEMORY_GAP_RRF_MIN",
    "AI_MEMORY_GAP_KEEP_DAYS",
)


class _Search:
    """记录每次检索的参数；按调用序号注入失败或异常。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_at: set[int] = set()
        self.raise_at: set[int] = set()

    def __call__(self, question: str, *, limit: int, mode: str) -> dict[str, Any]:
        self.calls.append(
            {
                "question": question,
                "limit": limit,
                "mode": mode,
                "quiet": bool(rt.QUIET_READ.get()),
            }
        )
        index = len(self.calls)
        if index in self.raise_at:
            raise RuntimeError("search is down")
        if index in self.fail_at:
            return {"ok": False}
        return {"ok": True, "results": [{"memory": "x" * 40}]}


@pytest.fixture()
def night(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Search]:
    saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
    saved_review = rt.REVIEW_GATE
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    search = _Search()
    monkeypatch.setattr(ai_memory_search, "memory_search", search)
    yield search
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    rt.REVIEW_GATE = saved_review


def _zone() -> Any:
    return datetime.now().astimezone().tzinfo


def _at(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=_zone())


def _marker(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "data" / "baseline-2026-12-12.json").read_text(encoding="utf-8"))


def _selected_runtime(tmp_path: Path) -> dict[str, Any]:
    database = tmp_path / "secrets.sqlite"
    store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
    try:
        rows = store.list_public("runtime")
        return next(row["public"] for row in rows if row.get("selected"))
    finally:
        store.close()


# --- 问句和开关 ------------------------------------------------------------


def test_questions_have_sixty_items_in_four_groups() -> None:
    asked = bs.questions()
    assert len(asked) == 60
    assert asked[0] == "Which note mentions sh00mark?"
    assert sum(q.startswith("Which note mentions sh") for q in asked) == 15
    assert sum(q.startswith("Which notes mention mh") for q in asked) == 15
    assert sum(q.startswith("What is the recorded value for up") for q in asked) == 15
    assert sum(q.startswith("What does ab") for q in asked) == 15


def test_enabled_respects_pytest_and_the_operator_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert bs.enabled() is False  # PYTEST_CURRENT_TEST 一定存在

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for raw in ("0", "false", "no", "off"):
        monkeypatch.setenv("AI_MEMORY_BASELINE_ONCE", raw)
        assert bs.enabled() is False
    monkeypatch.setenv("AI_MEMORY_BASELINE_ONCE", "1")
    assert bs.enabled() is True
    monkeypatch.delenv("AI_MEMORY_BASELINE_ONCE", raising=False)
    assert bs.enabled() is True


# --- 窗口 ------------------------------------------------------------------


def test_outside_the_window_does_not_write_or_search(night: _Search, tmp_path: Path) -> None:
    bs.run_once(now=_at(2026, 12, 12, 22, 11))
    assert not (tmp_path / "data" / "baseline-2026-12-12.json").exists()
    assert night.calls == []

    bs.run_once(now=_at(2026, 12, 13, 8, 0))
    assert not (tmp_path / "data" / "baseline-2026-12-12.json").exists()
    assert night.calls == []


def test_window_bounds_include_start_and_exclude_deadline() -> None:
    start, end = bs.window(_at(2026, 12, 12, 22, 12))
    inside_start = _at(2026, 12, 12, 22, 12)
    before_start = _at(2026, 12, 12, 22, 11)
    before_end = _at(2026, 12, 13, 7, 59)
    deadline = _at(2026, 12, 13, 8, 0)

    assert start <= inside_start < end
    assert before_start < start
    assert start <= before_end < end
    assert deadline == end


# --- 扫测和审核门禁 --------------------------------------------------------


def test_successful_sweep_opens_the_gate(night: _Search, tmp_path: Path) -> None:
    body = bs.run_once(now=_at(2026, 12, 12, 22, 12))

    assert body["ok"] is True
    marker = _marker(tmp_path)
    assert marker["queries"] == 60
    assert marker["succeeded"] == 60
    assert marker["attempts"] == 1
    assert marker["gate_attempts"] == 1
    assert marker["sweep_ok"] is True
    assert marker["review_gate"] is True
    assert marker["finished"] is True
    assert rt.REVIEW_GATE is True
    assert _selected_runtime(tmp_path)["review_gate"] is True
    assert len(night.calls) == 60
    assert all(
        call["quiet"] and call["mode"] == "hybrid" and call["limit"] == 5 for call in night.calls
    )
    # 标记里没有 recall / top1 / 弃答率这些指标字段，只有说明没有它们的 note。
    assert not any(
        word in key.lower() for key in marker for word in ("recall", "top1", "abstain", "弃答")
    )


def test_failed_first_attempt_retries_without_opening_the_gate(
    night: _Search, tmp_path: Path
) -> None:
    night.fail_at = {1, 61}
    body = bs.run_once(now=_at(2026, 12, 12, 22, 12))

    assert body["ok"] is False
    assert body["finished"] is False
    assert "稍后重试" in body["error"]
    assert rt.REVIEW_GATE is False
    marker = _marker(tmp_path)
    assert marker["attempts"] == 1
    assert marker["succeeded"] == 59
    assert marker["review_gate"] is False

    bs.run_once(now=_at(2026, 12, 12, 22, 13))
    assert len(night.calls) == 120
    assert _marker(tmp_path)["attempts"] == 2
    assert rt.REVIEW_GATE is False


def test_three_failed_sweeps_open_the_gate_anyway(night: _Search, tmp_path: Path) -> None:
    night.fail_at = {1, 61, 121}
    moment = _at(2026, 12, 12, 22, 12)
    for _ in range(3):
        body = bs.run_once(now=moment)

    assert body["ok"] is False
    assert body["review_gate"] is True
    assert body["finished"] is True
    assert "门禁" in body["error"]
    marker = _marker(tmp_path)
    assert marker["attempts"] == 3
    assert rt.REVIEW_GATE is True


def test_an_exception_counts_as_one_failed_question_and_continues(
    night: _Search, tmp_path: Path
) -> None:
    night.raise_at = {1}

    body = bs.run_once(now=_at(2026, 12, 12, 22, 12))

    assert len(night.calls) == 60
    assert body["succeeded"] == 59
    assert body["finished"] is False
    assert body["review_gate"] is False
    assert rt.REVIEW_GATE is False


def test_gate_write_failure_keeps_the_finished_sweep_for_retry(
    night: _Search, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bs, "_open_review_gate", lambda: "配置写不进去")

    body = bs.run_once(now=_at(2026, 12, 12, 22, 12))

    assert body["succeeded"] == 60
    assert body["sweep_ok"] is True
    assert body["review_gate"] is False
    assert body["finished"] is False
    assert body["error"] == "配置写不进去"
    assert _marker(tmp_path)["gate_attempts"] == 1

    bs.run_once(now=_at(2026, 12, 12, 22, 13))
    assert len(night.calls) == 60  # 扫测已完成，只再写门禁
    assert _marker(tmp_path)["gate_attempts"] == 2


def test_three_failed_gate_writes_stop_retrying(
    night: _Search, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bs, "_open_review_gate", lambda: "配置写不进去")
    moment = _at(2026, 12, 12, 22, 12)
    for _ in range(3):
        bs.run_once(now=moment)

    marker = _marker(tmp_path)
    assert marker["finished"] is True
    assert marker["review_gate"] is False
    assert marker["ok"] is False
    assert marker["sweep_ok"] is True
    assert marker["gate_attempts"] == 3

    result = bs.run_once(now=moment)
    assert result == {"ok": True, "skipped": True, "reason": "already ran"}
    assert len(night.calls) == 60
    assert _marker(tmp_path)["gate_attempts"] == 3


def test_a_prior_attempt_opens_the_gate_at_the_deadline(night: _Search, tmp_path: Path) -> None:
    night.fail_at = {1}
    bs.run_once(now=_at(2026, 12, 12, 22, 12))
    assert _marker(tmp_path)["review_gate"] is False

    body = bs.run_once(now=_at(2026, 12, 13, 8, 0))

    assert body["review_gate"] is True
    assert body["finished"] is True
    assert len(night.calls) == 60


def test_loop_without_any_sweep_closes_the_window(
    night: _Search, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = _at(2026, 12, 13, 8, 0)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # noqa: ANN401
            return closed

    monkeypatch.setattr(bs, "datetime", _FixedDatetime)
    monkeypatch.setattr(bs, "enabled", lambda: True)
    bs.loop()

    marker = _marker(tmp_path)
    assert marker["skipped"] is True
    assert marker["reason"] == "window closed"
    assert marker["review_gate"] is False
    assert marker["attempts"] == 0
    assert night.calls == []

    # 没有标记文件时 run_once 仍不写，也不检索。
    fresh = tmp_path / "data" / "baseline-2026-12-12.json"
    fresh.unlink()
    bs.run_once(now=closed)
    assert not fresh.exists()
    assert night.calls == []


def test_a_settled_marker_is_a_noop(night: _Search, tmp_path: Path) -> None:
    bs.run_once(now=_at(2026, 12, 12, 22, 12))
    assert _marker(tmp_path)["review_gate"] is True

    result = bs.run_once(now=_at(2026, 12, 12, 22, 13))

    assert result == {"ok": True, "skipped": True, "reason": "already ran"}
    assert len(night.calls) == 60
    assert bs._settled({"finished": True, "review_gate": True}) is True
    assert bs._settled({"finished": False, "review_gate": True}) is False
