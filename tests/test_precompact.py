"""压缩前自动存档：PreCompact hook、ai-memory archive 与安装事件。"""

from __future__ import annotations

import importlib.util
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import review_queue
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ai_memory_cli_precompact", ROOT / "cli" / "ai-memory.py"
)
assert _spec and _spec.loader
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


class _FakeRPC:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.timeout = 8.0
        self._conn = None

    def call(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, dict(args)))
        result = self.outcome
        if callable(result):
            result = result(name, args)
        if isinstance(result, BaseException):
            raise result
        return result, 1.0

    def close(self) -> None:
        pass


@pytest.fixture()
def hook_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    base = tmp_path / "hookbase"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "HOOK_BASE", base)
    monkeypatch.setattr(cli, "HOOK_LOG", base / "hook.log")
    monkeypatch.setattr(cli, "HOOK_STATE", base / "state")
    monkeypatch.setattr(cli, "HOOK_CACHE", base / "hook-cache.json")
    monkeypatch.setattr(cli, "HOOK_TRACE", base / "hook-trace.log")
    return SimpleNamespace(base=base, state=base / "state", outbox=base / "outbox.jsonl")


def _run_precompact_hook(
    monkeypatch: pytest.MonkeyPatch,
    outcome: Any,
    *,
    text: str = "x" * 200,
    session: str | None = "s1",
    path: str = "stub.jsonl",
    kind: str = "precompact",
) -> _FakeRPC:
    monkeypatch.setattr(cli, "_transcript_tail", lambda file, limit=12000: text)
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "gitee.com/org/repo")
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC(outcome)
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)
    payload = (
        {"transcript_path": path, "session_id": session}
        if session is not None
        else {"transcript_path": path}
    )
    result = cli._hook_stop(
        "claude",
        "PreCompact",
        payload,
        "/cwd",
        session,
        time.perf_counter(),
        kind,
    )
    assert result == 0
    return fake


@pytest.mark.parametrize("name", ["PreCompact", "pre-compact", "pre_compact"])
def test_cmd_hook_routes_all_precompact_aliases_to_precompact_stop(
    monkeypatch: pytest.MonkeyPatch, hook_dirs: SimpleNamespace, name: str
) -> None:
    del hook_dirs
    payload = {
        "hook_event_name": name,
        "cwd": "/work/project",
        "session_id": "s1",
        "transcript_path": "/tmp/t.jsonl",
    }
    monkeypatch.setattr(cli, "_read_stdin", lambda: json.dumps(payload))
    monkeypatch.setattr(cli, "_trace", lambda *args, **kwargs: None)
    captured: list[tuple[Any, ...]] = []

    def fake_stop(
        client: str,
        event: str,
        got: dict[str, Any],
        cwd: str,
        session_id: str | None,
        started: float,
        kind: str = "stop",
    ) -> int:
        captured.append((client, event, cwd, session_id, kind, got))
        return 0

    monkeypatch.setattr(cli, "_hook_stop", fake_stop)
    assert cli.cmd_hook("claude") == 0
    assert captured
    assert captured[0][0] == "claude"
    assert captured[0][1] == "PreCompact"
    assert captured[0][4] == "precompact"


def test_precompact_dedup_key_is_separate_from_stop_and_uses_path_without_session(
    hook_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _run_precompact_hook(monkeypatch, {"ok": True, "facts": 1}, session="s1", kind="stop")
    assert len(fake.calls) == 1
    assert cli._already_done("stop:s1") is True

    fake = _run_precompact_hook(
        monkeypatch, {"ok": True, "facts": 1}, session="s1", kind="precompact"
    )
    assert len(fake.calls) == 1
    assert cli._already_done("precompact:s1") is True

    # 同一个键第二次跳过，不再调用 memory_absorb。
    fake = _run_precompact_hook(
        monkeypatch, {"ok": True, "facts": 1}, session="s1", kind="precompact"
    )
    assert fake.calls == []

    # 没有 session_id 时用 transcript 路径做键。
    fake = _run_precompact_hook(
        monkeypatch,
        {"ok": True, "facts": 1},
        session=None,
        path="/tmp/conv.jsonl",
        kind="precompact",
    )
    assert len(fake.calls) == 1
    assert cli._already_done("precompact:/tmp/conv.jsonl") is True


def test_precompact_skips_without_transcript_short_text_or_done_key(
    hook_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "proj")
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC({"ok": True, "facts": 1})
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)

    # 没有 transcript
    assert (
        cli._hook_stop("claude", "PreCompact", {}, "/cwd", "s1", time.perf_counter(), "precompact")
        == 0
    )
    # 正文不足 120 字
    monkeypatch.setattr(cli, "_transcript_tail", lambda file, limit=12000: "x" * 119)
    assert (
        cli._hook_stop(
            "claude",
            "PreCompact",
            {"transcript_path": "t.jsonl", "session_id": "s1"},
            "/cwd",
            "s1",
            time.perf_counter(),
            "precompact",
        )
        == 0
    )
    # 已经做过
    cli._mark_done("precompact:s2", {"project": "proj"})
    monkeypatch.setattr(cli, "_transcript_tail", lambda file, limit=12000: "y" * 500)
    assert (
        cli._hook_stop(
            "claude",
            "PreCompact",
            {"transcript_path": "t.jsonl", "session_id": "s2"},
            "/cwd",
            "s2",
            time.perf_counter(),
            "precompact",
        )
        == 0
    )
    assert fake.calls == []


def test_precompact_hook_calls_memory_absorb_with_hook_writer_and_source(
    hook_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _run_precompact_hook(monkeypatch, {"ok": True, "facts": 2})
    assert len(fake.calls) == 1
    name, args = fake.calls[0]
    assert name == "memory_absorb"
    assert args.get("provenance_writer", "hook") == "hook"
    assert "hook:precompact" in args["source"]
    assert args["project"] == "gitee.com/org/repo"
    assert len(args["transcript"]) >= 120


def test_precompact_transport_failure_goes_to_outbox_without_killing_hook(
    hook_dirs: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_precompact_hook(monkeypatch, cli.TransportError("连接失败"))
    rows = [
        json.loads(line)
        for line in hook_dirs.outbox.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["key"] == "precompact:s1"
    assert row["tool"] == "memory_absorb"
    assert "hook:precompact" in row["args"]["source"]


def test_absorb_from_precompact_stages_and_queues_without_storing_transcript(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "review.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(rt, "REVIEW_SCOPE", "low_trust")
    transcript = "user: we move the queue to redis. " * 8
    world.memory.llm.responses = ["FACT fact the queue is redis"]

    result = bg.memory_absorb(
        transcript,
        source="host:ws-test;hook:precompact;client:claude",
    )

    assert result["ok"] is True
    assert result["queued"] is True
    assert result["facts"] == 0
    assert result["ids"] == []
    drained = bg.drain_absorb_job()
    assert drained is not None
    assert drained["ok"] is True and drained["facts"] == 1
    assert len(drained["ids"]) == 1
    point_id = drained["ids"][0]
    payload = world.points[point_id]
    assert payload["provenance_writer"] == "hook"
    assert "staging" in payload
    row = review_queue.get(database, point_id)
    assert row is not None and row["tool"] == "absorb" and row["status"] == "pending"
    blob = json.dumps(world.points, ensure_ascii=False, default=str)
    assert "we move the queue to redis" not in blob
    import sqlite3

    connection = sqlite3.connect(database)
    try:
        stored = connection.execute("SELECT * FROM review_item").fetchall()
    finally:
        connection.close()
    assert stored and all("we move the queue to redis" not in repr(r) for r in stored)


def test_archive_file_reads_jsonl_tail_or_plain_text_and_calls_absorb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    jsonl = tmp_path / "conv.jsonl"
    lines = [
        json.dumps({"role": "user", "content": "之前的话"}),
        json.dumps({"role": "assistant", "content": "A" * 200}),
    ]
    jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
    plain = tmp_path / "plain.txt"
    plain.write_text("B" * 25000, encoding="utf-8")
    short = tmp_path / "short.txt"
    short.write_text("太短", encoding="utf-8")

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(cfg: dict[str, Any], tool: str, args: dict[str, Any]) -> tuple[Any, float]:
        calls.append((tool, args))
        return {"ok": True, "facts": 1, "skipped": 0}, 1.0

    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", fake_call)

    assert cli.main(["archive", "--file", str(jsonl)]) == 0
    assert calls and calls[-1][0] == "memory_absorb"
    parsed_body = calls[-1][1]
    assert parsed_body["source"].endswith("cli:precompact")
    assert parsed_body["provenance_writer"] == "hook"
    assert "user: 之前的话" in parsed_body["transcript"]

    assert cli.main(["archive", "--file", str(plain), "--project", "ai-memory"]) == 0
    assert len(calls[-1][1]["transcript"]) == 20000
    assert calls[-1][1]["project"] == "ai-memory"

    calls.clear()
    assert cli.main(["archive", "--file", str(short)]) == 0
    assert calls == []
    assert "跳过" in capsys.readouterr().out


def test_archive_output_includes_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "plain.txt"
    plain.write_text("D" * 200, encoding="utf-8")

    def fake_call(cfg: dict[str, Any], tool: str, args: dict[str, Any]) -> tuple[Any, float]:
        return {"ok": True, "facts": 0, "skipped": 0, "queued": True}, 1.0

    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", fake_call)

    assert cli.main(["archive", "--file", str(plain)]) == 0
    assert "queued=true" in capsys.readouterr().out


def test_archive_without_file_reads_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("C" * 300))
    text = cli._archive_text(None)
    assert text == "C" * 300


def test_default_install_events_include_precompact_only_for_supported_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli.CLIENTS["claude"]["events"] == (
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "PreCompact",
    )
    assert cli.CLIENTS["codex"]["events"] == (
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "PreCompact",
    )
    assert cli.CLIENTS["codebuddy"]["events"] == (
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "PreCompact",
    )
    assert cli.CLIENTS["workbuddy"]["events"] == ("SessionStart", "SessionEnd")
    assert cli.CLIENTS["trae"]["events"] == ("SessionStart", "Stop")
    assert cli.CLIENTS["grok"]["events"] == ("SessionStart", "Stop", "PreCompact")
    assert cli.CLIENTS["cursor"]["events"] == ("SessionStart", "Stop", "PreCompact")
    assert cli.CLIENTS["qoder"]["events"] == (
        "SessionStart",
        "UserPromptSubmit",
        "Stop",
        "PreCompact",
    )

    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    configs: dict[str, Path] = {}
    for name, spec in list(cli.CLIENTS.items()):
        path = tmp_path / f"{name}.json"
        path.write_text("{}", encoding="utf-8")
        configs[name] = path
        monkeypatch.setitem(cli.CLIENTS, name, {**spec, "config": lambda p=path: p})

    assert cli.cmd_install_hooks([]) == 0
    for name, path in configs.items():
        data = json.loads(path.read_text(encoding="utf-8"))
        hooks = data.get("hooks") or {}
        spec = cli.CLIENTS[name]
        if name in {"claude", "codebuddy", "codex", "grok", "cursor", "qoder"}:
            assert cli._event_key(spec, "PreCompact") in hooks, name
        else:
            assert cli._event_key(spec, "PreCompact") not in hooks, name
        if name in {"claude", "codebuddy", "codex", "qoder"}:
            assert cli._event_key(spec, "UserPromptSubmit") in hooks, name
        else:
            assert cli._event_key(spec, "UserPromptSubmit") not in hooks, name
