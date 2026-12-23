"""Git 变更决策接入：commit 解析与渲染、低信誉导入、dry_run、批量跳过与 MCP 契约。"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from app import (
    access_tokens,
    ai_memory_background,
    ai_memory_mcp,
    git_import,
    import_support,
    policy,
    secret_store,
    transcript_import,
)
from app import (
    ai_memory_background as bg,
)
from app import (
    ai_memory_runtime as rt,
)
from tests import marks

ROOT = Path(__file__).resolve().parents[1]
USER = marks.test_user("alice")


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(rt, "GIT_IMPORT", True)
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    yield


def _commits(items: Any) -> str:
    return json.dumps(items, ensure_ascii=False)


def _long_commit(
    message: str = "决定把队列统一切到 Redis 并保留回溯日志", **extra: Any
) -> dict[str, Any]:
    item = {"message": message + "。" * 120}
    item.update(extra)
    return item


def _absorb(**outcome: Any) -> Any:
    calls: list[dict[str, Any]] = []

    def fake(
        text: str,
        *,
        project: str | None,
        source: str,
        dry_run: bool,
        provenance_writer: str,
    ) -> dict[str, Any]:
        calls.append(
            {
                "text": text,
                "project": project,
                "source": source,
                "dry_run": dry_run,
                "provenance_writer": provenance_writer,
            }
        )
        return dict(outcome)

    return fake, calls


def test_disabled_switch_refuses_without_absorb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "GIT_IMPORT", False)
    fake, calls = _absorb()
    monkeypatch.setattr(bg, "memory_absorb", fake)
    result = git_import.memory_import_git(_commits([_long_commit()]))
    assert result["ok"] is False
    assert result["error"] == "git import is disabled"
    assert calls == []


def test_parse_commits_rejects_empty_invalid_and_scalars() -> None:
    assert git_import._parse_commits("") == ([], "commits is empty")
    assert git_import._parse_commits("   ") == ([], "commits is empty")
    assert git_import._parse_commits("{bad") == ([], "commits must be valid JSON")
    assert git_import._parse_commits("123") == ([], "commits must be a JSON array or object")
    assert git_import._parse_commits('"hello"') == (
        [],
        "commits must be a JSON array or object",
    )
    assert git_import._parse_commits('[1, null, "x"]') == ([], "commits has no objects")
    items, error = git_import._parse_commits('[1, {"message": "m"}, "x"]')
    assert error == "" and items == [{"message": "m"}]
    assert git_import._parse_commits('{"message": "m"}') == ([{"message": "m"}], "")


def test_render_commit_orders_diff_before_message_and_truncates() -> None:
    assert git_import.render_commit({"diff": "d"}) == ""
    rendered = git_import.render_commit(
        {"sha": "abc123", "diff": "D" * 5000, "message": "M" * 3000}
    )
    assert rendered.startswith("commit: abc123\n\ndiff summary:\n")
    assert rendered.index("diff summary:") < rendered.index("commit message:")
    assert "D" * 4000 in rendered and "D" * 4001 not in rendered
    assert "M" * 2000 in rendered and "M" * 2001 not in rendered

    aliased = git_import.render_commit(
        {"id": "def456", "diff_summary": 12345, "message": "说明"}
    )
    assert aliased.startswith("commit: def456\n\ndiff summary:\n12345")
    assert "commit message:\n说明" in aliased


def test_scope_error_prevents_absorb(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, facts=1)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    monkeypatch.setattr(
        rt,
        "_write_scope",
        lambda project: ("global", None, "global", None, "unknown project"),
    )
    result = git_import.memory_import_git(_commits([_long_commit()]))
    assert result["ok"] is False
    assert result["error"] == "unknown project"
    assert calls == []


def test_dry_run_counts_preview_without_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, preview=[{"text": "a"}, {"text": "b"}], facts=9)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    result = git_import.memory_import_git(
        _commits([_long_commit(), _long_commit("另一条决策", sha="b2")]),
        dry_run=True,
    )
    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["commits"] == 2
    assert result["imported"] == 2
    assert result["facts"] == 4
    assert result["count"] == 4
    assert result["queued"] == 0
    assert result["ids"] == []
    assert len(calls) == 2
    assert all(call["source"] == "import:git" for call in calls)
    assert all(call["dry_run"] is True for call in calls)
    assert all(call["provenance_writer"] == policy.IMPORT_WRITER for call in calls)


def test_real_import_collects_ids_queued_and_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, queued=True, ids=["id1", "id2"], facts=2)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    result = git_import.memory_import_git(_commits([_long_commit()]))
    assert result["ok"] is True
    assert result["dry_run"] is False
    assert result["imported"] == 1
    assert result["queued"] == 1
    assert result["facts"] == 2
    assert result["count"] == 2
    assert result["ids"] == ["id1", "id2"]
    assert calls[0]["dry_run"] is False
    assert calls[0]["provenance_writer"] == "import"


def test_short_commits_are_skipped_while_others_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, queued=True, ids=["ok"], facts=1)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    result = git_import.memory_import_git(
        _commits([{"message": "太短"}, _long_commit(), {"message": ""}])
    )
    assert result["ok"] is True
    assert result["commits"] == 3
    assert result["skipped"] == 2
    assert result["imported"] == 1
    assert len(calls) == 1


def test_absorb_exceptions_and_failures_skip_single_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def flaky(text: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        calls.append(text)
        if "bad" in text:
            raise RuntimeError("absorb boom")
        if "failed" in text:
            return {"ok": False, "error": "refused"}
        return {"ok": True, "queued": True, "ids": ["good"], "facts": 1}

    monkeypatch.setattr(bg, "memory_absorb", flaky)
    result = git_import.memory_import_git(
        _commits(
            [
                _long_commit("bad commit"),
                _long_commit("failed commit"),
                _long_commit("good commit"),
            ]
        )
    )
    assert result["ok"] is True
    assert result["skipped"] == 2
    assert result["imported"] == 1
    assert result["ids"] == ["good"]
    assert len(calls) == 3


def test_commits_are_truncated_to_50(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, facts=1)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    batch = [_long_commit(f"提交 {i}") for i in range(55)]
    result = git_import.memory_import_git(_commits(batch))
    assert result["commits"] == 50
    assert result["truncated"] is True
    assert result["imported"] == 50
    assert len(calls) == 50

    short = git_import.memory_import_git(_commits(batch[:3]))
    assert short["truncated"] is False


def test_response_shape_and_finish_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, _calls = _absorb(ok=True, queued=True, ids=["m1"], facts=2)
    monkeypatch.setattr(bg, "memory_absorb", fake)
    finished: list[str] = []
    real_finish = rt._finish

    def traced_finish(result: dict[str, Any], started: float, scope: str) -> dict[str, Any]:
        finished.append(scope)
        return real_finish(result, started, scope)

    monkeypatch.setattr(rt, "_finish", traced_finish)
    result = git_import.memory_import_git(_commits([_long_commit()]))
    assert set(result) >= {
        "ok",
        "dry_run",
        "commits",
        "imported",
        "facts",
        "queued",
        "skipped",
        "ids",
        "truncated",
        "count",
    }
    assert finished == ["memory_import_git"]


def test_import_support_fact_count_and_shared_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, calls = _absorb(ok=True, preview=[{"text": "a"}], facts=2)
    monkeypatch.setattr(ai_memory_background, "memory_absorb", fake)
    outcome = import_support.absorb_import(
        "text", project=None, source=git_import.IMPORT_SOURCE, dry_run=True
    )
    assert outcome["ok"] is True
    assert calls[0]["provenance_writer"] == policy.IMPORT_WRITER
    assert import_support.fact_count(outcome, dry_run=True) == 1
    assert import_support.fact_count({"facts": 3}, dry_run=False) == 3
    assert import_support.fact_count({"facts": -1}, dry_run=False) == 0
    assert import_support.fact_count({"facts": True}, dry_run=False) == 0
    assert import_support.fact_count({}, dry_run=False) == 0
    assert import_support.fact_count({}, dry_run=True) == 0


def test_transcript_import_still_reuses_import_support() -> None:
    assert hasattr(transcript_import, "policy")
    assert transcript_import.import_support is import_support


def test_runtime_switches_and_secret_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_GIT_IMPORT", raising=False)
    assert "AI_MEMORY_GIT_IMPORT" in ai_memory_background._RUNTIME_HOT
    rt.reload_operator_switches()
    assert rt.GIT_IMPORT is False
    monkeypatch.setenv("AI_MEMORY_GIT_IMPORT", "true")
    rt.reload_operator_switches()
    assert rt.GIT_IMPORT is True
    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert fields["git_import"].group == "记忆与检索"
    monkeypatch.delenv("AI_MEMORY_GIT_IMPORT", raising=False)


def test_mcp_exposes_guarded_tool_and_read_token_is_denied() -> None:
    tool = ai_memory_mcp.memory_import_git
    assert callable(tool)
    signature = inspect.signature(tool)
    assert list(signature.parameters) == ["commits", "project", "dry_run"]
    assert "memory_import_git" not in access_tokens._WRITE

    token = access_tokens._CURRENT.set(
        access_tokens.Grant("read", "project", "p1", "t")
    )
    try:
        denied = tool(_commits([_long_commit()]))
        assert denied["ok"] is False
        assert denied["error"] == "forbidden"
    finally:
        access_tokens._CURRENT.reset(token)


def test_mcp_guard_reports_service_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "missing_runtime_config", lambda: ["llm"])
    result = ai_memory_mcp.memory_import_git(_commits([_long_commit()]))
    assert result == {"ok": False, "error": "service unavailable", "missing": ["llm"]}
