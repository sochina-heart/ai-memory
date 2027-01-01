"""cli/ai_memory.py 的纯函数测试：不联网、不碰服务端。

覆盖解析、渲染、配置优先级三块——这是 CLI 里唯一有逻辑的部分；
RPC 本身是薄封装，靠 ai-memory health / session-start 的实际运行验证。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import ssl
import stat
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ai_memory_cli", ROOT / "cli" / "ai-memory.py")
assert _spec and _spec.loader
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


def test_parse_payload_accepts_sse_and_plain_json():
    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n'
    assert cli._parse_payload(sse)["result"]["ok"] is True
    assert cli._parse_payload('{"a":1}')["a"] == 1


def test_parse_payload_raises_transport_error_on_garbage():
    try:
        cli._parse_payload("<html>502</html>")
    except cli.TransportError:
        return
    raise AssertionError("非 JSON 响应应当抛 TransportError")


def test_content_text_joins_text_parts():
    result = {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
    assert cli._content_text(result) == "ab"


def test_render_search_lists_ids_and_counts():
    data = {
        "project": "ai-memory",
        "mode": "hybrid",
        "results": [
            {"id": "abc-1", "memory": "  多\n空格  ", "category": "gotcha", "score": 0.5},
        ],
    }
    out = cli.render_search(data, 12.0)
    assert "1 条" in out and "project=ai-memory" in out and "12ms" in out
    assert "abc-1" in out and "[gotcha]" in out
    assert "多 空格" in out  # 空白被压平


def test_render_search_handles_empty_result():
    out = cli.render_search({"results": []}, 3.0)
    assert "没搜到" in out


def test_render_brief_shows_core_and_recent():
    data = {
        "project": "p",
        "total": 184,
        "core": [{"slot": "who", "memory": "身份"}],
        "memories": [{"category": "fact", "memory": "近期", "created_at": "2026-12-07T00:00:00Z"}],
    }
    out = cli.render_brief(data, 5.0)
    assert "[核心]" in out and "(who) 身份" in out
    assert "[近期高价值]" in out and "2026-12-07" in out
    assert "1/184" in out


def test_render_brief_flags_empty_project():
    out = cli.render_brief({"total": 0, "core": [], "memories": []}, 1.0)
    assert "没有记忆" in out


def test_render_write_reads_ids_from_add_shape():
    data = {
        "ok": True,
        "ids": ["id-1"],
        "added": [{"id": "id-1", "event": "ADD"}],
        "project": "p",
        "category": "gotcha",
    }
    out = cli.render_write(data, 9.0)
    assert "event=ADD" in out and "id=id-1" in out and "category=gotcha" in out


def test_render_write_marks_dedupe_and_pointer_warning():
    deduped = cli.render_write({"ok": True, "ids": [], "deduped": [{"id": "x"}]}, 1.0)
    assert "deduped" in deduped
    warn = cli.render_write({"ok": True, "id": "y", "pointer_required": True}, 1.0)
    assert "secret_ref" in warn and "⚠" in warn


def test_load_config_env_overrides_and_pin_normalised():
    import os

    old = {k: os.environ.get(k) for k in ("AI_MEMORY_TOKEN", "AI_MEMORY_PIN", "AI_MEMORY_MCP_URL")}
    os.environ.update(
        AI_MEMORY_TOKEN="tok",
        AI_MEMORY_PIN="ab:cd:ef",
        AI_MEMORY_MCP_URL="https://example.test:1234/mcp",
    )
    try:
        cfg = cli.load_config()
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert cfg["token"] == "tok"
    assert cfg["pin_sha256"] == "ABCDEF"
    assert cfg["url"].endswith("/mcp")


# --------------------------------------------------------------------------- TLS


def _self_signed_pem(path: Path) -> Path:
    """写一张最小自签证书，够 create_default_context(cafile=...) 用。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ModuleNotFoundError:  # pragma: no cover - 依赖缺失时才跳过
        pytest.skip("cryptography 不可用，跳过 CA 文件存在的用例")

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ai-memory-cli-test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


def _https_client(*, ca: str, pin: str):
    return cli.Client({"url": "https://memory.test:8765/mcp", "ca": ca, "pin_sha256": pin})


def test_context_refuses_https_without_ca_or_pin(tmp_path):
    client = _https_client(ca=str(tmp_path / "missing-ca.pem"), pin="")
    with pytest.raises(cli.TransportError) as excinfo:
        client._context()
    assert "pin" in str(excinfo.value)


def test_context_accepts_https_without_ca_when_pin_is_set(tmp_path):
    client = _https_client(ca=str(tmp_path / "missing-ca.pem"), pin="A" * 64)
    context = client._context()
    assert isinstance(context, ssl.SSLContext)
    # 只认指纹：链校验必须关掉，且不连网。
    assert context.verify_mode == ssl.CERT_NONE


def test_context_uses_a_real_ca_file_without_pinning(tmp_path):
    ca = _self_signed_pem(tmp_path / "ca.pem")
    client = _https_client(ca=str(ca), pin="")
    context = client._context()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_context_returns_none_for_http_even_without_pin(tmp_path):
    client = cli.Client({"url": "http://memory.test:8765/mcp", "ca": "", "pin_sha256": ""})
    assert client._context() is None


def _boom(message):
    raise AssertionError(message)


class _FakeClient:
    def __init__(self):
        self.calls = []

    def call(self, name, args):
        self.calls.append((name, args))
        return {"ok": True}, 1.0


def test_collect_core_fetches_project_layer_concurrently(monkeypatch):
    import threading

    threads = []

    class _CoreClient:
        def __init__(self, cfg=None):
            self.cfg = cfg or {"timeout": 8}
            self.timeout = 0

        def call(self, name, args):
            assert name == "memory_core_get"
            threads.append(threading.get_ident())
            if args.get("project"):
                return {
                    "ok": True,
                    "slots": {
                        "where": {"memory": "project-where"},
                        "task": {"memory": "project-task"},
                    },
                }, 1.0
            return {
                "ok": True,
                "slots": {
                    "who": {"memory": "global-who"},
                    "where": {"memory": "global-where"},
                },
            }, 1.0

        def close(self):
            pass

    monkeypatch.setattr(cli, "Client", _CoreClient)
    slots = cli._collect_core(_CoreClient({"timeout": 8}), "proj")

    assert slots["who"]["memory"] == "global-who"
    assert slots["where"]["memory"] == "global-where"
    assert slots["task"]["memory"] == "project-task"
    assert len(threads) == 2 and threads[0] != threads[1]


def _decision_payload():
    return {"prompt": "以后都用中文回答，记住这个约定", "cwd": "/tmp/proj"}


def test_maybe_remember_reuses_client_and_project(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: _boom("重复解析 git"))
    monkeypatch.setattr(cli, "_call", lambda *a, **k: _boom("重复建连接"))
    monkeypatch.setattr(cli, "_log", lambda *a, **k: None)
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")

    cli.maybe_remember(
        _decision_payload(), {}, client=client, project="gitee.com/sochina/ai-memory"
    )

    assert len(client.calls) == 1
    name, args = client.calls[0]
    assert name == "memory_add"
    assert args["project"] == "gitee.com/sochina/ai-memory"
    assert args["category"] == "preference"
    assert args["source"] == "host:ws-test;hook:auto"


def test_maybe_remember_without_client_keeps_legacy_path(monkeypatch):
    calls = []

    def fake_call(cfg, tool, args):
        calls.append((tool, args))
        return {"ok": True}, 1.0

    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "fallback/project")
    monkeypatch.setattr(cli, "_call", fake_call)
    monkeypatch.setattr(cli, "_log", lambda *a, **k: None)
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")

    cli.maybe_remember(_decision_payload(), {})

    assert len(calls) == 1
    assert calls[0][0] == "memory_add"
    assert calls[0][1]["project"] == "fallback/project"


def test_project_from_git_parses_common_remotes():
    import re

    cases = {
        "git@github.com:Org/Repo.git": "github.com/Org/Repo",
        "https://github.com/Org/Repo": "github.com/Org/Repo",
        "ssh://git@host.example:2222/team/repo.git": None,  # 端口形式不猜，回落 slug
    }
    # 只验证正则分支与 _project_from_git 一致的两种主形态
    cleaned = re.sub(r"\.git$", "", "git@github.com:Org/Repo.git", flags=re.I)
    m = re.match(r"^(?:ssh://)?(?:[^@]+@)?([^:/]+):(.+)$", cleaned)
    assert m and f"{m.group(1)}/{m.group(2)}" == cases["git@github.com:Org/Repo.git"]
    cleaned = re.sub(r"\.git$", "", "https://github.com/Org/Repo", flags=re.I)
    m = re.match(r"^[a-z]+://(?:[^@/]+@)?([^/]+)/(.+)$", cleaned, re.I)
    assert m and f"{m.group(1)}/{m.group(2)}" == cases["https://github.com/Org/Repo"]


# --------------------------------------------------------------------------- 多客户端 hook


def test_hook_cwd_prefers_payload_fields_then_env(monkeypatch):
    monkeypatch.setattr(cli.os, "getcwd", lambda: "C:/fallback")
    assert cli._hook_cwd({"cwd": "C:/a"}) == "C:/a"
    assert cli._hook_cwd({"workingDirectory": "C:/b"}) == "C:/b"
    assert cli._hook_cwd({"workspaceFolders": [{"path": "C:/c"}]}) == "C:/c"
    monkeypatch.setenv("WORKBUDDY_WORKSPACE", "C:/env")
    assert cli._hook_cwd({}) == "C:/env"
    monkeypatch.delenv("WORKBUDDY_WORKSPACE")
    monkeypatch.delenv("CODEBUDDY_WORKSPACE", raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.setenv("PWD", "C:/pwd")
    assert cli._hook_cwd({}) == "C:/pwd"


def test_project_from_svn_reads_repository_root(tmp_path, monkeypatch):
    import sqlite3

    wc = tmp_path / ".svn"
    wc.mkdir()
    db = wc / "wc.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE REPOSITORY (id INTEGER PRIMARY KEY, root TEXT)")
    conn.execute(
        "INSERT INTO REPOSITORY (id, root) VALUES (1, 'svn://172.31.19.20:8088/lcjsj/diag-pub/')"
    )
    conn.commit()
    conn.close()
    nested = tmp_path / "trunk" / "src"
    nested.mkdir(parents=True)

    assert cli._project_from_svn(str(nested)) == "svn://172.31.19.20:8088/lcjsj/diag-pub"
    monkeypatch.setattr(cli, "_project_from_git", lambda cwd: None)
    assert cli._project_slug(str(nested)) == "svn://172.31.19.20:8088/lcjsj/diag-pub"
    monkeypatch.setattr(cli, "_project_from_svn", lambda cwd: None)
    assert cli._project_slug(str(nested)) == "src"


def test_project_slug_folds_version_dirs_and_workbuddy_paths():
    assert cli._project_slug("C:/soft/WorkBuddy/versions/5.12.3") == "workbuddy"
    assert cli._project_slug("C:/Users/x/WorkBuddy/spaces/2026_12_08_08-23-49") == "workbuddy"
    assert cli._project_slug("") is None


def test_transcript_tail_extracts_roles_and_skips_tool_calls(tmp_path):
    path = tmp_path / "t.jsonl"
    rows = [
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "装到 document 下"}]},
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "text": "不该出现"},
                    {"type": "text", "text": "好"},
                ],
            },
        },
        {"type": "system", "message": {"role": "system", "content": "也不该出现"}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    text = cli._transcript_tail(str(path))
    assert "user: 装到 document 下" in text
    assert "assistant: 好" in text
    assert "不该出现" not in text
    assert cli._transcript_tail(str(tmp_path / "missing.jsonl")) == ""


def test_transcript_path_accepts_client_specific_keys():
    for key in ("transcript_path", "transcriptPath", "session_file", "rollout_path"):
        assert cli._transcript_path({key: "C:/x.jsonl"}) == "C:/x.jsonl"
    assert cli._transcript_path({}) is None


def test_ai_memory_hooks_recognises_wrapper_and_ignores_others():
    entries = [
        {"hooks": [{"type": "command", "command": "rtk hook claude"}]},
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "C:/Users/x/.ai-memory-hook/ai-memory-brief-claude.cmd",
                }
            ]
        },
    ]
    found = cli._ai_memory_hooks(entries)
    assert len(found) == 1
    assert "ai-memory-brief-claude" in found[0]["command"]


def test_clients_registry_covers_installed_editors():
    for name in ("claude", "codebuddy", "workbuddy", "codex", "trae", "grok", "cursor", "qoder"):
        spec = cli._client_spec(name)
        assert spec, name
        assert spec["events"], name
        assert callable(spec["config"]), name
    assert cli._client_spec("nope") is None
    # WorkBuddy 没有 Stop，只有 SessionEnd
    assert cli.CLIENTS["workbuddy"]["events"] == ("SessionStart", "SessionEnd")
    assert "UserPromptSubmit" in cli.CLIENTS["claude"]["events"]
    assert "UserPromptSubmit" in cli.CLIENTS["codebuddy"]["events"]
    assert cli.CLIENTS["grok"]["events"] == ("SessionStart", "Stop", "PreCompact")
    assert cli.CLIENTS["cursor"]["style"] == "flat"
    assert cli.CLIENTS["cursor"]["event_names"]["SessionStart"] == "sessionStart"
    assert "UserPromptSubmit" in cli.CLIENTS["qoder"]["events"]


def test_hook_reply_uses_client_specific_context_field():
    assert cli._hook_reply("claude", "SessionStart", "ctx") == {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "ctx"}
    }
    assert cli._hook_reply("claude", "UserPromptSubmit", "ctx") == {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ctx"}
    }
    assert cli._hook_reply("grok", "SessionStart", "ctx") == {"systemMessage": "ctx"}
    assert cli._hook_reply("cursor", "SessionStart", "ctx") == {"additional_context": "ctx"}


def test_grok_payload_is_recognized_under_claude_compat() -> None:
    assert cli._is_grok_payload(
        {"hookEventName": "session_start", "sessionId": "s1", "hook_event_name": "SessionStart"}
    )
    assert not cli._is_grok_payload({"hook_event_name": "SessionStart", "session_id": "s1"})


def test_install_hooks_merges_and_is_idempotent(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": "rtk hook claude"}]}]
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setitem(
        cli.CLIENTS,
        "claude",
        {"label": "Claude Code", "config": lambda: cfg, "events": ("SessionStart", "Stop")},
    )
    cli.cmd_install_hooks(["claude"])
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert len(data["hooks"]["SessionStart"]) == 1
    assert len(data["hooks"]["Stop"]) == 1
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "rtk hook claude"
    # 再跑一次不应叠加
    cli.cmd_install_hooks(["claude"])
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert len(data["hooks"]["SessionStart"]) == 1


def test_install_hooks_drops_events_the_client_does_not_support(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "C:/x/.ai-memory-hook/ai-memory-brief-workbuddy.cmd",
                                }
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setitem(
        cli.CLIENTS,
        "workbuddy",
        {
            "label": "WorkBuddy",
            "config": lambda: cfg,
            "events": ("SessionStart", "SessionEnd"),
        },
    )
    cli.cmd_install_hooks(["workbuddy"])
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert "Stop" not in data["hooks"]
    assert "SessionEnd" in data["hooks"]


# --------------------------------------------------------------------------- hook 收尾断线队列


@pytest.fixture
def hook_dirs(tmp_path, monkeypatch):
    """把 hook 的三个路径指到临时目录，不碰 ~/.ai-memory-hook 里的真实队列。"""
    base = tmp_path / "hookbase"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "HOOK_BASE", base)
    monkeypatch.setattr(cli, "HOOK_LOG", base / "hook.log")
    monkeypatch.setattr(cli, "HOOK_STATE", base / "state")
    monkeypatch.setattr(cli, "HOOK_CACHE", base / "hook-cache.json")
    monkeypatch.setattr(cli, "HOOK_TRACE", base / "hook-trace.log")
    return SimpleNamespace(base=base, log=base / "hook.log", outbox=base / "outbox.jsonl")


class _FakeRPC:
    """只实现 _hook_stop / _outbox_flush 用到的 Client 接口。"""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []
        self.timeout = 8.0
        self._conn = None

    def call(self, name, args):
        self.calls.append((name, dict(args)))
        result = self.outcome
        if callable(result):
            result = result(name, args)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self):
        pass


def _rows(outbox):
    if not outbox.exists():
        return []
    return [
        json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _run_stop(
    monkeypatch,
    hook_dirs,
    outcome,
    *,
    text="x" * 200,
    session="s1",
    project="gitee.com/org/repo",
    config=None,
):
    """跑一次 Stop 收尾：抽取端按 outcome 返回或抛错。"""
    monkeypatch.setattr(cli, "_transcript_tail", lambda path: text)
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: project)
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(cli, "load_config", lambda: dict(config or {}))
    monkeypatch.setattr(cli, "_already_done", lambda key: False)
    fake = _FakeRPC(outcome)
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)
    cli._hook_stop(
        "claude",
        "Stop",
        {"transcript_path": "stub.jsonl", "session_id": session},
        "/cwd",
        session,
        time.perf_counter(),
    )
    return fake


def test_absorb_transport_failure_queues_raw_args_without_inflight(hook_dirs, monkeypatch):
    text = "用户说先导出快照再重启 Redis，这条要记住" * 6
    _run_stop(monkeypatch, hook_dirs, cli.TransportError("连接失败"), text=text)

    rows = _rows(hook_dirs.outbox)
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "memory_absorb"
    assert row["args"] == {
        "transcript": text,
        "source": "host:ws-test;hook:stop;client:claude",
        "project": "gitee.com/org/repo",
    }
    assert "inflight" not in row
    assert stat.S_IMODE(hook_dirs.outbox.stat().st_mode) == 0o600
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "outbox queued" in log
    assert text not in log


def test_absorb_timeout_failure_holds_inflight_for_120s(hook_dirs, monkeypatch):
    _run_stop(monkeypatch, hook_dirs, cli.TransportError("超时（25s）"))

    row = _rows(hook_dirs.outbox)[0]
    assert "inflight" in row
    now = time.time()
    assert cli._outbox_claim(now + 1, skip={"k2"}) is None
    claimed = cli._outbox_claim(now + cli.OUTBOX_INFLIGHT_MS / 1000 + 1, skip={"k2"})
    assert claimed and claimed["key"] == "stop:s1"


@pytest.mark.parametrize(
    "outcome",
    [
        cli.ServerError("boom"),
        ("bad", 1.0),
        ({"ok": False, "error": "bad"}, 1.0),
    ],
)
def test_absorb_other_failures_queue_without_inflight(hook_dirs, monkeypatch, outcome):
    _run_stop(monkeypatch, hook_dirs, outcome)

    row = _rows(hook_dirs.outbox)[0]
    assert row["tool"] == "memory_absorb"
    assert "inflight" not in row


def test_absorb_ok_even_zero_facts_marks_done_and_drops(hook_dirs, monkeypatch):
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append((key, info)))

    _run_stop(monkeypatch, hook_dirs, ({"ok": True, "facts": 0}, 1.0))

    assert not hook_dirs.outbox.exists()
    assert done and done[0][0] == "stop:s1"


def test_absorb_global_mirrors_facts_to_global_scope(hook_dirs, monkeypatch):
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append((key, info)))

    fake = _run_stop(
        monkeypatch,
        hook_dirs,
        ({"ok": True, "facts": 1}, 1.0),
        config={"absorb_global": True},
    )

    scopes = [args.get("project") for _, args in fake.calls]
    assert scopes == ["gitee.com/org/repo", None]
    assert [key for key, _ in done] == ["stop:s1", "stop:s1:global"]
    assert not hook_dirs.outbox.exists()


def test_same_key_failure_keeps_only_latest_args(hook_dirs, monkeypatch):
    first, second = "第一版正文" * 30, "第二版正文" * 30
    _run_stop(monkeypatch, hook_dirs, cli.TransportError("连接失败"), text=first)
    _run_stop(monkeypatch, hook_dirs, cli.TransportError("连接失败"), text=second)

    rows = _rows(hook_dirs.outbox)
    assert len(rows) == 1
    assert rows[0]["args"]["transcript"] == second


def test_outbox_keeps_only_latest_twenty(hook_dirs, monkeypatch):
    for i in range(cli.OUTBOX_MAX + 1):
        cli._outbox_enqueue("claude", f"k{i}", {"transcript": f"t{i}"}, hold=False)

    rows = _rows(hook_dirs.outbox)
    assert len(rows) == cli.OUTBOX_MAX
    assert [r["key"] for r in rows] == [f"k{i}" for i in range(1, cli.OUTBOX_MAX + 1)]


def test_outbox_load_drops_stale_broken_and_wrong_tool_rows(hook_dirs, monkeypatch):
    now = time.time()
    good = {"at": now, "key": "good", "tool": "memory_absorb", "args": {"transcript": "正文"}}
    stale = {**good, "key": "stale", "at": now - cli.OUTBOX_TTL - 10}
    other = {**good, "key": "other", "tool": "memory_add"}
    no_text = {**good, "key": "notext", "args": {"source": "s"}}
    hook_dirs.outbox.write_text(
        "\n".join(
            [
                json.dumps(stale, ensure_ascii=False),
                "{坏 JSON",
                json.dumps(other, ensure_ascii=False),
                json.dumps(no_text, ensure_ascii=False),
                json.dumps(good, ensure_ascii=False),
            ]
        ),
        encoding="utf-8",
    )

    assert [r["key"] for r in cli._outbox_load(now)] == ["good"]
    cli._outbox_enqueue("claude", "new", {"transcript": "新正文"}, hold=False)
    assert [r["key"] for r in _rows(hook_dirs.outbox)] == ["good", "new"]


def test_absorb_ok_drops_pending_row_even_in_cooldown(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "stop:s1", {"transcript": "旧正文"}, hold=True)
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append(key))

    _run_stop(monkeypatch, hook_dirs, ({"ok": True, "facts": 1}, 1.0))

    assert not hook_dirs.outbox.exists()
    assert done == ["stop:s1"]


def _run_stop_digest(monkeypatch, text, *, session="s1", outcome=None):
    """跑一次 Stop，走真实 digest 去重，不短路 `_already_done`。"""
    monkeypatch.setattr(cli, "_transcript_tail", lambda path: text)
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "gitee.com/org/repo")
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC(outcome or ({"ok": True, "facts": 0, "queued": True}, 1.0))
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)
    cli._hook_stop(
        "claude",
        "Stop",
        {"transcript_path": "stub.jsonl", "session_id": session},
        "/cwd",
        session,
        time.perf_counter(),
    )
    return fake


def test_stop_skips_when_transcript_tail_digest_unchanged(hook_dirs, monkeypatch):
    text = "同一段收尾正文，用来确认尾部没变就跳过。" * 6
    first = _run_stop_digest(monkeypatch, text)
    second = _run_stop_digest(monkeypatch, text)

    assert [name for name, _ in first.calls] == ["memory_absorb"]
    assert second.calls == []
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "skip (Stop: already absorbed)" in log


def test_stop_absorbs_again_when_transcript_tail_changes(hook_dirs, monkeypatch):
    first = _run_stop_digest(monkeypatch, "第一轮收尾正文，足够触发抽取。" * 10)
    second = _run_stop_digest(monkeypatch, "第二轮收尾正文已经换成新内容。" * 10)

    assert [name for name, _ in first.calls] == ["memory_absorb"]
    assert [name for name, _ in second.calls] == ["memory_absorb"]
    assert first.calls[0][1]["transcript"] != second.calls[0][1]["transcript"]


def test_stop_absorbs_again_when_truncated_tail_changes_but_length_stays(hook_dirs, monkeypatch):
    first_text = "a" * 12000
    second_text = "a" * 11999 + "b"
    first = _run_stop_digest(monkeypatch, first_text)
    second = _run_stop_digest(monkeypatch, second_text)

    assert len(first.calls[0][1]["transcript"]) == 12000
    assert len(second.calls[0][1]["transcript"]) == 12000
    assert [name for name, _ in second.calls] == ["memory_absorb"]


def test_stop_legacy_state_without_digest_still_skips(hook_dirs, monkeypatch):
    cli._mark_done("stop:s1", {"project": "gitee.com/org/repo", "chars": 200})
    fake = _run_stop_digest(monkeypatch, "旧 state 没有 digest 时仍应跳过。" * 8)

    assert fake.calls == []
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "skip (Stop: already absorbed)" in log


def test_stop_success_log_includes_queued_and_reason(hook_dirs, monkeypatch):
    _run_stop_digest(
        monkeypatch,
        "成功日志要带 queued 和 reason。" * 8,
        outcome=({"ok": True, "facts": 0, "skipped": 0, "queued": True, "reason": "queued"}, 1.0),
    )

    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "queued=true" in log
    assert "reason=queued" in log


def test_outbox_flush_replays_raw_args_and_marks_done(hook_dirs, monkeypatch):
    args = {"transcript": "T" * 50, "source": "S", "project": "P"}
    cli._outbox_enqueue("claude", "k1", args, hold=False)
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append((key, info)))
    fake = _FakeRPC(lambda name, got: ({"ok": True, "facts": 3}, 1.0))

    sent = cli._outbox_flush(fake, time.perf_counter() + 60, "claude")

    assert sent == 1
    assert fake.calls == [("memory_absorb", args)]
    assert not hook_dirs.outbox.exists()
    assert done == [
        (
            "k1",
            {
                "replayed": True,
                "chars": 50,
                "digest": cli._absorb_digest(args["transcript"]),
            },
        )
    ]
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "outbox replayed" in log
    assert args["transcript"] not in log


@pytest.mark.parametrize(
    "message,hold",
    [
        ("连接失败", False),
        ("超时（25s）", True),
    ],
)
def test_outbox_flush_stops_on_transport_error(hook_dirs, monkeypatch, message, hold):
    cli._outbox_enqueue("claude", "k1", {"transcript": "t1"}, hold=False)
    cli._outbox_enqueue("claude", "k2", {"transcript": "t2"}, hold=False)
    seen = []

    def outcome(name, got):
        seen.append(got["transcript"])
        raise cli.TransportError(message)

    fake = _FakeRPC(outcome)

    assert cli._outbox_flush(fake, time.perf_counter() + 60, "claude") == 0
    assert seen == ["t1"]  # 后面那行没有再发
    rows = {r["key"]: r for r in _rows(hook_dirs.outbox)}
    assert set(rows) == {"k1", "k2"}
    now = time.time()
    if hold:
        assert "inflight" in rows["k1"]
        assert cli._outbox_claim(now + 1, skip={"k2"}) is None
    else:
        assert "inflight" not in rows["k1"]
        assert cli._outbox_claim(now, skip={"k2"}) is not None


@pytest.mark.parametrize(
    "outcome",
    [
        cli.ServerError("boom"),
        ({"ok": False}, 1.0),
    ],
)
def test_outbox_flush_retries_row_and_continues(hook_dirs, monkeypatch, outcome):
    cli._outbox_enqueue("claude", "k1", {"transcript": "t1"}, hold=False)
    cli._outbox_enqueue("claude", "k2", {"transcript": "t2"}, hold=False)
    seen = []

    def call(name, got):
        seen.append(got["transcript"])
        return outcome if seen[-1] == "t1" else ({"ok": True}, 1.0)

    fake = _FakeRPC(call)
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append(key))

    assert cli._outbox_flush(fake, time.perf_counter() + 60, "claude") == 1
    assert seen == ["t1", "t2"]
    rows = {r["key"]: r for r in _rows(hook_dirs.outbox)}
    assert list(rows) == ["k1"]
    assert "inflight" not in rows["k1"]
    assert done == ["k2"]


def test_outbox_flush_stops_when_budget_too_short(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "k1", {"transcript": "t1"}, hold=False)
    cli._outbox_enqueue("claude", "k2", {"transcript": "t2"}, hold=False)
    clock = {"t": 1000.0}
    monkeypatch.setattr(cli.time, "perf_counter", lambda: clock["t"])

    def call(name, got):
        clock["t"] += cli.OUTBOX_MIN_BUDGET + 1
        return {"ok": True}, 1.0

    fake = _FakeRPC(call)

    assert cli._outbox_flush(fake, 1006.0, "claude") == 1
    assert [r["key"] for r in _rows(hook_dirs.outbox)] == ["k2"]


def test_outbox_release_keeps_new_args_replaced_during_replay(hook_dirs, monkeypatch):
    key = "k1"
    cli._outbox_enqueue("claude", key, {"transcript": "旧参数"}, hold=False)
    new_args = {"transcript": "新参数"}
    seen = []

    def call(name, got):
        seen.append(got["transcript"])
        if got["transcript"] == "旧参数":
            cli._outbox_enqueue("claude", key, new_args, hold=False)  # 认领后被换掉
            # 旧调用成功只删自己那次认领，新参数这一条还在
            assert [r["args"] for r in _rows(hook_dirs.outbox)] == [new_args]
        return {"ok": True}, 1.0

    fake = _FakeRPC(call)

    assert cli._outbox_flush(fake, time.perf_counter() + 60, "claude") == 2
    assert seen == ["旧参数", "新参数"]
    assert not hook_dirs.outbox.exists()


@pytest.mark.parametrize("empty", [True, False])
def test_outbox_flush_standalone_does_not_build_client_when_empty(hook_dirs, monkeypatch, empty):
    if empty:
        hook_dirs.outbox.write_text("", encoding="utf-8")
    else:
        hook_dirs.outbox.unlink(missing_ok=True)
    monkeypatch.setattr(cli, "load_config", lambda: pytest.fail("空队列不应读配置"))
    monkeypatch.setattr(cli, "Client", lambda cfg: pytest.fail("空队列不应建客户端"))
    fake = _FakeRPC(lambda name, args: pytest.fail("空队列不应发 RPC"))

    assert cli._outbox_flush(fake, time.perf_counter() + 60, "claude") == 0
    cli._flush_outbox_standalone("claude", time.perf_counter() + 60)


def _run_user_prompt(monkeypatch, outcome, prompt, *, session="s1"):
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "prompt": prompt,
        "cwd": "/cwd",
        "session_id": session,
    }
    monkeypatch.setattr(cli, "_read_stdin", lambda timeout=1.5: json.dumps(payload))
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "gitee.com/org/repo")
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC(outcome)
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)
    assert cli.cmd_hook("claude") == 0
    return fake


def test_duplicate_prompt_replays_outbox_and_marks_done(hook_dirs, monkeypatch):
    args = {"transcript": "待重放正文" * 10, "source": "S", "project": "P"}
    cli._outbox_enqueue("claude", "stop:s1", args, hold=False)
    prompt = "重复提问也要补发 outbox"
    cli._cache_write(prompt)
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append((key, info)))

    fake = _run_user_prompt(
        monkeypatch,
        lambda name, got: ({"ok": True, "facts": 0, "queued": True}, 1.0),
        prompt,
    )

    assert fake.calls == [("memory_absorb", args)]
    assert not hook_dirs.outbox.exists()
    assert done and done[0][0] == "stop:s1"
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "skip (duplicate prompt)" in log
    assert "outbox replayed" in log


@pytest.mark.parametrize(
    "outcome,log_key",
    [
        (cli.TransportError("连接失败"), "outbox hold"),
        (({"ok": False, "error": "bad"}, 1.0), "outbox retry"),
    ],
)
def test_search_failed_replays_outbox_and_keeps_row_on_failure(
    hook_dirs, monkeypatch, outcome, log_key
):
    cli._outbox_enqueue("claude", "stop:s1", {"transcript": "失败仍保留"}, hold=False)

    def call(name, got):
        if name == "memory_search":
            return {"ok": False}, 1.0
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    fake = _run_user_prompt(monkeypatch, call, "检索失败后补发")

    assert [name for name, _ in fake.calls] == ["memory_search", "memory_absorb"]
    assert [r["key"] for r in _rows(hook_dirs.outbox)] == ["stop:s1"]
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "skip (search failed)" in log
    assert log_key in log


def test_search_failed_near_hook_budget_still_replays_within_client_timeout(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "stop:s1", {"transcript": "预算末尾仍补发"}, hold=False)
    clock = {"t": 1000.0}
    monkeypatch.setattr(cli.time, "perf_counter", lambda: clock["t"])
    seen = []
    real_flush = cli._flush_outbox_standalone

    def spy(client, deadline):
        seen.append(deadline)
        return real_flush(client, deadline)

    monkeypatch.setattr(cli, "_flush_outbox_standalone", spy)

    def call(name, got):
        if name == "memory_search":
            clock["t"] = 1010.5  # 12s 预算只剩 1.5s，客户端 15s 超时还剩 4.5s
            return {"ok": False}, 1.0
        return {"ok": True, "queued": True}, 1.0

    fake = _run_user_prompt(monkeypatch, call, "检索拖到预算末尾")

    assert [name for name, _ in fake.calls] == ["memory_search", "memory_absorb"]
    assert not hook_dirs.outbox.exists()
    assert seen
    assert seen[0] <= 1000.0 + cli.EVENT_TIMEOUT["UserPromptSubmit"]
    assert seen[0] - 1010.5 >= cli.OUTBOX_MIN_BUDGET


@pytest.mark.parametrize("branch", ["duplicate", "search_failed"])
def test_early_exit_empty_outbox_does_not_replay(hook_dirs, monkeypatch, branch):
    prompt = "空队列早退不补发"
    if branch == "duplicate":
        cli._cache_write(prompt)

        def call(name, got):
            raise AssertionError("空队列早退不应发 RPC")

    else:

        def call(name, got):
            if name == "memory_search":
                return {"ok": False}, 1.0
            raise AssertionError("空队列不应重放 absorb")

    fake = _run_user_prompt(monkeypatch, call, prompt)

    if branch == "duplicate":
        assert fake.calls == []
    else:
        assert [name for name, _ in fake.calls] == ["memory_search"]
    assert not hook_dirs.outbox.exists()
    log = hook_dirs.log.read_text(encoding="utf-8") if hook_dirs.log.exists() else ""
    assert "outbox replayed" not in log
    assert "outbox hold" not in log
    assert "outbox retry" not in log


def test_outbox_flush_cli_empty_returns_quickly_without_touching_queue(hook_dirs, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: pytest.fail("空队列不应读配置"))
    monkeypatch.setattr(cli, "Client", lambda cfg: pytest.fail("空队列不应建客户端"))
    started = time.perf_counter()

    assert cli.main(["outbox-flush"]) == 0

    assert time.perf_counter() - started < 0.5
    assert not hook_dirs.outbox.exists()
    log = hook_dirs.log.read_text(encoding="utf-8") if hook_dirs.log.exists() else ""
    assert "outbox replayed" not in log
    assert "outbox hold" not in log
    assert "outbox retry" not in log


def test_outbox_flush_cli_replays_raw_args_and_marks_done(hook_dirs, monkeypatch):
    args = {"transcript": "CLI 重放正文" * 8, "source": "S", "project": "P"}
    cli._outbox_enqueue("claude", "stop:s9", args, hold=False)
    done = []
    monkeypatch.setattr(cli, "_mark_done", lambda key, info: done.append((key, info)))
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC(lambda name, got: ({"ok": True, "facts": 1, "queued": True}, 1.0))
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)

    assert cli.main(["outbox-flush"]) == 0

    assert fake.calls == [("memory_absorb", args)]
    assert not hook_dirs.outbox.exists()
    assert done == [
        (
            "stop:s9",
            {
                "replayed": True,
                "chars": len(args["transcript"]),
                "digest": cli._absorb_digest(args["transcript"]),
            },
        )
    ]
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "outbox replayed" in log
    assert "pending=0" in log


def test_outbox_flush_cli_keeps_row_when_replay_fails(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "stop:s9", {"transcript": "失败保留"}, hold=False)
    monkeypatch.setattr(cli, "load_config", lambda: {})
    fake = _FakeRPC(cli.TransportError("连接失败"))
    monkeypatch.setattr(cli, "Client", lambda cfg: fake)

    assert cli.main(["outbox-flush"]) == 0

    assert [r["key"] for r in _rows(hook_dirs.outbox)] == ["stop:s9"]
    log = hook_dirs.log.read_text(encoding="utf-8")
    assert "outbox hold" in log


def test_outbox_flush_does_not_reclaim_inflight_row(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "k1", {"transcript": "冷却中"}, hold=True)
    fake = _FakeRPC(lambda name, got: pytest.fail("冷却中的记录不应被再次认领"))

    assert cli._outbox_flush(fake, time.perf_counter() + 60, "cli") == 0
    assert fake.calls == []
    claimed = cli._outbox_claim(time.time())
    assert claimed is None


def test_outbox_flush_inflight_blocks_second_claimer_during_replay(hook_dirs, monkeypatch):
    cli._outbox_enqueue("claude", "k1", {"transcript": "并发认领"}, hold=False)

    def call(name, got):
        assert cli._outbox_claim(time.time()) is None
        return {"ok": True}, 1.0

    fake = _FakeRPC(call)
    assert cli._outbox_flush(fake, time.perf_counter() + 60, "hook") == 1
    assert not hook_dirs.outbox.exists()


def test_outbox_flush_cli_deadline_uses_perf_counter(hook_dirs, monkeypatch):
    seen = []
    monkeypatch.setattr(cli.time, "perf_counter", lambda: 1000.0)
    monkeypatch.setattr(cli.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(
        cli, "_flush_outbox_standalone", lambda client, deadline: seen.append((client, deadline))
    )

    assert cli.main(["outbox-flush"]) == 0
    assert seen == [("cli", 1030.0)]


def test_outbox_replay_writes_digest_then_changed_stop_absorbs_again(hook_dirs, monkeypatch):
    first = "重放成功后写入 digest 的正文。" * 8
    cli._outbox_enqueue("claude", "stop:s1", {"transcript": first}, hold=False)
    fake = _FakeRPC(lambda name, got: ({"ok": True, "queued": True}, 1.0))
    assert cli._outbox_flush(fake, time.perf_counter() + 60, "claude") == 1
    record = cli._state_record("stop:s1")
    assert record and record.get("digest") == cli._absorb_digest(first)

    changed = _run_stop_digest(monkeypatch, "尾部已经换成另一段，应该再抽一次。" * 8)
    assert [name for name, _ in changed.calls] == ["memory_absorb"]


def test_maybe_remember_transport_error_never_touches_outbox(hook_dirs, monkeypatch):
    fake = _FakeRPC(lambda name, args: cli.TransportError("连接失败"))
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(cli, "_log", lambda *a, **k: None)

    with pytest.raises(cli.TransportError):
        cli.maybe_remember(_decision_payload(), {}, client=fake, project="gitee.com/org/repo")

    assert [name for name, _ in fake.calls] == ["memory_add"]
    assert not hook_dirs.outbox.exists()


# --- doctor 自检 ------------------------------------------------------------


def test_doctor_interpreter_fails_below_313(monkeypatch):
    from collections import namedtuple

    version = namedtuple("version_info", "major minor micro")
    monkeypatch.setattr(cli.sys, "version_info", version(3, 12, 1))

    row = cli._doctor_interpreter()

    assert row["status"] == "fail"
    assert "3.12.1" in row["detail"]
    assert "3.13" in row["detail"]


def test_doctor_launcher_resolves_or_fails(tmp_path, monkeypatch):
    launcher = tmp_path / "ai-memory"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_ai_memory_launcher", lambda: str(launcher))

    assert cli._doctor_launcher()["status"] == "ok"
    assert str(launcher) in cli._doctor_launcher()["detail"]

    monkeypatch.setattr(cli, "_ai_memory_launcher", lambda: "ai-memory-missing-binary")
    assert cli._doctor_launcher()["status"] == "fail"


def test_doctor_config_missing_file_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing.json")

    row = cli._doctor_config({})

    assert row["status"] == "fail"
    assert "缺少" in row["detail"]


def test_doctor_config_warns_without_token_or_trust(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    ca = tmp_path / "ca.crt"
    ca.write_text("x", encoding="utf-8")
    monkeypatch.setattr(cli, "CONFIG_PATH", cfg_path)

    weak = cli._doctor_config({"url": "https://x", "token": "", "ca": str(ca)})
    pinned = cli._doctor_config({"url": "https://x", "token": "t", "pin_sha256": "ABC"})
    trusted = cli._doctor_config({"url": "https://x", "token": "t", "ca": str(ca)})
    bare = cli._doctor_config({"url": "https://x", "token": "t", "ca": str(tmp_path / "nope")})

    assert weak["status"] == "warn"
    assert pinned["status"] == "ok"
    assert trusted["status"] == "ok"
    assert bare["status"] == "warn"
    assert "CA/pin" in bare["detail"]


def test_doctor_service_reports_transport_failure(monkeypatch):
    def boom(_cfg, _tool, _args):
        raise cli.TransportError("boom " + "x" * 400)

    monkeypatch.setattr(cli, "_call", boom)

    row = cli._doctor_service({})

    assert row["status"] == "fail"
    assert row["detail"].startswith("不可用：boom")
    assert len(row["detail"]) < 260


def test_doctor_service_reports_healthy_payload(monkeypatch):
    monkeypatch.setattr(
        cli,
        "_call",
        lambda _cfg, _tool, _args: ({"service": "ai-memory", "collection": "c1"}, 0.0),
    )

    row = cli._doctor_service({})

    assert row["status"] == "ok"
    assert "ai-memory" in row["detail"] and "c1" in row["detail"]


def _doctor_hook_client(tmp_path, monkeypatch, events=("SessionStart", "Stop")):
    cfg = tmp_path / "settings.json"
    monkeypatch.setattr(cli, "HOME", tmp_path)
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setattr(cli, "_doctor_probe", lambda *a, **k: None)
    monkeypatch.setattr(
        cli,
        "CLIENTS",
        {"claude": {"label": "Claude Code", "config": lambda: cfg, "events": events}},
    )
    return cfg


def _write_wrapper(name: str = "claude", *, executable: bool = True) -> None:
    wrapper = cli._wrapper_path(name)
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755 if executable else 0o644)


def _write_hooks(cfg, events):
    cfg.write_text(
        json.dumps(
            {
                "hooks": {
                    event: [
                        {
                            "hooks": [
                                {"type": "command", "command": str(cli._wrapper_path("claude"))}
                            ]
                        }
                    ]
                    for event in events
                }
            }
        ),
        encoding="utf-8",
    )


def test_doctor_hooks_skips_clients_that_are_not_installed(tmp_path, monkeypatch):
    cfg = tmp_path / "ghost" / "settings.json"
    monkeypatch.setattr(cli, "HOME", tmp_path)
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setattr(
        cli,
        "CLIENTS",
        {"ghost": {"label": "Ghost", "config": lambda: cfg, "events": ("SessionStart",)}},
    )

    assert cli._doctor_hooks() == []


def test_doctor_hooks_warns_when_not_registered(tmp_path, monkeypatch):
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    cfg.write_text("{}", encoding="utf-8")

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "warn"
    assert "未注册" in rows[0]["detail"]


def test_doctor_hooks_fails_when_wrapper_is_missing(tmp_path, monkeypatch):
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    _write_hooks(cfg, ("SessionStart", "Stop"))

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "fail"
    assert "包装脚本缺失" in rows[0]["detail"]


def test_doctor_hooks_warns_on_missing_events(tmp_path, monkeypatch):
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    _write_hooks(cfg, ("SessionStart",))
    _write_wrapper()

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "warn"
    assert "Stop" in rows[0]["detail"]


def test_doctor_hooks_reports_registered_client_ok(tmp_path, monkeypatch):
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    _write_hooks(cfg, ("SessionStart", "Stop"))
    _write_wrapper()

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "ok"
    assert "2/2" in rows[0]["detail"]


def test_doctor_hooks_reports_installed_but_unregistered_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "HOME", tmp_path)
    monkeypatch.setattr(cli, "CLIENTS", {})
    (tmp_path / ".windsurf").mkdir()

    rows = cli._doctor_hooks()

    assert [row["name"] for row in rows] == ["hooks:windsurf"]
    assert rows[0]["status"] == "warn"


def test_cmd_doctor_json_shape_and_blocking_exit(capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(
        cli, "_doctor_interpreter", lambda: cli._doctor_row("interpreter", "ok", "v")
    )
    monkeypatch.setattr(cli, "_doctor_launcher", lambda: cli._doctor_row("launcher", "ok", "p"))
    monkeypatch.setattr(cli, "_doctor_config", lambda _cfg: cli._doctor_row("config", "ok", "c"))
    monkeypatch.setattr(cli, "_doctor_service", lambda _cfg: cli._doctor_row("service", "ok", "s"))
    monkeypatch.setattr(cli, "_doctor_hooks", lambda: [])

    assert cli.cmd_doctor(as_json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert {"ok", "checks", "elapsed_ms"} <= set(payload)
    assert all({"name", "status", "detail"} <= set(row) for row in payload["checks"])

    monkeypatch.setattr(
        cli, "_doctor_service", lambda _cfg: cli._doctor_row("service", "fail", "x")
    )
    assert cli.cmd_doctor(as_json=True) == 1


def test_cmd_doctor_skips_service_when_config_fails(capsys, monkeypatch):
    service_called: list[bool] = []
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(
        cli, "_doctor_interpreter", lambda: cli._doctor_row("interpreter", "ok", "v")
    )
    monkeypatch.setattr(cli, "_doctor_launcher", lambda: cli._doctor_row("launcher", "ok", "p"))
    monkeypatch.setattr(cli, "_doctor_config", lambda _cfg: cli._doctor_row("config", "fail", "缺"))
    monkeypatch.setattr(
        cli,
        "_doctor_service",
        lambda _cfg: service_called.append(True) or cli._doctor_row("service", "ok", "s"),
    )
    monkeypatch.setattr(cli, "_doctor_hooks", lambda: [])

    assert cli.cmd_doctor(as_json=True) == 1
    payload = json.loads(capsys.readouterr().out)
    assert service_called == []
    assert [row["name"] for row in payload["checks"]] == [
        "interpreter",
        "cli",
        "launcher",
        "host",
        "config",
    ]


def test_doctor_render_counts_warnings_without_blocking():
    text = cli.render_doctor(
        {
            "ok": True,
            "checks": [
                cli._doctor_row("interpreter", "ok", "v"),
                cli._doctor_row("hooks:qoder", "warn", "未接入"),
                cli._doctor_row("hooks:cursor", "warn", "未接入"),
            ],
        }
    )

    assert "无阻塞问题（2 条警告）" in text
    assert "[ok  ]" in text and "[warn]" in text


def test_doctor_render_points_at_blocking_failures():
    text = cli.render_doctor(
        {"ok": False, "checks": [cli._doctor_row("config", "fail", "缺少配置")]}
    )

    assert "[FAIL]" in text
    assert "存在需要处理的问题" in text


# ------------------------------------------------- 健壮性：降级、总时限、错误路径、原子写


def test_collect_core_keeps_global_when_project_layer_fails(hook_dirs, monkeypatch):
    class _CoreClient:
        def __init__(self, cfg=None):
            self.cfg = cfg or {"timeout": 8}
            self.timeout = 0
            self.deadline = None

        def call(self, name, args):
            if args.get("project"):
                raise cli.TransportError("project timeout")
            return {"ok": True, "slots": {"who": {"memory": "global-who"}}}, 1.0

        def close(self):
            pass

    monkeypatch.setattr(cli, "Client", _CoreClient)
    slots = cli._collect_core(_CoreClient({"timeout": 8}), "proj")
    assert slots["who"]["memory"] == "global-who"
    trace = (hook_dirs.base / "hook-trace.log").read_text(encoding="utf-8")
    assert "core_project_error project=proj" in trace


def test_client_rpc_enforces_overall_deadline(monkeypatch):
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})
    client.deadline = time.perf_counter() + 0.05
    timeouts = []

    class _Sock:
        def settimeout(self, value):
            timeouts.append(value)

    class _Conn:
        sock = _Sock()

        def request(self, *args, **kwargs):
            time.sleep(0.1)

        def getresponse(self):
            raise AssertionError("总时限应在读取响应前就到期")

    monkeypatch.setattr(client, "_connect", lambda budget=None: _Conn())
    with pytest.raises(cli.TransportError) as excinfo:
        client.rpc("tools/call", {})
    assert "时限" in str(excinfo.value)
    assert timeouts and max(timeouts) <= 0.05


def test_client_rpc_skips_connect_when_deadline_passed(monkeypatch):
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})
    client.deadline = time.perf_counter() - 1
    called = []
    monkeypatch.setattr(client, "_connect", lambda *a, **k: called.append(1) or None)
    with pytest.raises(cli.TransportError):
        client.rpc("tools/call", {})
    assert called == []


def test_connect_timeout_reports_timeout_and_closes(monkeypatch):
    created = []

    class _Conn:
        def __init__(self, *args, **kwargs):
            self.closed = False
            created.append(self)

        def connect(self):
            raise TimeoutError("timed out")

        def close(self):
            self.closed = True

    monkeypatch.setattr(cli.http.client, "HTTPConnection", _Conn)
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})
    with pytest.raises(cli.TransportError) as excinfo:
        client._connect()
    assert "超时" in str(excinfo.value) and "连不上" not in str(excinfo.value)
    assert created and created[0].closed


def test_rpc_reports_non_auth_4xx_with_status(monkeypatch):
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})

    class _Sock:
        def settimeout(self, value):
            pass

    class _Conn:
        sock = _Sock()

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return SimpleNamespace(status=429, read=lambda: b"rate limited")

        def close(self):
            pass

    monkeypatch.setattr(client, "_connect", lambda budget=None: _Conn())
    with pytest.raises(cli.TransportError) as excinfo:
        client.rpc("tools/call", {})
    assert "HTTP 429" in str(excinfo.value)
    assert "rate limited" in str(excinfo.value)


@pytest.mark.parametrize(
    ("extra_args", "needle"),
    [
        ("{bad", "不是合法 JSON"),
        ("[1]", "必须是 JSON 对象"),
    ],
)
def test_main_call_reports_bad_args_as_usage_error(extra_args, needle, capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: {"timeout": 1})
    assert cli.main(["call", "memory_get", "--args", extra_args]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert needle in err
    assert "Traceback" not in err


def test_main_call_reports_missing_args_file(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda: {"timeout": 1})
    missing = tmp_path / "missing.json"
    assert cli.main(["call", "memory_get", "--args", f"@{missing}"]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "--args 文件读取失败" in err
    assert "Traceback" not in err


def test_write_private_replaces_atomically_and_keeps_private_mode(tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    cli._write_private(path, '{"a": 1}', append=False)
    assert path.read_text(encoding="utf-8") == '{"a": 1}'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(cli.os, "replace", fail_replace)
    with pytest.raises(OSError):
        cli._write_private(path, '{"a": 2}', append=False)
    assert path.read_text(encoding="utf-8") == '{"a": 1}'
    assert not list(tmp_path.glob("*.tmp"))


def test_mark_done_writes_private_state_file(hook_dirs):
    cli._mark_done("s:1", {"project": "p"})
    file = cli._state_file("s:1")
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert json.loads(file.read_text(encoding="utf-8"))["project"] == "p"


# ------------------------------------------------------- Cursor / Qoder 接入与自检探针


def test_hook_cwd_accepts_cursor_workspace_roots():
    assert cli._hook_cwd({"workspace_roots": ["/tmp/proj"]}) == "/tmp/proj"


def test_ai_memory_hooks_recognises_flat_cursor_entries():
    entries = [
        {"command": "rtk hook cursor", "matcher": "Shell"},
        {"command": "/home/u/.ai-memory-hook/ai-memory-brief-cursor.sh", "timeout": 20},
    ]
    found = cli._ai_memory_hooks(entries)
    assert len(found) == 1
    assert "cursor" in found[0]["command"]


def test_install_hooks_writes_cursor_flat_entries_and_preserves_others(tmp_path, monkeypatch):
    cfg = tmp_path / "hooks.json"
    cfg.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "preToolUse": [{"command": "rtk hook cursor", "matcher": "Shell"}],
                    "sessionEnd": [
                        {"command": str(tmp_path / "hookbase" / "ai-memory-brief-cursor.sh")},
                        {"command": "rtk hook cursor"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setitem(cli.CLIENTS, "cursor", {**cli.CLIENTS["cursor"], "config": lambda: cfg})

    cli.cmd_install_hooks(["cursor"])
    data = json.loads(cfg.read_text(encoding="utf-8"))

    assert data["version"] == 1
    assert data["hooks"]["preToolUse"] == [{"command": "rtk hook cursor", "matcher": "Shell"}]
    assert data["hooks"]["sessionEnd"] == [{"command": "rtk hook cursor"}]
    assert "SessionStart" not in data["hooks"]
    entry = data["hooks"]["sessionStart"][0]
    assert "hooks" not in entry
    assert "ai-memory-brief-cursor" in entry["command"]
    assert entry["timeout"] == cli.EVENT_TIMEOUT["SessionStart"]
    assert {"preToolUse", "sessionStart", "stop", "preCompact", "sessionEnd"} == set(data["hooks"])

    cli.cmd_install_hooks(["cursor"])
    again = json.loads(cfg.read_text(encoding="utf-8"))
    assert len(again["hooks"]["sessionStart"]) == 1


def test_install_hooks_writes_qoder_grouped_entries_preserving_settings(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    cfg.write_text(
        json.dumps(
            {
                "enabledPlugins": {"better-harness@qoder-bundler": True},
                "mcpServers": {"x": {"url": "http://x"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setitem(cli.CLIENTS, "qoder", {**cli.CLIENTS["qoder"], "config": lambda: cfg})

    cli.cmd_install_hooks(["qoder"])
    data = json.loads(cfg.read_text(encoding="utf-8"))

    assert data["enabledPlugins"]["better-harness@qoder-bundler"] is True
    assert data["mcpServers"]["x"]["url"] == "http://x"
    for event in ("SessionStart", "UserPromptSubmit", "Stop", "PreCompact"):
        hooks = data["hooks"][event]
        assert len(hooks) == 1
        assert "ai-memory-brief-qoder" in hooks[0]["hooks"][0]["command"]


def test_doctor_hooks_checks_cursor_camelcase_events(tmp_path, monkeypatch):
    cfg = tmp_path / "hooks.json"
    monkeypatch.setattr(cli, "HOME", tmp_path)
    monkeypatch.setattr(cli, "HOOK_BASE", tmp_path / "hookbase")
    monkeypatch.setattr(cli, "_doctor_probe", lambda *a, **k: None)
    monkeypatch.setattr(
        cli, "CLIENTS", {"cursor": {**cli.CLIENTS["cursor"], "config": lambda: cfg}}
    )
    wrapper = cli._wrapper_path("cursor")
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    cfg.write_text(
        json.dumps(
            {
                "version": 1,
                "hooks": {
                    "sessionStart": [{"command": str(wrapper)}],
                    "stop": [{"command": str(wrapper)}],
                    "preCompact": [{"command": str(wrapper)}],
                },
            }
        ),
        encoding="utf-8",
    )

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "ok"
    assert "3/3" in rows[0]["detail"]


def test_doctor_hooks_fails_when_wrapper_not_executable(tmp_path, monkeypatch):
    if cli.os.name == "nt":
        pytest.skip("POSIX 可执行位")
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    _write_hooks(cfg, ("SessionStart", "Stop"))
    _write_wrapper(executable=False)
    monkeypatch.setattr(cli, "_doctor_probe", lambda *a: pytest.fail("不可执行不应再跑探针"))

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "fail"
    assert "不可执行" in rows[0]["detail"]


def test_doctor_hooks_fails_when_probe_fails(tmp_path, monkeypatch):
    cfg = _doctor_hook_client(tmp_path, monkeypatch)
    _write_hooks(cfg, ("SessionStart", "Stop"))
    _write_wrapper()
    monkeypatch.setattr(cli, "_doctor_probe", lambda *a, **k: "wrapper 退出码 127")

    rows = cli._doctor_hooks()

    assert rows[0]["status"] == "fail"
    assert "跑不通" in rows[0]["detail"]


def test_doctor_probe_runs_wrapper_and_cleans_state(tmp_path, monkeypatch, hook_dirs):
    if cli.os.name == "nt":
        pytest.skip("POSIX sh 脚本探针")
    wrapper = tmp_path / "wrapper.sh"
    wrapper.write_text(
        "#!/bin/sh\ncat >/dev/null\nprintf '%s' '{\"hookSpecificOutput\":{}}'\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    assert cli._doctor_probe("claude", wrapper) is None
    if cli.HOOK_STATE.exists():
        assert list(cli.HOOK_STATE.glob("*.json")) == []


def test_doctor_probe_reports_nonzero_and_bad_json(tmp_path):
    if cli.os.name == "nt":
        pytest.skip("POSIX sh 脚本探针")
    failing = tmp_path / "fail.sh"
    failing.write_text("#!/bin/sh\necho boom >&2\nexit 3\n", encoding="utf-8")
    failing.chmod(0o755)
    err = cli._doctor_probe("claude", failing)
    assert err is not None and "退出码 3" in err

    garbage = tmp_path / "garbage.sh"
    garbage.write_text("#!/bin/sh\necho not-json\n", encoding="utf-8")
    garbage.chmod(0o755)
    err = cli._doctor_probe("claude", garbage)
    assert err is not None and "不是 JSON" in err


def test_hook_wrapper_templates_cover_registry():
    for name in cli.CLIENTS:
        for rel in (
            f"cli/linux/hooks/ai-memory-brief-{name}.sh",
            f"cli/linux/hooks/installed/ai-memory-brief-{name}.sh",
            f"cli/windows/hooks/ai-memory-brief-{name}.cmd",
            f"cli/windows/hooks/installed/ai-memory-brief-{name}.cmd",
        ):
            path = ROOT / rel
            assert path.is_file(), rel
            assert f"hook {name}" in path.read_text(encoding="utf-8"), rel


_HOST_UUID = "f1c8217e-22db-43f1-ac36-1b6e80ceed73"
_MAPPED_HOST_IDS = {
    "ws-debian13-sochina": "linux-f1c8217e-22db-43f1-ac36-1b6e80ceed73",
    "ws-sochina": "linux-f1c8217e-22db-43f1-ac36-1b6e80ceed73",
    "ws-debian13": "linux-f1c8217e-22db-43f1-ac36-1b6e80ceed73",
    "ws-ubuntu24-wrathfist": "wsl-09fb6ea9-b9d7-4e28-ac32-4d27e87ad36a",
}


def _reset_host(monkeypatch, tmp_path):
    hook = tmp_path / "hookbase"
    hook.mkdir()
    monkeypatch.setattr(cli, "HOOK_BASE", hook)
    monkeypatch.setattr(cli, "HOOK_LOG", hook / "hook.log")
    monkeypatch.delenv("AI_MEMORY_HOST_TAG", raising=False)
    cli._HOST_CACHE = None
    cli._HOST_SOURCE = "auto"
    cli._HOST_WARN = None
    return hook


def _legacy_host_tag() -> str:
    dist, ver = "", ""
    try:
        with open("/etc/os-release") as handle:
            for line in handle:
                key, _, val = line.strip().partition("=")
                if key == "ID":
                    dist = val.strip('"').lower()
                elif key == "VERSION_ID":
                    ver = val.strip('"').split(".")[0]
    except OSError:
        dist = ""
    host = (socket.gethostname() or "host").split(".")[0][:12]
    if dist:
        return f"ws-{dist}{ver}-{host}".lower()
    return f"ws-{host}".lower()


def _run_ensure_host_tag(tmp_path: Path, extra_env: dict[str, str] | None = None) -> str:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "systemctl"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env.pop("AI_MEMORY_HOST_TAG", None)
    if extra_env:
        env.update(extra_env)
    completed = subprocess.run(
        ["bash", str(ROOT / "scripts" / "ensure-host-tag.sh")],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return completed.stdout


def test_local_host_still_infers_ws_tag_without_env(monkeypatch, tmp_path):
    _reset_host(monkeypatch, tmp_path)

    tag = cli.local_host()

    assert tag == cli._infer_host()
    assert tag.startswith("ws-")
    assert cli._HOST_SOURCE == "auto"


def test_local_host_accepts_five_prefixes_and_lowercases_uuid(monkeypatch, tmp_path):
    _reset_host(monkeypatch, tmp_path)
    for prefix in ("win", "linux", "wsl", "vm-win", "vm-linux"):
        cli._HOST_CACHE = None
        monkeypatch.setenv("AI_MEMORY_HOST_TAG", f"{prefix}-{_HOST_UUID}")
        assert cli.local_host() == f"{prefix}-{_HOST_UUID}"
        assert cli._HOST_SOURCE == "env"

    cli._HOST_CACHE = None
    monkeypatch.setenv("AI_MEMORY_HOST_TAG", f"LINUX-{_HOST_UUID.upper()}")
    assert cli.local_host() == f"linux-{_HOST_UUID}"


def test_local_host_falls_back_when_the_env_tag_is_illegal(monkeypatch, tmp_path, capsys):
    hook = _reset_host(monkeypatch, tmp_path)
    inferred = cli._infer_host()
    for raw in (
        "linux-not-a-uuid",
        "srv-" + _HOST_UUID,
        "linux-" + _HOST_UUID + " extra",
        "linux@id",
    ):
        cli._HOST_CACHE = None
        cli._HOST_WARN = None
        monkeypatch.setenv("AI_MEMORY_HOST_TAG", raw)
        assert cli.local_host() == inferred
        assert cli._HOST_SOURCE == "auto"
        err = capsys.readouterr().err
        assert "AI_MEMORY_HOST_TAG 非法" in err
        row = cli._doctor_host()
        assert row["status"] == "warn"
        assert inferred in row["detail"]
        assert "非法" in row["detail"]
    assert "AI_MEMORY_HOST_TAG 非法" in hook.joinpath("hook.log").read_text(encoding="utf-8")


def test_doctor_host_reports_env_file_and_inferred_sources(monkeypatch, tmp_path):
    hook = _reset_host(monkeypatch, tmp_path)
    inferred = cli.local_host()
    auto = cli._doctor_host()
    assert auto["status"] == "ok"
    assert inferred in auto["detail"]
    assert "自动推断" in auto["detail"]

    cli._HOST_CACHE = None
    monkeypatch.setenv("AI_MEMORY_HOST_TAG", f"linux-{_HOST_UUID}")
    env_row = cli._doctor_host()
    assert env_row["status"] == "ok"
    assert f"linux-{_HOST_UUID}" in env_row["detail"]
    assert "环境变量" in env_row["detail"]

    cli._HOST_CACHE = None
    monkeypatch.delenv("AI_MEMORY_HOST_TAG", raising=False)
    (hook / "host-id").write_text(f"wsl-{_HOST_UUID}\n", encoding="utf-8")
    assert cli.local_host() == f"wsl-{_HOST_UUID}"
    file_row = cli._doctor_host()
    assert file_row["status"] == "ok"
    assert "本机文件" in file_row["detail"]


def test_ensure_host_tag_reuses_a_valid_id_and_maps_confirmed_machines(tmp_path):
    first = tmp_path / "reuse"
    first.mkdir()
    hook = first / ".ai-memory-hook"
    hook.mkdir()
    kept = f"linux-{_HOST_UUID}"
    (hook / "host-id").write_text(kept + "\n", encoding="utf-8")
    reused = _run_ensure_host_tag(first)
    assert f"AI_MEMORY_HOST_TAG={kept}" in reused
    assert "action=reuse" in reused
    assert (hook / "host-id").read_text(encoding="utf-8").strip() == kept

    mapped_home = tmp_path / "mapped"
    mapped_home.mkdir()
    output = _run_ensure_host_tag(mapped_home)
    written = (mapped_home / ".ai-memory-hook" / "host-id").read_text(encoding="utf-8").strip()
    expected = _MAPPED_HOST_IDS.get(_legacy_host_tag())
    if expected:
        assert written == expected
        assert "action=mapped" in output
    else:
        assert cli.HOST_ID_RE.fullmatch(written)
        assert "action=generated" in output


def test_hook_and_add_write_the_current_host_id(monkeypatch, tmp_path):
    _reset_host(monkeypatch, tmp_path)
    host_id = f"linux-{_HOST_UUID}"
    monkeypatch.setenv("AI_MEMORY_HOST_TAG", host_id)
    client = _FakeClient()
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "gitee.com/sochina/ai-memory")
    monkeypatch.setattr(cli, "_log", lambda *a, **k: None)

    cli.maybe_remember(
        _decision_payload(), {}, client=client, project="gitee.com/sochina/ai-memory"
    )

    assert client.calls[0][1]["source"] == f"host:{host_id};hook:auto"

    calls = []

    def fake_call(cfg, tool, args):
        calls.append((tool, args))
        return {"ok": True, "ids": ["id-1"]}, 1.0

    monkeypatch.setattr(cli, "load_config", lambda: {"timeout": 8})
    monkeypatch.setattr(cli, "_call", fake_call)
    assert cli.main(["add", "一条记忆", "--json"]) == 0
    assert calls[0][0] == "memory_add"
    assert calls[0][1]["source"] == f"host:{host_id};cli"


def test_annotate_keeps_legacy_remote_server_rows(monkeypatch, tmp_path):
    _reset_host(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "local_host", lambda: "linux-local")
    items = [
        {"source": "host:linux-local", "memory": "本机"},
        {"source": "host:srv-nas-zos", "memory": "NAS 路径 /opt/ai-memory"},
        {"source": "host:srv-other", "memory": "另一台远程"},
        {"source": "host:linux-peer", "memory": "对等机"},
    ]

    annotated = cli._annotate(items, 1)
    marks = [item.get("_mark") for item in annotated]

    assert "[远程主机:nas-zos]" in marks
    assert "[远程主机:other]" in marks
    assert sum(1 for item in annotated if (item.get("source") or "").startswith("host:srv-")) == 2
    assert any(item.get("memory") == "本机" for item in annotated)


# --------------------------------------------------------------------------- CLI 自更新


def _cli_text(version: str, marker: str = "ok") -> str:
    return f'CLI_VERSION = "{version}"\nMARKER = "{marker}"\n'


def _cli_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _isolate_cli_home(monkeypatch, tmp_path: Path) -> Path:
    hook = tmp_path / ".ai-memory-hook"
    hook.mkdir()
    monkeypatch.setattr(cli, "HOME", tmp_path)
    monkeypatch.setattr(cli, "HOOK_BASE", hook)
    monkeypatch.setattr(cli, "CONFIG_PATH", hook / "config.json")
    monkeypatch.setattr(cli, "CLI_INSTALL_PATH", hook / "ai-memory.py")
    monkeypatch.setattr(cli, "CLI_PENDING_PATH", hook / "ai-memory.py.next")
    monkeypatch.setattr(cli, "CLI_BACKUP_PATH", hook / "ai-memory.py.bak")
    monkeypatch.setattr(cli, "CLI_STATE_PATH", hook / "cli-update.json")
    return hook


def _install_cli_copy(hook: Path, text: str) -> Path:
    path = hook / "ai-memory.py"
    path.write_text(text, encoding="utf-8")
    (hook / "cli-update.json").write_text(
        json.dumps({"sha256": _cli_digest(text), "version": cli._cli_version_of(text)}) + "\n",
        encoding="utf-8",
    )
    return path


def _fake_bootstrap(remote: str, *, body: str | None = None, digest: str | None = None):
    payload_body = remote if body is None else body
    payload_digest = _cli_digest(payload_body) if digest is None else digest
    version = cli._cli_version_of(remote) if "CLI_VERSION" in remote else remote

    def fake_call(cfg, tool, args):
        assert tool == "memory_cli_bootstrap"
        data = {"ok": True, "version": version, "sha256": payload_digest}
        if args.get("include_body"):
            data["body"] = payload_body
        return data, 1.0

    return fake_call


def _ready_self_update(monkeypatch, tmp_path: Path, local: str, remote: str, **kwargs):
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    installed = _install_cli_copy(hook, local)
    monkeypatch.setattr(cli, "load_config", lambda: {"timeout": 8, "auto_update": True})
    monkeypatch.setattr(cli, "_call", _fake_bootstrap(remote, **kwargs))
    return hook, installed


def test_self_update_dry_run_prints_versions_and_keeps_file(monkeypatch, tmp_path, capsys):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    _hook, installed = _ready_self_update(monkeypatch, tmp_path, local, remote)

    assert cli.cmd_self_update(dry_run=True) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "当前版本 2027.01.01.1" in out
    assert "远端版本 2027.01.02.1" in out
    assert "dry-run" in out
    assert installed.read_text(encoding="utf-8") == local
    assert not (tmp_path / ".ai-memory-hook" / "ai-memory.py.bak").exists()


def test_self_update_replaces_install_path_and_keeps_one_backup(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook, installed = _ready_self_update(monkeypatch, tmp_path, local, remote)
    repo = ROOT / "cli" / "ai-memory.py"
    repo_before = repo.read_bytes()

    assert cli.cmd_self_update() == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == remote
    assert (hook / "ai-memory.py.bak").read_text(encoding="utf-8") == local
    assert repo.read_bytes() == repo_before


def test_self_update_same_version_does_not_rewrite_backup(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "same")
    hook, installed = _ready_self_update(monkeypatch, tmp_path, local, local)
    backup = hook / "ai-memory.py.bak"
    backup.write_text("old-backup\n", encoding="utf-8")

    assert cli.cmd_self_update() == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == local
    assert backup.read_text(encoding="utf-8") == "old-backup\n"


@pytest.mark.parametrize(
    ("kwargs", "remote"),
    [
        ({"digest": "0" * 64}, _cli_text("2027.01.02.1", "remote")),
        ({"body": "   "}, _cli_text("2027.01.02.1", "remote")),
        ({}, "not-a-version"),
    ],
)
def test_self_update_rejects_bad_payload(monkeypatch, tmp_path, kwargs, remote):
    local = _cli_text("2027.01.01.1", "local")
    _hook, installed = _ready_self_update(monkeypatch, tmp_path, local, remote, **kwargs)
    monkeypatch.setattr(cli, "_apply_pending_cli_update", lambda: None)
    monkeypatch.setattr(cli, "_maybe_auto_update", lambda cmd: None)

    assert cli.main(["self-update"]) != 0
    assert installed.read_text(encoding="utf-8") == local


def test_self_update_refuses_dirty_local_unless_forced(monkeypatch, tmp_path, capsys):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook, installed = _ready_self_update(monkeypatch, tmp_path, local, remote)
    dirty = _cli_text("2027.01.01.1", "edited")
    installed.write_text(dirty, encoding="utf-8")

    assert cli.cmd_self_update() == cli.EXIT_USAGE
    assert "需要 --force" in capsys.readouterr().out
    assert installed.read_text(encoding="utf-8") == dirty

    assert cli.cmd_self_update(force=True) == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == remote
    assert (hook / "ai-memory.py.bak").read_text(encoding="utf-8") == dirty


def test_self_update_refuses_downgrade_unless_forced(monkeypatch, tmp_path, capsys):
    local = _cli_text("2027.01.02.1", "local")
    remote = _cli_text("2027.01.01.1", "remote")
    hook, installed = _ready_self_update(monkeypatch, tmp_path, local, remote)

    assert cli.cmd_self_update() == cli.EXIT_OK
    assert "需要 --force 才降级" in capsys.readouterr().out
    assert installed.read_text(encoding="utf-8") == local
    assert not (hook / "ai-memory.py.bak").exists()

    assert cli.cmd_self_update(force=True) == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == remote
    assert (hook / "ai-memory.py.bak").read_text(encoding="utf-8") == local


def test_self_update_runs_when_auto_update_is_off(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    installed = _install_cli_copy(hook, local)
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": False, "url": "x", "token": "t"}
    )
    monkeypatch.setattr(cli, "_call", _fake_bootstrap(remote))

    assert cli.cmd_self_update() == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == remote


def test_auto_update_waits_for_24h_window(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    _install_cli_copy(hook, local)
    monkeypatch.setattr(cli, "_cli_in_git_worktree", lambda path=None: False)
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": True, "url": "x", "token": "t"}
    )
    calls: list[str] = []

    def fake_call(cfg, tool, args):
        calls.append(tool)
        return _fake_bootstrap(remote)(cfg, tool, args)

    monkeypatch.setattr(cli, "_call", fake_call)
    (hook / "cli-update.json").write_text(
        json.dumps(
            {
                "sha256": _cli_digest(local),
                "version": "2027.01.01.1",
                "checked_at": time.time(),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cli._maybe_auto_update("brief")
    assert calls == []

    state = json.loads((hook / "cli-update.json").read_text(encoding="utf-8"))
    state["checked_at"] = time.time() - cli.CLI_UPDATE_INTERVAL - 1
    (hook / "cli-update.json").write_text(json.dumps(state) + "\n", encoding="utf-8")
    cli._maybe_auto_update("brief")
    assert calls == ["memory_cli_bootstrap", "memory_cli_bootstrap"]
    assert (hook / "ai-memory.py").read_text(encoding="utf-8") == remote


def test_hook_does_not_auto_update(monkeypatch, tmp_path):
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    _install_cli_copy(hook, _cli_text("2027.01.01.1"))
    monkeypatch.setattr(cli, "_cli_in_git_worktree", lambda path=None: False)
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": True, "url": "x", "token": "t"}
    )
    monkeypatch.setattr(cli, "_call", lambda *a, **k: pytest.fail("hook 不应检查更新"))
    monkeypatch.setattr(cli, "cmd_hook", lambda *a, **k: cli.EXIT_OK)

    cli._maybe_auto_update("hook")
    assert cli.main(["hook", "claude"]) == cli.EXIT_OK


def test_auto_update_failure_keeps_command_exit(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    installed = _install_cli_copy(hook, local)
    monkeypatch.setattr(cli, "_cli_in_git_worktree", lambda path=None: False)
    monkeypatch.setattr(cli, "_apply_pending_cli_update", lambda: None)
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": True, "url": "x", "token": "t"}
    )

    def fake_call(cfg, tool, args):
        if tool == "memory_cli_bootstrap":
            raise cli.TransportError("更新检查失败")
        assert tool == "memory_health"
        return {"ok": True, "status": "ok"}, 1.0

    monkeypatch.setattr(cli, "_call", fake_call)

    assert cli.main(["health", "--json"]) == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == local


def test_git_worktree_skips_auto_update_and_manual_keeps_repo_cli(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    installed = _install_cli_copy(hook, local)
    repo = ROOT / "cli" / "ai-memory.py"
    repo_before = repo.read_bytes()
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": True, "url": "x", "token": "t"}
    )
    monkeypatch.setattr(cli, "_call", lambda *a, **k: pytest.fail("git 工作区不应自动检查"))

    assert cli._cli_in_git_worktree() is True
    cli._maybe_auto_update("brief")
    assert installed.read_text(encoding="utf-8") == local

    monkeypatch.setattr(cli, "_call", _fake_bootstrap(remote))
    assert cli.cmd_self_update() == cli.EXIT_OK
    assert installed.read_text(encoding="utf-8") == remote
    assert repo.read_bytes() == repo_before


def test_windows_auto_update_writes_sidecar_then_applies_on_next_start(monkeypatch, tmp_path):
    local = _cli_text("2027.01.01.1", "local")
    remote = _cli_text("2027.01.02.1", "remote")
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    installed = _install_cli_copy(hook, local)
    monkeypatch.setattr(cli.os, "name", "nt")
    monkeypatch.setattr(cli, "_cli_in_git_worktree", lambda path=None: False)
    monkeypatch.setattr(
        cli, "load_config", lambda: {"timeout": 8, "auto_update": True, "url": "x", "token": "t"}
    )
    monkeypatch.setattr(cli, "_call", _fake_bootstrap(remote))

    cli._maybe_auto_update("brief")
    assert installed.read_text(encoding="utf-8") == local
    assert (hook / "ai-memory.py.next").read_text(encoding="utf-8") == remote

    cli._apply_pending_cli_update()
    assert installed.read_text(encoding="utf-8") == remote
    assert not (hook / "ai-memory.py.next").exists()
    assert (hook / "ai-memory.py.bak").read_text(encoding="utf-8") == local


def test_install_cli_keeps_existing_shim_config_and_ca(monkeypatch, tmp_path, capsys):
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    shim = tmp_path / "bin" / "ai-memory"
    shim.parent.mkdir()
    shim.write_text("existing-shim\n", encoding="utf-8")
    config = hook / "config.json"
    config.write_text('{"url":"https://keep.example/mcp"}\n', encoding="utf-8")
    ca = hook / "ai-memory-ca.crt"
    ca.write_text("keep-ca\n", encoding="utf-8")

    assert cli.cmd_install_cli() == cli.EXIT_OK
    assert (hook / "ai-memory.py").is_file()
    assert shim.read_text(encoding="utf-8") == "existing-shim\n"
    assert config.read_text(encoding="utf-8") == '{"url":"https://keep.example/mcp"}\n'
    assert ca.read_text(encoding="utf-8") == "keep-ca\n"
    assert "未改 config.json 与 CA 证书" in capsys.readouterr().out


def test_self_update_missing_config_keeps_existing_error(monkeypatch, tmp_path, capsys):
    hook = _isolate_cli_home(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "DEFAULTS", {**cli.DEFAULTS, "ca": str(hook / "missing-ca.crt")})
    for key in (
        "AI_MEMORY_TOKEN",
        "AI_MEMORY_MCP_URL",
        "AI_MEMORY_CA",
        "AI_MEMORY_PIN",
        "AI_MEMORY_CLI_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli, "_apply_pending_cli_update", lambda: None)
    monkeypatch.setattr(cli, "_maybe_auto_update", lambda cmd: None)

    def _no_connect(*_a, **_k):
        pytest.fail("配置缺失时不应连接默认地址")

    monkeypatch.setattr(cli.http.client.HTTPSConnection, "connect", _no_connect)
    monkeypatch.setattr(cli.http.client.HTTPConnection, "connect", _no_connect)

    assert cli.main(["self-update"]) == cli.EXIT_TRANSPORT
    err = capsys.readouterr().err
    assert "CA" in err or "pin_sha256" in err
    assert "memory.example.com" not in err


# --------------------------------------------------------------------------- 节点上报


class _CaptureRPCConnection:
    def __init__(self, payload: dict, captured: dict):
        self._payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._captured = captured
        self.sock = SimpleNamespace(settimeout=lambda value: None)

    def request(self, method, path, body=None, headers=None):
        self._captured.update(method=method, path=path, body=body, headers=dict(headers or {}))

    def getresponse(self):
        return SimpleNamespace(status=200, read=lambda: self._payload)

    def close(self):
        pass


def _payload_result(data: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]},
    }


def test_client_rpc_attaches_node_and_version_headers(monkeypatch):
    node = f"linux-{_HOST_UUID}"
    monkeypatch.setattr(cli, "local_host", lambda: node)
    captured = {}
    payload = _payload_result({"ok": True})
    conn = _CaptureRPCConnection(payload, captured)
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})
    monkeypatch.setattr(client, "_connect", lambda budget=None: conn)

    result = client.rpc("tools/call", {"name": "memory_health", "arguments": {}})

    assert result == payload
    assert captured["headers"][cli.CLI_NODE_HEADER] == node
    assert captured["headers"][cli.CLI_VERSION_HEADER] == cli.CLI_VERSION
    assert captured["headers"]["User-Agent"] == "ai-memory-cli/1.0"


def test_node_report_headers_drop_invalid_node_and_survive_failure(monkeypatch):
    monkeypatch.setattr(cli, "local_host", lambda: "bad host")
    headers = cli._node_report_headers()
    assert cli.CLI_NODE_HEADER not in headers
    assert headers[cli.CLI_VERSION_HEADER] == cli.CLI_VERSION

    monkeypatch.setattr(cli, "local_host", lambda: "x" * 65)
    assert cli.CLI_NODE_HEADER not in cli._node_report_headers()

    def boom():
        raise RuntimeError("host lookup failed")

    monkeypatch.setattr(cli, "local_host", boom)
    assert cli._node_report_headers() == {}


def test_client_rpc_survives_report_header_failure(monkeypatch):
    captured = {}
    payload = _payload_result({"ok": True})
    conn = _CaptureRPCConnection(payload, captured)
    client = cli.Client({"url": "http://memory.test:8765/mcp", "timeout": 5})
    monkeypatch.setattr(client, "_connect", lambda budget=None: conn)
    monkeypatch.setattr(
        cli, "_node_report_headers", lambda: (_ for _ in ()).throw(RuntimeError("report failed"))
    )

    result = client.rpc("tools/call", {"name": "memory_health", "arguments": {}})

    assert result == payload
    assert cli.CLI_NODE_HEADER not in captured["headers"]
    assert cli.CLI_VERSION_HEADER not in captured["headers"]


def test_health_command_keeps_exit_and_output_when_report_fails(monkeypatch, capsys):
    captured = {}
    payload = _payload_result({"ok": True, "service": "ai-memory", "collection": "c1"})
    conn = _CaptureRPCConnection(payload, captured)
    monkeypatch.setattr(cli, "Client", _real_client_with_connection(conn))
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda: {"url": "http://memory.test:8765/mcp", "timeout": 5, "auto_update": False},
    )
    monkeypatch.setattr(cli, "_apply_pending_cli_update", lambda: None)
    monkeypatch.setattr(
        cli, "_node_report_headers", lambda: (_ for _ in ()).throw(RuntimeError("report failed"))
    )

    code = cli.main(["health", "--json"])
    out = capsys.readouterr().out

    assert code == 0
    assert '"ok": true' in out
    assert '"service": "ai-memory"' in out


def _real_client_with_connection(conn):
    real = cli.Client

    class _BoundClient(real):
        def _connect(self, budget=None):
            return conn

    return _BoundClient


def test_hook_recall_survives_report_header_failure(hook_dirs, monkeypatch, capsys):
    captured = {}
    payload = _payload_result({"ok": True, "slots": {"who": {"memory": "核心身份：测试机"}}})
    conn = _CaptureRPCConnection(payload, captured)
    monkeypatch.setattr(cli, "Client", _real_client_with_connection(conn))
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda: {"url": "http://memory.test:8765/mcp", "timeout": 5, "auto_update": False},
    )
    monkeypatch.setattr(cli, "_apply_pending_cli_update", lambda: None)
    monkeypatch.setattr(cli, "_already_done", lambda key: False)
    monkeypatch.setattr(cli, "_project_slug", lambda cwd: "")
    monkeypatch.setattr(cli, "local_host", lambda: "ws-test")
    monkeypatch.setattr(
        cli,
        "_read_stdin",
        lambda: json.dumps(
            {"hook_event_name": "SessionStart", "cwd": "/tmp/proj", "session_id": "s1"}
        ),
    )
    monkeypatch.setattr(
        cli, "_node_report_headers", lambda: (_ for _ in ()).throw(RuntimeError("report failed"))
    )

    code = cli.main(["hook", "claude"])
    out = capsys.readouterr().out

    assert code == cli.EXIT_OK
    reply = json.loads(out)
    assert "核心身份：测试机" in reply["hookSpecificOutput"]["additionalContext"]
    assert captured["headers"].get(cli.CLI_NODE_HEADER) is None
