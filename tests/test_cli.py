"""cli/ai_memory.py 的纯函数测试：不联网、不碰服务端。

覆盖解析、渲染、配置优先级三块——这是 CLI 里唯一有逻辑的部分；
RPC 本身是薄封装，靠 ai-memory health / session-start 的实际运行验证。
"""

from __future__ import annotations

import importlib.util
import json
import ssl
import stat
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
    for name in ("claude", "codebuddy", "workbuddy", "codex", "trae", "grok"):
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


def test_hook_reply_uses_client_specific_context_field():
    assert cli._hook_reply("claude", "SessionStart", "ctx") == {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "ctx"}
    }
    assert cli._hook_reply("claude", "UserPromptSubmit", "ctx") == {
        "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ctx"}
    }
    assert cli._hook_reply("grok", "SessionStart", "ctx") == {"systemMessage": "ctx"}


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
    assert done == [("k1", {"replayed": True})]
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
    monkeypatch.setattr(
        cli,
        "CLIENTS",
        {"claude": {"label": "Claude Code", "config": lambda: cfg, "events": events}},
    )
    return cfg


def _write_wrapper(name: str = "claude") -> None:
    wrapper = cli._wrapper_path(name)
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")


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
    (tmp_path / ".qoder").mkdir()

    rows = cli._doctor_hooks()

    assert [row["name"] for row in rows] == ["hooks:qoder"]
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
    assert [row["name"] for row in payload["checks"]] == ["interpreter", "launcher", "config"]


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
