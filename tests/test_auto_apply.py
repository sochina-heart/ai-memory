"""Shared advisory auto-apply: master switch, safety predicate, decide reuse."""

from __future__ import annotations

import pytest

from app import ai_memory_runtime as rt
from app import auto_apply


def _decide_recorder(calls: list, ok: bool = True, applied: bool = True):
    def decide(suggestion_id: str, decision: str) -> dict:
        calls.append((suggestion_id, decision))
        return {"ok": ok, "applied": applied}

    return decide


def test_enabled_follows_the_master_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    assert auto_apply.enabled() is True
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    assert auto_apply.enabled() is False


def test_disabled_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    calls: list = []

    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": {"action": "alias"}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls),
    )

    assert out == {"applied": 0, "failed": 0, "skipped": 0}
    assert calls == []


def test_per_class_on_overrides_the_master_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", False)
    calls: list = []
    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": {"action": "merge"}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls),
        on=True,
    )
    assert calls == [("a", "accepted")]
    assert out == {"applied": 1, "failed": 0, "skipped": 0}

    calls.clear()
    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": {"action": "merge"}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls),
        on=None,
    )
    assert calls == []
    assert out == {"applied": 0, "failed": 0, "skipped": 0}


def test_accepts_undecided_safe_and_skips_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    calls: list = []

    out = auto_apply.apply_pending(
        read_suggestions=lambda: {
            "a": {"action": "alias"},
            "b": {"action": "alias"},
            "c": {"action": "review"},
        },
        read_decisions=lambda: {"b": {"decision": "accepted"}},
        decide=_decide_recorder(calls),
        safe=lambda item: item.get("action") == "alias",
    )

    assert calls == [("a", "accepted")]
    assert out == {"applied": 1, "failed": 0, "skipped": 2}


def test_no_predicate_accepts_every_undecided(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    calls: list = []

    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": {}, "b": {}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls),
    )

    assert {sid for sid, _ in calls} == {"a", "b"}
    assert out == {"applied": 2, "failed": 0, "skipped": 0}


def test_failed_apply_is_counted_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    calls: list = []

    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": {}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls, ok=False, applied=False),
    )

    assert calls == [("a", "accepted")]
    assert out == {"applied": 0, "failed": 1, "skipped": 0}


def test_non_dict_suggestions_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "ADVISORY_AUTO_APPLY", True)
    calls: list = []

    out = auto_apply.apply_pending(
        read_suggestions=lambda: {"a": "not-a-dict", "b": {}},
        read_decisions=lambda: {},
        decide=_decide_recorder(calls),
    )

    assert calls == [("b", "accepted")]
    assert out == {"applied": 1, "failed": 0, "skipped": 0}
