#!/usr/bin/env python3
"""ai-memory CLI —— 客户端侧薄壳，纯标准库。

只做一件事：把子命令翻译成一次 MCP `tools/call`（HTTP + TLS），再把结果渲染成
模型/人好读的紧凑文本。业务逻辑全在服务端，这里不含任何 ai-memory 依赖。

配置（优先级：环境变量 > 配置文件 > 内置默认）：
    ~/.ai-memory-hook/config.json
        url          MCP 端点，默认 https://memory.example.com:8765/mcp
        token        Bearer token
        ca           内部 CA 证书路径；文件不存在且 pin_sha256 为空则拒绝连接
        pin_sha256   叶证书 SHA-256（无冒号、大写），固定值，防止中间人
        timeout      秒，默认 8
        absorb_global  收尾抽取时是否再写一份到 global，默认 false
        auto_update    非 hook 命令是否按 24 小时窗口检查 CLI 更新，默认 true
    环境变量：AI_MEMORY_MCP_URL / AI_MEMORY_TOKEN / AI_MEMORY_CA / AI_MEMORY_PIN /
    AI_MEMORY_TIMEOUT / AI_MEMORY_ABSORB_GLOBAL / AI_MEMORY_AUTO_UPDATE /
    AI_MEMORY_HOST_TAG
    注意：配置文件只放 ~/.ai-memory-hook/config.json，不要复用旧客户端目录。

退出码：0 成功；2 服务端拒绝或参数错误；3 连不上、TLS 失败或鉴权失败。

用法示例：
    ai-memory health
    ai-memory brief --limit 6
    ai-memory search "证书 问题" --limit 5
    ai-memory add "结论原文" --project gitee.com/org/repo
    ai-memory update <id> "修正后的原文" --secret-ref 1Password:prod-db
    ai-memory get <id>
    ai-memory pin get who
    ai-memory pin set who sochina
    ai-memory call memory_backup --args '{}'          # 其余工具的后门
    ai-memory archive [--file PATH]           # 压缩前把对话抽成暂存事实，等审核
    ai-memory review                          # 终端里逐条审核；子命令 list/diff/approve/reject/edit
    ai-memory outbox-flush                    # 重放本机 outbox 里未送到的 memory_absorb
    ai-memory hook claude                     # hook 总入口：stdin payload 的 hook_event_name
                                                  # SessionStart / Stop / PreCompact
    ai-memory install-hooks               # 把 hook 装到本机所有 AI coding 客户端（幂等）
    ai-memory install-cli                 # 把当前 CLI 装到 ~/.ai-memory-hook/ai-memory.py
    ai-memory self-update [--dry-run] [--force]  # 手动检查并更新已安装的 CLI
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

CLI_VERSION = "2027.01.01.2"
CLI_VERSION_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d+$")
CLI_VERSION_LINE = re.compile(r'^CLI_VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
CLI_NODE_HEADER = "X-AI-Memory-Node"
CLI_VERSION_HEADER = "X-AI-Memory-CLI-Version"
CLI_NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

HOME = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or "~").expanduser()
# 与 hook 同目录，独立于其他客户端配置
CONFIG_PATH = Path(
    os.environ.get("AI_MEMORY_CLI_CONFIG") or HOME / ".ai-memory-hook" / "config.json"
)

# hook 相关（沿用旧 node 脚本的路径，保证 state 去重与日志连续）
HOOK_BASE = HOME / ".ai-memory-hook"
HOOK_STATE = HOOK_BASE / "state"
HOOK_LOG = HOOK_BASE / "hook.log"
CLI_INSTALL_PATH = HOOK_BASE / "ai-memory.py"
CLI_PENDING_PATH = HOOK_BASE / "ai-memory.py.next"
CLI_BACKUP_PATH = HOOK_BASE / "ai-memory.py.bak"
CLI_STATE_PATH = HOOK_BASE / "cli-update.json"
CLI_UPDATE_INTERVAL = 24 * 3600
CLI_UPDATE_TIMEOUT = 3.0

_PLATFORM_CA = str(HOOK_BASE / "ai-memory-ca.crt")

DEFAULTS = {
    "url": "https://memory.example.com:8765/mcp",
    # 叶证书 SHA-256。有 CA 文件时可留空；没有 CA 时必须填写，否则拒绝连接。
    "pin_sha256": "",
    "timeout": 8.0,
    "ca": _PLATFORM_CA,
    "absorb_global": False,
    "auto_update": True,
}

EXIT_OK, EXIT_USAGE, EXIT_TRANSPORT = 0, 2, 3
CLIP = 400  # 单条记忆的展示上限
BRIEF_ITEM = 280  # brief 渲染的单条上限
SESSION_TTL = 24 * 3600
# 收尾抽取连不上时暂存在本机。只存 memory_absorb 的原始参数，不回假 id，也不做嵌入。
OUTBOX_MAX = 20
OUTBOX_TTL = 24 * 3600
OUTBOX_INFLIGHT_MS = 120_000  # 超时后先按住，避免服务端还在抽时立刻再送一遍
OUTBOX_MIN_BUDGET = 4.0  # 剩下的时间不够一次抽取就留给下一次 hook
_HOOK_BUDGET = {"SessionStart": 18.0, "UserPromptSubmit": 12.0}

# hook 召回：跨机器标注、prompt 去重、trace。与薄包装配套，逻辑只在这里一份。
# 缓存和 trace 跟 state 一样留在 ~/.ai-memory-hook，不进 /tmp。
HOOK_CACHE = HOOK_BASE / "hook-cache.json"
HOOK_TRACE = HOOK_BASE / "hook-trace.log"
_TRACE_MAX = 256 * 1024
CACHE_TTL = 90  # 秒；同一 prompt 90s 内不重复召回
MAX_CONTEXT_CHARS = 1800
WIN_ONLY = re.compile(
    r"(%LOCALAPPDATA%|%APPDATA%|%USERPROFILE%|[A-Z]:\\\\|[A-Z]:/|盘符|D 盘|"
    r"winget|PowerShell|powershell|services\.msc|注册表|mklink|subst|"
    r"微软商店|MS Store|Codex 桌面版)",
)
LINUX_ONLY = re.compile(
    r"(/home/|/etc/|/usr/|systemd|apt-get|apt install|\bapt\b|~/.config|~/\.local|"
    r"Debian|glibc|GLIBC|trixie)",
    re.IGNORECASE,
)
HOST_RE = re.compile(r"host:([A-Za-z0-9._-]+)")
# 显式机器 ID：<类别前缀>-<标准小写 UUID>。srv- 只用于存量远程主机，不作为环境变量合法值。
HOST_ID_RE = re.compile(
    r"^(?:win|linux|wsl|vm-win|vm-linux)-"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
REMOTE_PATH = re.compile(r"(/srv/|/opt/|/var/lib/)")
DECISION_PAT = re.compile(
    r"(记住|以后都|以后再|从此|以后不|不要再|别再|不准|禁止|约定|"
    r"默认用|默认走|一律|统一用|都要|永远|from now on|always use|never use)",
    re.IGNORECASE,
)
QUESTION_PAT = re.compile(r"[?？]$|^(怎么|什么|为什么|如何|能不能|是否|哪里|哪个)")
_HOST_CACHE: str | None = None
_HOST_SOURCE = "auto"
_HOST_WARN: str | None = None


class TransportError(RuntimeError):
    """连不上、TLS 失败、响应不可解析 —— 统一 exit 3。"""


# --------------------------------------------------------------------------- 配置


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.is_file():
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise TransportError(f"配置文件无法解析：{CONFIG_PATH}：{exc}") from exc
    for key, env in (
        ("url", "AI_MEMORY_MCP_URL"),
        ("token", "AI_MEMORY_TOKEN"),
        ("ca", "AI_MEMORY_CA"),
        ("pin_sha256", "AI_MEMORY_PIN"),
        ("timeout", "AI_MEMORY_TIMEOUT"),
        ("absorb_global", "AI_MEMORY_ABSORB_GLOBAL"),
        ("auto_update", "AI_MEMORY_AUTO_UPDATE"),
    ):
        val = os.environ.get(env)
        if val:
            cfg[key] = val
    cfg["pin_sha256"] = str(cfg.get("pin_sha256") or "").replace(":", "").upper()
    cfg["absorb_global"] = _as_bool(cfg.get("absorb_global"))
    cfg["auto_update"] = _as_bool(cfg.get("auto_update"))
    return cfg


# --------------------------------------------------------------------------- 传输


class Client:
    """一次性的 MCP over HTTP 客户端（无会话状态，服务端支持无 sid 调用）。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.url = urlsplit(cfg["url"])
        self.timeout = float(cfg.get("timeout") or 8.0)
        self._seq = 0
        self._conn: http.client.HTTPConnection | None = None
        # perf_counter 绝对时刻；hook 用它兜住整次调用的总时限。
        self.deadline: float | None = None

    def _remaining(self) -> float:
        """本次 socket 操作可用秒数：单次 timeout 与总 deadline 取小。"""
        if self.deadline is None:
            return self.timeout
        left = self.deadline - time.perf_counter()
        if left <= 0:
            raise TransportError(f"超时（本次调用时限已用完）：{self.cfg.get('url')}")
        return min(self.timeout, left)

    # -- 连接 ---------------------------------------------------------------
    def _context(self) -> ssl.SSLContext | None:
        if self.url.scheme != "https":
            return None
        ca = self.cfg.get("ca")
        if ca and Path(ca).is_file():
            return ssl.create_default_context(cafile=str(ca))
        if not self.cfg.get("pin_sha256"):
            raise TransportError(
                "HTTPS 没有可用 CA，且 pin_sha256 为空，已拒绝连接。"
                "请放置 CA 文件，或设置 pin_sha256 / AI_MEMORY_PIN 核对叶证书"
            )
        # 内部 CA 不在系统库：跳过链校验，只认固定指纹。指纹在 _pin 里核对。
        return ssl._create_unverified_context()  # noqa: S323

    def _connect(self, budget: float | None = None) -> http.client.HTTPConnection:
        if self._conn is not None:
            return self._conn
        host = self.url.hostname or ""
        port = self.url.port or (443 if self.url.scheme == "https" else 80)
        timeout = self.timeout if budget is None else budget
        ctx = self._context()
        conn = (
            http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
            if ctx is not None
            else http.client.HTTPConnection(host, port, timeout=timeout)
        )
        try:
            conn.connect()
        except TimeoutError as exc:
            conn.close()
            raise TransportError(f"超时（{timeout:.1f}s）：{host}:{port}") from exc
        except ssl.SSLError as exc:
            conn.close()
            raise TransportError(f"TLS 失败：{exc}（检查 {self.cfg.get('ca')} 是否存在）") from exc
        except OSError as exc:
            conn.close()
            raise TransportError(f"连不上 {host}:{port}：{exc}") from exc
        if ctx is not None:
            try:
                self._pin(conn, host)
            except TransportError:
                conn.close()
                raise
        self._conn = conn
        return conn

    def _pin(self, conn: http.client.HTTPConnection, host: str) -> None:
        want = self.cfg.get("pin_sha256")
        if not want:
            return
        try:
            der = conn.sock.getpeercert(binary_form=True)  # type: ignore[union-attr]
        except (AttributeError, ValueError) as exc:
            raise TransportError(f"取不到证书：{exc}") from exc
        got = hashlib.sha256(der).hexdigest().upper()
        if got != want:
            conn.close()
            raise TransportError(
                f"证书指纹不匹配：{host} 实际 {got[:16]}…，固定值 {want[:16]}…（证书可能被替换）"
            )

    # -- RPC ----------------------------------------------------------------
    def rpc(self, method: str, params: dict) -> dict:
        self._seq += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self._seq, "method": method, "params": params},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Content-Length": str(len(body)),
            "User-Agent": "ai-memory-cli/1.0",
        }
        try:
            headers.update(_node_report_headers())
        except Exception:
            pass
        token = self.cfg.get("token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        path = self.url.path or "/mcp"
        if self.url.query:
            path += f"?{self.url.query}"
        conn = self._connect(self._remaining())
        try:
            if conn.sock is not None:
                conn.sock.settimeout(self._remaining())
            conn.request("POST", path, body=body, headers=headers)
            if conn.sock is not None:
                conn.sock.settimeout(self._remaining())
            resp = conn.getresponse()
            if conn.sock is not None:
                conn.sock.settimeout(self._remaining())
            raw = resp.read()
            status = resp.status
        except TransportError:
            self.close()
            raise
        except TimeoutError as exc:
            self.close()
            raise TransportError(f"超时（{self.timeout:g}s）：{self.cfg['url']}") from exc
        except (http.client.HTTPException, OSError) as exc:
            self.close()
            raise TransportError(f"请求失败：{exc}") from exc
        if status in (401, 403):
            raise TransportError(f"鉴权失败（HTTP {status}）：检查配置里的 token")
        if status >= 500:
            raise TransportError(f"服务端错误 HTTP {status}")
        if status >= 400:
            hint = raw.decode("utf-8", "replace").strip().replace("\n", " ")[:120]
            raise TransportError(f"请求被拒绝（HTTP {status}）" + (f"：{hint}" if hint else ""))
        payload = _parse_payload(raw.decode("utf-8", "replace"))
        if isinstance(payload, dict) and payload.get("error"):
            err = payload["error"]
            raise ServerError(str(err.get("message") or err)[:300])
        return payload

    def call(self, name: str, arguments: dict) -> tuple[dict | str, float]:
        started = time.perf_counter()
        payload = self.rpc("tools/call", {"name": name, "arguments": arguments})
        elapsed = (time.perf_counter() - started) * 1000
        result = (payload or {}).get("result") or {}
        if result.get("isError"):
            text = _content_text(result)
            raise ServerError(text[:300])
        content = result.get("content")
        if isinstance(content, list) and content:
            text = _content_text(result)
            try:
                parsed = json.loads(text)
            except ValueError:
                return text, elapsed
            if isinstance(parsed, dict) and parsed.get("ok") is False and parsed.get("error"):
                raise ServerError(str(parsed["error"])[:300])
            return parsed, elapsed
        return result, elapsed

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class ServerError(RuntimeError):
    """服务端返回业务错误 —— exit 2。"""


def _content_text(result: dict) -> str:
    parts = [str(c.get("text") or "") for c in (result.get("content") or []) if isinstance(c, dict)]
    return "".join(parts)


def _parse_payload(raw: str) -> dict:
    """MCP 可能回 SSE（`data: {...}`）或裸 JSON，两种都吃。"""
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                return json.loads(chunk)
            except ValueError:
                continue
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise TransportError(f"响应无法解析：{raw[:120]!r}") from exc


# --------------------------------------------------------------------------- 渲染


def _clip(text: object, limit: int = CLIP) -> str:
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _short_date(value: object) -> str:
    return str(value or "")[:10]


def render_health(data: dict, elapsed: float) -> str:
    if not isinstance(data, dict):
        return str(data)
    keep = (
        "service",
        "pid",
        "collection",
        "vector_store",
        "qdrant_points",
        "llm_model",
        "embed_model",
        "embed_dims",
        "uptime_s",
    )
    fields = [f"{k}={data[k]}" for k in keep if k in data]
    status = "ok" if data.get("ok") else "NOT OK"
    return f"{status}  {'  '.join(fields)}  ({elapsed:.0f}ms)"


def render_search(data: dict, elapsed: float) -> str:
    rows = data.get("results") or data.get("memories") or []
    scope = data.get("project") or "global"
    head = f"{len(rows)} 条 · project={scope} · mode={data.get('mode', '?')} · {elapsed:.0f}ms"
    if not rows:
        return head + "\n（没搜到；换个关键词，或省略 project 查全局）"
    lines = [head]
    for row in rows:
        cat = row.get("category") or row.get("kind") or "fact"
        score = row.get("score")
        score_s = f"  {score:.2f}" if isinstance(score, (int, float)) else ""
        lines.append(
            f"{row.get('id')}  [{cat}]{score_s}  {_clip(row.get('memory') or row.get('text'))}"
        )
    return "\n".join(lines)


def render_brief(data: dict, elapsed: float, project: str | None = None) -> str:
    core = data.get("core") or []
    items = data.get("memories") or []
    label = project or data.get("project") or "global"
    total = data.get("total", len(items))
    lines = [f"{label} · 核心 {len(core)} 条 · 近期 {len(items)}/{total} 条 · {elapsed:.0f}ms"]
    if core:
        lines.append("[核心]")
        for c in core:
            slot = c.get("slot") or c.get("category") or "core"
            lines.append(f"- ({slot}) {_clip(c.get('memory') or c.get('text'), BRIEF_ITEM)}")
    if items:
        lines.append("[近期高价值]")
        for m in items:
            cat = m.get("category") or "fact"
            lines.append(
                f"- ({cat}) {_short_date(m.get('created_at'))} "
                f"{_clip(m.get('memory') or m.get('text'), BRIEF_ITEM)}"
            )
    if not core and not items:
        lines.append("（这个 project 没有记忆；换 slug 或查全局）")
    return "\n".join(lines)


def render_write(data: dict, elapsed: float) -> str:
    if not isinstance(data, dict):
        return str(data)
    ids: list[str] = []
    if isinstance(data.get("id"), str):
        ids.append(data["id"])
    ids.extend(str(x) for x in (data.get("ids") or []))
    for row in data.get("added") or []:
        if isinstance(row, dict) and row.get("id"):
            ids.append(str(row["id"]))
    ids = list(dict.fromkeys(ids))
    event = next(
        (
            r.get("event")
            for r in (data.get("added") or [])
            if isinstance(r, dict) and r.get("event")
        ),
        None,
    )
    parts = ["ok"]
    if event:
        parts.append(f"event={event}")
    if ids:
        parts.append("id=" + (ids[0] if len(ids) == 1 else ",".join(ids)))
    for key in ("project", "category", "sensitivity", "valid_from"):
        if data.get(key):
            parts.append(f"{key}={data[key]}")
    if data.get("count") and data.get("count") != 1:
        parts.append(f"count={data['count']}")
    if data.get("deduped"):
        parts.append("deduped(已存在，未新增)")
    if data.get("superseded"):
        parts.append("superseded(旧条目已作废)")
    warn = ""
    if data.get("redacted"):
        warn = "\n⚠ 正文里的凭证已打码；真实值位置请用 --secret-ref 传（如 1Password:prod-db）。"
    if data.get("pointer_required"):
        warn += "\n⚠ 正文含凭证但没给 secret_ref：补位置后 ai-memory update <id> 再写一次。"
    elif data.get("pointer_missing"):
        warn += "\n⚠ payload 标了 pointer_missing：secret_ref 可能填成了值本身。"
    return f"{'  '.join(parts)}  ({elapsed:.0f}ms){warn}"


def dump(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- 客户端注册表
# 本机同时装着多个 AI coding 客户端，hook 配置的路径和文件形态各不相同。
# 这里只登记「装在哪、写哪个键、支持哪些事件」；payload 的字段差异由
# _hook_cwd / _transcript_path 兜住。加一个新客户端 = 加一条记录，不用改流程。
# 只登记已在本机验证过路径的客户端；没登记的可 `install-hooks --config <path>` 手工挂。


def _workbuddy_config() -> Path:
    base = os.environ.get("WORKBUDDY_DATA") or os.environ.get("WORKBUDDY_HOME")
    if not base:
        base = r"C:\WorkBuddyData\.workbuddy" if os.name == "nt" else str(HOME / ".workbuddy")
    return Path(base) / "settings.json"


CLIENTS: dict[str, dict] = {
    "claude": {
        "label": "Claude Code",
        "config": lambda: HOME / ".claude" / "settings.json",
        "events": ("SessionStart", "UserPromptSubmit", "Stop", "PreCompact"),
    },
    "codebuddy": {
        "label": "CodeBuddy CLI",
        "config": lambda: HOME / ".codebuddy" / "settings.json",
        "events": ("SessionStart", "UserPromptSubmit", "Stop", "PreCompact"),
    },
    "workbuddy": {
        "label": "WorkBuddy",
        "config": _workbuddy_config,
        # WorkBuddy 的收尾事件叫 SessionEnd，没有 Stop
        "events": ("SessionStart", "SessionEnd"),
    },
    "codex": {
        "label": "Codex CLI",
        "config": lambda: HOME / ".codex" / "hooks.json",
        "events": ("SessionStart", "UserPromptSubmit", "Stop", "PreCompact"),
    },
    "trae": {
        "label": "Trae CN",
        "config": lambda: HOME / ".trae" / "hooks.json",
        "events": ("SessionStart", "Stop"),
    },
    "grok": {
        "label": "Grok",
        "config": lambda: HOME / ".grok" / "hooks" / "ai-memory.json",
        # Grok 的 UserPromptSubmit 允许时丢弃 stdout，无法注入上下文；
        # SessionStart 读顶层 systemMessage，由 cmd_hook 单独输出。
        "events": ("SessionStart", "Stop", "PreCompact"),
    },
    "cursor": {
        "label": "Cursor",
        "config": lambda: HOME / ".cursor" / "hooks.json",
        # Cursor 的 hooks.json 是平铺 [{command, timeout}]，事件键用 camelCase，
        # 不能套 Claude 的 {hooks: [...]} 分组；sessionStart 的输出字段是 additional_context。
        "events": ("SessionStart", "Stop", "PreCompact"),
        "style": "flat",
        "event_names": {
            "SessionStart": "sessionStart",
            "Stop": "stop",
            "PreCompact": "preCompact",
        },
    },
    "qoder": {
        "label": "Qoder",
        "config": lambda: HOME / ".qoder" / "settings.json",
        # 用户级配置 ~/.qoder/settings.json，hooks 结构与 Claude 一致。
        "events": ("SessionStart", "UserPromptSubmit", "Stop", "PreCompact"),
    },
}

# hook 事件 -> 超时（秒）。Stop 要读 transcript 再让服务端抽事实，给足时间。
EVENT_TIMEOUT = {
    "SessionStart": 20,
    "Stop": 30,
    "SessionEnd": 30,
    "PreCompact": 30,
    "UserPromptSubmit": 15,
}


def _client_spec(name: str) -> dict | None:
    return CLIENTS.get(name.strip().lower())


def _hook_style_flat(spec: dict | None) -> bool:
    return bool(spec and spec.get("style") == "flat")


def _event_key(spec: dict | None, event: str) -> str:
    """客户端配置文件里的事件键名（Cursor 用 camelCase）。"""
    names = (spec or {}).get("event_names")
    if isinstance(names, dict) and event in names:
        return str(names[event])
    return event


def _wrapper_path(client: str) -> Path:
    suffix = ".cmd" if os.name == "nt" else ".sh"
    return HOOK_BASE / f"ai-memory-brief-{client}{suffix}"


def _ai_memory_launcher() -> str:
    """包装脚本里调用的 ai-memory 入口，优先用同目录的 shim。"""
    forced = os.environ.get("AI_MEMORY_BIN")
    if forced:
        return forced
    name = "ai-memory.cmd" if os.name == "nt" else "ai-memory"
    candidate = HOME / "bin" / name
    return str(candidate) if candidate.exists() else name


def _write_wrapper(client: str) -> Path:
    """写 <client> 的 hook 包装脚本；已存在则原地更新。"""
    path = _wrapper_path(client)
    path.parent.mkdir(parents=True, exist_ok=True)
    launcher = _ai_memory_launcher()
    if os.name == "nt":
        body = (
            "@echo off\r\n"
            f"rem ai-memory hook -> {client}（payload 从 stdin 读，"
            f"事件由 hook_event_name 决定）\r\n"
            f'call "{launcher}" hook {client}\r\n'
        )
    else:
        body = (
            "#!/bin/sh\n"
            f"# ai-memory hook -> {client}（payload 从 stdin 读，事件由 hook_event_name 决定）\n"
            f'exec "{launcher}" hook {client}\n'
        )
    path.write_text(body, encoding="utf-8", newline="")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _ensure_hook_dir() -> None:
    HOOK_BASE.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(HOOK_BASE, 0o700)
        except OSError:
            pass


def _drop_legacy_tmp() -> None:
    """删掉旧的 /tmp 固定文件。只删自己拥有的普通文件，不跟随符号链接。"""
    if os.name == "nt" or HOOK_BASE != HOME / ".ai-memory-hook":
        return
    for name in ("ai-memory-hook-cache.json", "ai-memory-hook-trace.log"):
        path = Path("/tmp") / name
        try:
            info = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            continue
        try:
            path.unlink()
        except OSError:
            pass


def _open_private(path: Path, flags: int) -> int:
    """打开 hook 文件。不跟随符号链接；新建或已有文件都收成 0600。"""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    mode_flags = flags | nofollow
    try:
        fd = os.open(path, mode_flags, 0o600)
    except OSError as exc:
        if not (nofollow and exc.errno == errno.ELOOP and path.is_symlink()):
            raise
        path.unlink()
        fd = os.open(path, mode_flags, 0o600)
    if os.name != "nt":
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            os.close(fd)
            raise
    return fd


def _read_private(path: Path) -> str:
    try:
        fd = _open_private(path, os.O_RDONLY)
    except OSError:
        return ""
    try:
        fh = os.fdopen(fd, "r", encoding="utf-8")
    except OSError:
        os.close(fd)
        return ""
    with fh:
        return fh.read()


def _write_private(path: Path, text: str, *, append: bool) -> None:
    if append:
        fd = _open_private(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            fh = os.fdopen(fd, "a", encoding="utf-8")
        except OSError:
            os.close(fd)
            raise
        with fh:
            fh.write(text)
        return
    # 非追加写入走同目录临时文件 + os.replace，避免并发读者看到半截 JSON。
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = _open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except OSError:
        os.close(fd)
        raise
    try:
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_cache() -> dict:
    try:
        raw = _read_private(HOOK_CACHE)
        loaded = json.loads(raw) if raw else {}
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _rotate_trace() -> None:
    if HOOK_TRACE.is_symlink():
        return
    try:
        if HOOK_TRACE.stat().st_size <= _TRACE_MAX:
            return
    except OSError:
        return
    previous = HOOK_TRACE.with_name(HOOK_TRACE.name + ".1")
    os.replace(HOOK_TRACE, previous)
    if os.name != "nt":
        try:
            os.chmod(previous, 0o600)
        except OSError:
            pass


def _log(client: str, message: str) -> None:
    try:
        _ensure_hook_dir()
        if HOOK_LOG.is_file() and HOOK_LOG.stat().st_size > 256 * 1024:
            HOOK_LOG.write_text("", encoding="utf-8")
        stamp = (
            time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            + f".{int(time.time() % 1 * 1000):03d}Z"
        )
        with HOOK_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} [{client}] {message}\n")
    except OSError:
        pass


def _read_stdin(timeout: float = 1.5) -> str:
    buf: list[str] = []

    def read() -> None:
        try:
            buf.append(sys.stdin.read())
        except (OSError, ValueError):
            pass

    th = threading.Thread(target=read, daemon=True)
    th.start()
    th.join(timeout)
    return buf[0] if buf else ""


def _project_from_git(cwd: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=2,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    cleaned = re.sub(r"\.git$", "", out, flags=re.I)
    m = re.match(r"^[a-z]+://(?:[^@/]+@)?([^/]+)/(.+)$", cleaned, re.I)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    m = re.match(r"^(?:ssh://)?(?:[^@]+@)?([^:/]+):(.+)$", cleaned)
    if m:
        return f"{m.group(1)}/{m.group(2)}"
    return None


def _project_from_svn(cwd: str) -> str | None:
    """SVN 工作副本的仓库根地址：从 .svn/wc.db 读，不依赖 svn 命令。"""
    if not cwd:
        return None
    base = os.path.abspath(cwd)
    while True:
        db = os.path.join(base, ".svn", "wc.db")
        if os.path.isfile(db):
            try:
                uri = Path(db).resolve().as_uri() + "?mode=ro"
                with sqlite3.connect(uri, uri=True, timeout=1) as conn:
                    row = conn.execute("SELECT root FROM REPOSITORY ORDER BY id LIMIT 1").fetchone()
            except (OSError, sqlite3.Error):
                return None
            if not row or not row[0]:
                return None
            return str(row[0]).strip().rstrip("/")
        parent = os.path.dirname(base)
        if parent == base:
            return None
        base = parent


def _project_slug(cwd: str) -> str | None:
    """hook 用的 project key：git remote > SVN 地址 > WorkBuddy 折叠 > 目录名。"""
    if not cwd:
        # git -C "" 会退回进程 cwd，拿到的是无关仓库，必须先挡住
        return None
    project = _project_from_git(cwd)
    if project:
        return project
    project = _project_from_svn(cwd)
    if project:
        return project
    norm = cwd.replace("\\", "/")
    if "/WorkBuddy/" in norm + "/":
        return "workbuddy"
    base = os.path.basename(norm.rstrip("/"))
    if not base:
        return None
    # 客户端把安装目录当 cwd 传进来时（如 C:/soft/WorkBuddy/versions/5.12.3），
    # 目录名是纯版本号，别拿它当 project scope 污染记忆。
    if re.fullmatch(r"v?\d+(?:\.\d+){1,3}", base, re.I):
        return "workbuddy"
    return re.sub(r"[^a-zA-Z0-9._-]+", "-", base).lower()


# hook payload 里各客户端对工作目录的字段名不统一；按优先级依次尝试。
_CWD_KEYS = (
    "cwd",
    "working_directory",
    "workingDirectory",
    "workspace",
    "workspace_path",
    "workspacePath",
    "workspace_folder",
    "workspaceFolder",
    "project_path",
    "projectPath",
    "project_dir",
    "root",
)
_CWD_ENV_KEYS = ("WORKBUDDY_WORKSPACE", "CODEBUDDY_WORKSPACE", "CLAUDE_PROJECT_DIR", "PWD")


def _hook_cwd(payload: dict) -> str:
    """从 hook payload 里取真实工作目录；取不到才退回进程 cwd。"""
    for key in _CWD_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    folders = (
        payload.get("workspaceFolders")
        or payload.get("workspace_folders")
        or payload.get("workspace_roots")
    )
    if isinstance(folders, list):
        for item in folders:
            path = item.get("path") if isinstance(item, dict) else item
            if isinstance(path, str) and path.strip():
                return path.strip()
    for key in _CWD_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            return value
    return os.getcwd()


def _infer_host() -> str:
    dist, ver = "", ""
    try:
        with open("/etc/os-release") as fh:
            for line in fh:
                key, _, val = line.strip().partition("=")
                if key == "ID":
                    dist = val.strip('"').lower()
                elif key == "VERSION_ID":
                    ver = val.strip('"').split(".")[0]
    except OSError:
        dist = sys.platform
    host = (socket.gethostname() or "host").split(".")[0][:12]
    return f"ws-{dist}{ver}-{host}".lower() if dist else f"ws-{host}".lower()


def _warn_host(message: str) -> None:
    try:
        sys.stderr.write(message + "\n")
    except OSError:
        pass
    _log("host", message)


def _read_host_id_file() -> str:
    try:
        return (HOOK_BASE / "host-id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _accept_host_id(raw: str) -> str | None:
    candidate = raw.strip().lower()
    if HOST_ID_RE.fullmatch(candidate):
        return candidate
    return None


def local_host() -> str:
    """机器标签：合法环境变量优先，其次本机 host-id 文件，否则按发行版和主机名推断。"""
    global _HOST_CACHE, _HOST_SOURCE, _HOST_WARN
    if _HOST_CACHE:
        return _HOST_CACHE
    forced = (os.environ.get("AI_MEMORY_HOST_TAG") or "").strip()
    if forced:
        accepted = _accept_host_id(forced)
        if accepted:
            _HOST_CACHE = accepted
            _HOST_SOURCE = "env"
            _HOST_WARN = None
            return _HOST_CACHE
        _HOST_WARN = (
            f"AI_MEMORY_HOST_TAG 非法：{forced[:80]}，"
            "须为 win|linux|wsl|vm-win|vm-linux 加标准小写 UUID；已回落自动推断"
        )
        _warn_host(_HOST_WARN)
    stored = _read_host_id_file()
    if stored:
        accepted = _accept_host_id(stored)
        if accepted:
            _HOST_CACHE = accepted
            _HOST_SOURCE = "file"
            return _HOST_CACHE
        file_warn = (
            f"host-id 文件非法：{stored[:80]}，"
            "须为 win|linux|wsl|vm-win|vm-linux 加标准小写 UUID；已回落自动推断"
        )
        _HOST_WARN = f"{_HOST_WARN}；{file_warn}" if _HOST_WARN else file_warn
        _warn_host(file_warn)
    inferred = _infer_host()
    _HOST_CACHE = inferred
    _HOST_SOURCE = "auto"
    return _HOST_CACHE


def _node_report_headers() -> dict[str, str]:
    """机器 ID 和 CLI 版本附在已有请求头上，失败时直接省略，不影响调用。"""
    try:
        headers: dict[str, str] = {}
        version = CLI_VERSION.strip()
        if len(version) <= 32 and CLI_VERSION_RE.fullmatch(version):
            headers[CLI_VERSION_HEADER] = version
        node = local_host().strip()
        if node and CLI_NODE_RE.fullmatch(node):
            headers[CLI_NODE_HEADER] = node
        return headers
    except Exception:
        return {}


def host_of(item: dict) -> str | None:
    m = HOST_RE.search(str(item.get("source") or ""))
    return m.group(1).lower() if m else None


def foreign_mark(item: dict) -> str:
    """本机条目返回空串，否则返回 [他机:…] / [远程主机:…] 标注。"""
    me = local_host()
    tag = host_of(item)
    if tag:
        if tag == me:
            return ""
        return f"[远程主机:{tag[4:]}]" if tag.startswith("srv-") else f"[他机:{tag}]"
    text = item.get("memory") or item.get("text") or ""
    if REMOTE_PATH.search(text):
        return "[远程主机:server]"
    if sys.platform.startswith("linux") and WIN_ONLY.search(text) and not LINUX_ONLY.search(text):
        return "[他机:win11?]"
    return ""


def _annotate(items: list[dict], max_foreign: int) -> list[dict]:
    """同行工作站限量保留（路径不适用本机），远程服务器标注但不丢（可 ssh）。"""
    local, peers, servers = [], [], []
    for it in items:
        if not isinstance(it, dict):
            continue
        mark = foreign_mark(it)
        if not mark:
            local.append(it)
            continue
        tagged = {**it, "_mark": mark}
        if (host_of(it) or "").startswith("srv-"):
            servers.append(tagged)
        elif max_foreign > 0:
            peers.append(tagged)
            max_foreign -= 1
    return local + peers + servers


def _fmt_items(items: list[dict], header: str) -> list[str]:
    lines = [header]
    for it in items:
        text = (it.get("text") or it.get("memory") or "").strip().replace("\n", " ")
        if not text:
            continue
        cat = it.get("category") or "fact"
        when = (it.get("created_at") or it.get("valid_from") or "")[:10]
        stamp = f"{when} " if when else ""
        mark = it.get("_mark")
        prefix = f"{mark} " if mark else ""
        if len(text) > 260:
            text = text[:257] + "..."
        lines.append(f"- [{cat} {stamp}] {prefix}{text}".replace(" ]", "]"))
    return lines


def _clip_ctx(text: str) -> str:
    return text if len(text) <= MAX_CONTEXT_CHARS else text[:MAX_CONTEXT_CHARS] + "\n- ..."


def _is_duplicate(prompt: str) -> bool:
    # Short prompt cache key, not a security primitive.
    # nosemgrep: ai-memory-weak-hash
    key = hashlib.sha1(prompt.encode(), usedforsecurity=False).hexdigest()[:16]
    now = time.time()
    cache = _read_cache()
    try:
        seen = float(cache.get(key, 0))
    except (TypeError, ValueError):
        return False
    return now - seen < CACHE_TTL


def _cache_write(prompt: str) -> None:
    # Short prompt cache key, not a security primitive.
    # nosemgrep: ai-memory-weak-hash
    key = hashlib.sha1(prompt.encode(), usedforsecurity=False).hexdigest()[:16]
    now = time.time()
    kept: dict = {}
    for item_key, seen_at in _read_cache().items():
        try:
            if now - float(seen_at) < CACHE_TTL * 4:
                kept[item_key] = seen_at
        except (TypeError, ValueError):
            continue
    kept[key] = now
    try:
        _ensure_hook_dir()
        _drop_legacy_tmp()
        _write_private(HOOK_CACHE, json.dumps(kept), append=False)
    except OSError:
        pass


def _trace(line: str) -> None:
    try:
        _ensure_hook_dir()
        _drop_legacy_tmp()
        _rotate_trace()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_private(HOOK_TRACE, f"{stamp} {line}\n", append=True)
    except OSError:
        pass


def _state_file(key: str) -> Path:
    # Local dedupe state file name, not a security primitive.
    # nosemgrep: ai-memory-weak-hash
    return (
        HOOK_STATE
        / f"{hashlib.sha1(key.encode('utf-8'), usedforsecurity=False).hexdigest()[:16]}.json"
    )


def _already_done(key: str) -> bool:
    try:
        return time.time() - _state_file(key).stat().st_mtime < SESSION_TTL
    except OSError:
        return False


def _mark_done(key: str, info: dict) -> None:
    try:
        HOOK_STATE.mkdir(parents=True, exist_ok=True)
        _write_private(
            _state_file(key),
            dump({**info, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}),
            append=False,
        )
    except OSError:
        pass


def _absorb_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _state_record(key: str) -> dict | None:
    path = _state_file(key)
    try:
        if time.time() - path.stat().st_mtime >= SESSION_TTL:
            return None
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _absorb_unchanged(key: str, digest: str) -> bool:
    """同一去重键在有效期内，且 transcript 尾部摘要没变，才跳过再次吸收。

    旧 state 没有 digest 时仍按「这个 session 已经抽过」跳过，避免升级后把
    尚未过期的会话整段再送一遍。
    """
    record = _state_record(key)
    if record is None:
        return False
    previous = record.get("digest")
    if not isinstance(previous, str) or not previous:
        return True
    return previous == digest


def _absorb_log_fields(data: dict) -> str:
    queued = "true" if data.get("queued") else "false"
    text = f"facts={data.get('facts', 0)} skipped={data.get('skipped', 0)} queued={queued}"
    reason = str(data.get("reason") or "").strip()
    if reason:
        text += f" reason={reason}"
    return text


def _outbox_path() -> Path:
    return HOOK_BASE / "outbox.jsonl"


def _hook_deadline(event: str, started: float) -> float:
    return started + _HOOK_BUDGET.get(event, 28.0)


def _early_flush_deadline(event: str, started: float) -> float:
    """早退补发至少留出一次重放；不超过该事件的客户端 hook 超时。"""
    now = time.perf_counter()
    deadline = max(_hook_deadline(event, started), now + OUTBOX_MIN_BUDGET)
    replay = 8.0  # 一次 absorb 常见 3–6s
    if deadline - now < replay:
        cap = started + float(EVENT_TIMEOUT.get(event, 20.0))
        if cap > now:
            deadline = min(cap, max(deadline, now + replay))
    return deadline


def _is_timeout(exc: BaseException) -> bool:
    return "超时" in str(exc)


class _OutboxLock:
    """跨进程独占 outbox。锁只包住文件改写，网络调用在锁外。"""

    def __init__(self) -> None:
        self._fh = None

    def __enter__(self) -> _OutboxLock:
        _ensure_hook_dir()
        fh = open(HOOK_BASE / "outbox.lock", "a+b")  # noqa: SIM115 —— 关掉放在 __exit__
        try:
            if fh.seek(0, os.SEEK_END) == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            fh.close()
            raise
        self._fh = fh
        return self

    def __exit__(self, *exc: object) -> None:
        fh = self._fh
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
            self._fh = None


def _outbox_chmod(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _outbox_nonempty() -> bool:
    try:
        return _outbox_path().stat().st_size > 0
    except OSError:
        return False


def _outbox_load(now: float) -> list[dict]:
    path = _outbox_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    _outbox_chmod(path)
    rows: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("tool") != "memory_absorb":
            continue
        args = row.get("args")
        if not isinstance(args, dict) or not isinstance(args.get("transcript"), str):
            continue
        try:
            at = float(row.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if at <= 0 or now - at >= OUTBOX_TTL:
            continue
        row["at"] = at
        rows.append(row)
    if len(rows) > OUTBOX_MAX:
        rows = rows[-OUTBOX_MAX:]
    return rows


def _outbox_store(rows: list[dict]) -> None:
    path = _outbox_path()
    if not rows:
        try:
            path.unlink()
        except OSError:
            pass
        return
    _ensure_hook_dir()
    tmp = path.with_suffix(".jsonl.tmp")
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    _outbox_chmod(path)


def _outbox_enqueue(client: str, key: str, args: dict, hold: bool) -> None:
    """把没送到的 memory_absorb 参数追加进队列。同一 key 只留最新一份。"""
    now = time.time()
    try:
        snapshot = json.loads(json.dumps(args, ensure_ascii=False))
    except (TypeError, ValueError):
        _log(client, "outbox skip (args not json)")
        return
    if not isinstance(snapshot, dict):
        return
    record: dict = {
        "at": now,
        "key": key,
        "tool": "memory_absorb",
        "args": snapshot,
    }
    if hold:
        record["inflight"] = int(now * 1000)
    try:
        with _OutboxLock():
            rows = [r for r in _outbox_load(now) if str(r.get("key") or "") != key]
            rows.append(record)
            if len(rows) > OUTBOX_MAX:
                rows = rows[-OUTBOX_MAX:]
            _outbox_store(rows)
            pending = len(rows)
    except OSError as exc:
        _log(client, f"outbox write failed ({exc})")
        return
    chars = len(str(snapshot.get("transcript") or ""))
    _log(client, f"outbox queued pending={pending} chars={chars}")


def _outbox_drop(key: str) -> None:
    try:
        with _OutboxLock():
            rows = [r for r in _outbox_load(time.time()) if str(r.get("key") or "") != key]
            _outbox_store(rows)
    except OSError:
        pass


def _outbox_claim(now: float, skip: set[str] | None = None) -> dict | None:
    """挑一条不在冷却里、这次也还没失败过的记录，标上 inflight。args 是副本。"""
    skipped = skip or set()
    with _OutboxLock():
        rows = _outbox_load(now)
        now_ms = int(now * 1000)
        chosen: dict | None = None
        for row in rows:
            key = str(row.get("key") or "")
            if key in skipped:
                continue
            try:
                inflight = int(row.get("inflight") or 0)
            except (TypeError, ValueError):
                inflight = 0
            if inflight and now_ms - inflight < OUTBOX_INFLIGHT_MS:
                continue
            row["inflight"] = now_ms
            chosen = {"key": key, "token": now_ms, "args": dict(row["args"])}
            break
        _outbox_store(rows)
        return chosen


def _outbox_release(key: str, token: int, keep: bool) -> int:
    """只动这一次认领。期间被换掉的同 key 新记录留在队列里。"""
    with _OutboxLock():
        rows = _outbox_load(time.time())
        kept: list[dict] = []
        for row in rows:
            try:
                inflight = int(row.get("inflight") or 0)
            except (TypeError, ValueError):
                inflight = 0
            if str(row.get("key") or "") == key and inflight == token:
                if keep:
                    row.pop("inflight", None)
                    kept.append(row)
                continue
            kept.append(row)
        _outbox_store(kept)
        return len(kept)


def _client_timeout(cli: Client, timeout: float) -> float:
    previous = cli.timeout
    cli.timeout = timeout
    conn = cli._conn
    sock = getattr(conn, "sock", None) if conn is not None else None
    if sock is not None:
        try:
            sock.settimeout(timeout)
        except OSError:
            pass
    return previous


def _outbox_flush(cli: Client, deadline: float, client: str) -> int:
    """连上之后按原参数重放。连不上就停；同一条在这次 hook 里只试一次。"""
    if not _outbox_nonempty():
        return 0
    sent = 0
    skipped: set[str] = set()
    while True:
        remain = deadline - time.perf_counter()
        if remain < OUTBOX_MIN_BUDGET:
            return sent
        try:
            claimed = _outbox_claim(time.time(), skipped)
        except OSError as exc:
            _log(client, f"outbox read failed ({exc})")
            return sent
        if claimed is None:
            return sent
        key = claimed["key"]
        token = int(claimed["token"])
        previous = _client_timeout(cli, min(25.0, remain - 1.0))
        try:
            data, _ = cli.call("memory_absorb", claimed["args"])
        except TransportError as exc:
            if not _is_timeout(exc):
                try:
                    _outbox_release(key, token, keep=True)
                except OSError:
                    pass
            _log(client, f"outbox hold ({exc})")
            return sent
        except ServerError as exc:
            try:
                left = _outbox_release(key, token, keep=True)
            except OSError:
                left = -1
            skipped.add(key)
            _log(client, f"outbox retry ({str(exc)[:160]}) pending={left}")
            continue
        else:
            if not isinstance(data, dict) or not data.get("ok", True):
                try:
                    left = _outbox_release(key, token, keep=True)
                except OSError:
                    left = -1
                skipped.add(key)
                _log(client, f"outbox retry ({str(data)[:160]}) pending={left}")
                continue
            try:
                left = _outbox_release(key, token, keep=False)
            except OSError:
                left = -1
            if key:
                replayed = str((claimed.get("args") or {}).get("transcript") or "")
                _mark_done(
                    key,
                    {
                        "replayed": True,
                        "chars": len(replayed),
                        "digest": _absorb_digest(replayed),
                    },
                )
            sent += 1
            fields = _absorb_log_fields(data if isinstance(data, dict) else {})
            _log(client, f"outbox replayed {fields} pending={left}")
        finally:
            _client_timeout(cli, previous)


def _flush_outbox_standalone(client: str, deadline: float) -> None:
    """这次 hook 自己没有可发的抽取，但队列里还有上次没送到的。"""
    if not _outbox_nonempty():
        return
    try:
        cfg = load_config()
    except TransportError as exc:
        _log(client, f"outbox hold ({exc})")
        return
    cfg["timeout"] = max(float(cfg.get("timeout") or 0), 25.0)
    hook_cli = Client(cfg)
    try:
        _outbox_flush(hook_cli, deadline, client)
    finally:
        hook_cli.close()


_CORE_LABELS = {"who": "身份", "where": "环境", "task": "当前任务"}


def _core_payload(cli: Client, scope: str | None) -> object:
    args = {"project": scope} if scope else {}
    data, _ = cli.call("memory_core_get", args)
    return data


def _collect_core(cli: Client, project: str | None) -> dict:
    """取 global 与项目两层的 core 槽，global 优先占位。

    who 属于全局身份，where/task 往往是项目级的；同一个槽两层都有时保留
    global 那份，避免项目里的临时任务盖掉跨机器的红线。
    SessionStart 要等两次 RPC，串行会把 hook 拖到超时边缘；项目层单独开
    连接并发查，结果仍按 global 优先合并。
    """
    if project:
        extra = Client(cli.cfg)
        extra.timeout = cli.timeout
        extra.deadline = getattr(cli, "deadline", None)
        box: dict = {}

        def fetch_project() -> None:
            try:
                box["data"] = _core_payload(extra, project)
            except BaseException as exc:  # noqa: BLE001 —— 交回调用线程按原路径抛
                box["error"] = exc
            finally:
                extra.close()

        worker = threading.Thread(target=fetch_project, name="ai-memory-core-project", daemon=True)
        worker.start()
        try:
            payloads = [_core_payload(cli, None)]
        finally:
            worker.join()
        if box.get("error") is not None:
            exc = box["error"]
            # 项目层失败不能让整次会话注入落空，global 部分仍然有效。
            _trace(f"core_project_error project={project} {type(exc).__name__}: {exc}")
        payloads.append(box.get("data"))
    else:
        payloads = [_core_payload(cli, None)]

    merged: dict = {}
    for data in payloads:
        if not isinstance(data, dict) or not data.get("ok", True):
            continue
        slots = data.get("slots")
        if not isinstance(slots, dict):
            continue
        for name, item in slots.items():
            if isinstance(item, dict) and (item.get("memory") or "").strip():
                merged.setdefault(name, item)
    return merged


def _render_core(slots: dict, project: str) -> tuple[str, int]:
    """只渲染 core 三槽。会话开始时还不知道要做什么，灌 12 条 ranked 记忆是噪声。"""
    parts: list[str] = []
    for name in ("who", "where", "task"):
        item = slots.get(name)
        if not isinstance(item, dict):
            continue
        text = (item.get("memory") or "").strip()
        if not text:
            continue
        mark = foreign_mark(item)
        label = _CORE_LABELS.get(name, name)
        parts.append(f"- [{label}]{' ' + mark if mark else ''} {text}")
    if not parts:
        return "", 0
    ctx = (
        f"[ai-memory core · 会话开始 · 本机={local_host()} · project={project}]\n"
        + "\n".join(parts)
        + "\n以上是常驻核心记忆；需要更细的项目历史时用 memory_search 检索，别凭印象补。"
        "标 [他机:…] 的条目属于另一台电脑，其盘符/路径/环境变量不适用于本机；"
        "标 [远程主机:…] 的条目来自远程服务器，需先 ssh 上去再执行。"
    )
    return _clip_ctx(ctx), len(parts)


def maybe_remember(
    payload: dict,
    cfg: dict,
    client: Client | None = None,
    project: str | None = None,
) -> None:
    """显式偏好/决策保守写入，source 带机器标签供跨机器标注。

    hook 入口把已连接的 client 和已解析的 project 传进来，避免同一次
    UserPromptSubmit 里重复建 TLS 连接、重复跑一次 git 解析。单独调用
    （不传）时仍走旧路径，兼容直接调用方。
    """
    prompt = (payload.get("prompt") or "").strip()
    if not (10 <= len(prompt) <= 400) or not DECISION_PAT.search(prompt):
        return
    if prompt.startswith("/") or "\n" in prompt or QUESTION_PAT.search(prompt):
        return
    if project is None:
        project = _project_slug(payload.get("cwd") or "")
    category = "decision" if re.search(r"(改用|改成|决定|定案|换成)", prompt) else "preference"
    args: dict = {
        "text": prompt,
        "category": category,
        "source": f"host:{local_host()};hook:auto",
        "dedupe": True,
        "split": False,
    }
    if project:
        args["project"] = project
    if client is not None:
        data, _ = client.call("memory_add", args)
    else:
        data, _ = _call(cfg, "memory_add", args)
    if isinstance(data, dict) and data.get("ok"):
        _log("hook", f"remembered as {category}")


_STOP_EVENTS = {"Stop", "SubagentStop", "SessionEnd", "AgentEnd"}

# 各客户端对「本轮对话落盘在哪」的字段名不统一，按优先级试。
_TRANSCRIPT_KEYS = (
    "transcript_path",
    "transcriptPath",
    "session_file",
    "sessionFile",
    "conversation_file",
    "conversationFile",
    "rollout_path",
    "rolloutPath",
    "log_path",
    "logPath",
)

ABSORB_MAX_CHARS = 12000  # 送进抽取的对话正文上限，够覆盖一轮任务又不至于爆上下文


def _transcript_path(payload: dict) -> str | None:
    for key in _TRANSCRIPT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _line_text(node: object, depth: int = 0) -> list[str]:
    """从一条 transcript 记录里尽力抽出人/模型说的话，格式各客户端不同。"""
    if depth > 6:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        out: list[str] = []
        for item in node:
            out.extend(_line_text(item, depth + 1))
        return out
    if not isinstance(node, dict):
        return []
    kind = str(node.get("type") or node.get("role") or "").lower()
    # 工具调用/结果对抽取事实没用，跳过省上下文
    if kind in {
        "tool_use",
        "tool_result",
        "function_call",
        "function_call_output",
        "reasoning",
        "system",
        "meta",
        "summary",
    }:
        return []
    for key in ("text", "content", "message", "payload", "delta"):
        if key in node:
            got = _line_text(node[key], depth + 1)
            if got:
                return got
    return []


def _transcript_tail(path: str, limit: int = ABSORB_MAX_CHARS) -> str:
    """读 transcript 尾部，拼成 role: text 的纯文本；读不到就返回空串。"""
    try:
        p = Path(path)
        if not p.is_file():
            return ""
        size = p.stat().st_size
        with p.open("rb") as fh:
            if size > 512 * 1024:
                fh.seek(-512 * 1024, os.SEEK_END)
                fh.readline()  # 丢掉被截断的首行
            blob = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines: list[str] = []
    for line in blob.splitlines():
        line = line.strip()
        if not line:
            continue
        role = ""
        try:
            rec = json.loads(line)
        except ValueError:
            lines.append(line)
            continue
        if isinstance(rec, dict):
            role = str(rec.get("role") or rec.get("type") or "").lower()
            if isinstance(rec.get("message"), dict):
                role = str(rec["message"].get("role") or role).lower()
        texts = _line_text(rec)
        body = " ".join(t.strip() for t in texts if t.strip())
        if not body:
            continue
        lines.append(f"{role}: {body}" if role in {"user", "assistant"} else body)
    text = "\n".join(lines)
    return text[-limit:] if len(text) > limit else text


def _hook_reply(client: str, event: str, text: str) -> dict:
    """各客户端读取上下文的字段不同。"""
    if client == "grok" and event == "SessionStart":
        return {"systemMessage": text}
    if client == "cursor" and event == "SessionStart":
        return {"additional_context": text}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _is_grok_payload(payload: dict) -> bool:
    """Grok 会顺带加载 ~/.claude/settings.json 的 hook，用 camelCase 字段识别。"""
    return isinstance(payload.get("hookEventName"), str) and isinstance(
        payload.get("sessionId"), str
    )


def cmd_hook(client: str, force_event: str | None = None) -> int:
    """所有客户端的 hook 总入口：读 stdin payload，按事件分流。"""
    started = time.perf_counter()
    raw = _read_stdin()
    payload: dict = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event = (
        force_event
        or payload.get("hook_event_name")
        or payload.get("hookEventName")
        or payload.get("event")
        or payload.get("type")
        or "SessionStart"
    )
    event = str(event).strip()
    # 大小写/别名归一，客户端之间不统一
    canonical = {
        "sessionstart": "SessionStart",
        "session_start": "SessionStart",
        "userpromptsubmit": "UserPromptSubmit",
        "user_prompt_submit": "UserPromptSubmit",
        "stop": "Stop",
        "subagentstop": "SubagentStop",
        "sessionend": "SessionEnd",
        "precompact": "PreCompact",
        "pre_compact": "PreCompact",
    }
    event = canonical.get(event.lower().replace("-", ""), event)
    if client == "claude" and _is_grok_payload(payload):
        client = "grok"
    if client == "grok" and event == "UserPromptSubmit":
        _log(client, "skip (grok discards UserPromptSubmit context)")
        return EXIT_OK
    cwd = _hook_cwd(payload)
    session_id = (
        payload.get("session_id") or payload.get("sessionId") or payload.get("conversation_id")
    )
    has_cwd = any(
        isinstance(payload.get(k), str) and payload.get(k).strip() for k in _CWD_KEYS
    ) or any(
        isinstance(payload.get(k), list) and payload.get(k)
        for k in ("workspaceFolders", "workspace_folders", "workspace_roots")
    )
    if not has_cwd:
        # payload 没带工作目录，说明客户端字段名还没对齐。只记字段名，不把 prompt 写进 trace。
        names = sorted(str(key) for key in payload)[:12]
        _trace(f"payload_no_cwd keys={names}")

    if event in _STOP_EVENTS or event == "PreCompact":
        kind = "precompact" if event == "PreCompact" else "stop"
        return _hook_stop(client, event, payload, cwd, session_id, started, kind)
    if event not in {"SessionStart", "UserPromptSubmit"}:
        _log(client, f"skip (unsupported event {event})")
        return EXIT_OK

    key = f"s:{session_id}" if session_id else f"d:{cwd}:{time.strftime('%Y-%m-%d')}"
    if event == "SessionStart" and _already_done(key):
        _log(client, "skip (already injected this session)")
        _flush_outbox_standalone(client, _hook_deadline(event, started))
        return EXIT_OK

    cfg = load_config()
    cli = Client(cfg)
    cli.deadline = _hook_deadline(event, started)
    try:
        project = _project_slug(cwd)
        if event == "SessionStart":
            slots = _collect_core(cli, project)
            text, shown = _render_core(slots, project or "global")
            total = shown
            if not text:
                _log(client, f"skip (no core for {project or 'global'})")
                _outbox_flush(cli, _hook_deadline(event, started), client)
                return EXIT_OK
            _mark_done(key, {"project": project, "chars": len(text)})
        elif event == "UserPromptSubmit":
            prompt = (payload.get("prompt") or "").strip()
            if not prompt:
                return EXIT_OK
            if _is_duplicate(prompt):
                _log(client, "skip (duplicate prompt)")
                _flush_outbox_standalone(client, _early_flush_deadline(event, started))
                return EXIT_OK
            args = {"query": prompt[:500], "limit": 5, "mode": "hybrid"}
            if project:
                args["project"] = project
            data, _ = cli.call("memory_search", args)
            if not isinstance(data, dict) or not data.get("ok", True):
                _log(client, "skip (search failed)")
                _flush_outbox_standalone(client, _early_flush_deadline(event, started))
                return EXIT_OK
            hits = data.get("results") or data.get("memories") or data.get("items") or []
            hits = [h for h in hits if (h.get("score") is None or h.get("score", 0) >= 0.35)][:5]
            if not hits:
                _outbox_flush(cli, _hook_deadline(event, started), client)
                return EXIT_OK
            hits = _annotate(hits, max_foreign=1)
            body = "\n".join(_fmt_items(hits, "")[1:])
            note = ""
            if any(h.get("_mark") for h in hits):
                note = (
                    "\n标 [他机:…] 的条目来自另一台电脑（如公司 Windows 笔记本），"
                    "其盘符/路径/环境变量/服务管理器不适用于本机；"
                    "标 [远程主机:…] 的条目来自远程服务器，需先 ssh 上去再执行。"
                )
            text = _clip_ctx(
                f"[ai-memory 自动召回 · 本机={local_host()} · project={project or 'global'}]\n"
                f"{body}\n"
                '命中旧结论但已被推翻时，用 memory_feedback(memory_id, verdict="wrong") 降权。'
                + note
            )
            shown = total = len(hits)
            _cache_write(prompt)
            maybe_remember(payload, cfg, client=cli, project=project)
        else:
            return EXIT_OK

        sys.stdout.write(json.dumps(_hook_reply(client, event, text), ensure_ascii=False))
        sys.stdout.flush()
        _log(
            client,
            f"ok event={event} project={project} shown={shown}/{total} chars={len(text)} "
            f"ms={int((time.perf_counter() - started) * 1000)}",
        )
        _trace(
            f"event={event} cwd={cwd} project={project or '-'} chars={len(text)} "
            f"ms={int((time.perf_counter() - started) * 1000)}"
        )
        _outbox_flush(cli, _hook_deadline(event, started), client)
        return EXIT_OK
    finally:
        cli.close()


def _hook_stop(
    client: str,
    event: str,
    payload: dict,
    cwd: str,
    session_id: str | None,
    started: float,
    kind: str = "stop",
) -> int:
    """会话结束：把本轮对话交给服务端抽事实。

    不做任何 stdout 输出——Stop 事件的返回值不参与上下文注入，写多了反而
    会被客户端当控制指令。任何异常都吞掉，绝不能让收尾卡住客户端退出。
    """
    deadline = _hook_deadline(event, started)
    path = _transcript_path(payload)
    if not path:
        _log(client, f"skip ({event}: no transcript in payload)")
        _trace(f"{event}_no_transcript client={client} keys={sorted(payload)[:12]}")
        _flush_outbox_standalone(client, deadline)
        return EXIT_OK
    text = _transcript_tail(path)
    if len(text) < 120:
        _log(client, f"skip ({event}: transcript too short, {len(text)} chars)")
        _flush_outbox_standalone(client, deadline)
        return EXIT_OK
    key = f"{kind}:{session_id or path}"
    digest = _absorb_digest(text)
    if _absorb_unchanged(key, digest):
        _log(client, f"skip ({event}: already absorbed)")
        _flush_outbox_standalone(client, deadline)
        return EXIT_OK

    project = _project_slug(cwd)
    cfg = load_config()
    targets: list[tuple[str, str | None]] = [(key, project)]
    if cfg.get("absorb_global") and project:
        targets.append((f"{key}:global", None))
    # 抽取要等模型出结果，普通查询的 8s 不够（实测 3–6s，模型慢时会更久）。
    # 客户端给 Stop 留 30s，这里取 25s，余 5s 收尾。
    cfg["timeout"] = max(float(cfg.get("timeout") or 0), 25.0)
    cli = Client(cfg)
    cli.deadline = deadline
    try:
        failed_any = False
        for target_key, scope_project in targets:
            if target_key != key and _absorb_unchanged(target_key, digest):
                _log(client, f"skip ({event}: {target_key} already absorbed)")
                continue
            args: dict = {
                "transcript": text,
                "source": f"host:{local_host()};hook:{kind};client:{client}",
            }
            if scope_project:
                args["project"] = scope_project
            failed: BaseException | None = None
            data: object = None
            try:
                data, _ = cli.call("memory_absorb", args)
            except (ServerError, TransportError) as exc:
                failed = exc
                _log(client, f"fail ({event}: absorb {scope_project or 'global'} {exc})")
            if failed is not None or not isinstance(data, dict) or not data.get("ok", True):
                if failed is None:
                    _log(client, f"fail ({event}: {str(data)[:160]})")
                hold = isinstance(failed, TransportError) and _is_timeout(failed)
                _outbox_enqueue(client, target_key, args, hold=hold)
                failed_any = True
                continue
            _outbox_drop(target_key)
            _mark_done(
                target_key,
                {"project": scope_project, "chars": len(text), "digest": digest},
            )
            _log(
                client,
                f"ok event={event} project={scope_project or 'global'} chars={len(text)} "
                f"{_absorb_log_fields(data)} "
                f"ms={int((time.perf_counter() - started) * 1000)}",
            )
        if not failed_any:
            _outbox_flush(cli, deadline, client)
        return EXIT_OK
    finally:
        cli.close()


# --------------------------------------------------------------------------- 安装 hook


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _hook_entries(data: dict, event: str) -> list:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    entries = hooks.get(event)
    return entries if isinstance(entries, list) else []


def _ai_memory_hooks(entries: list) -> list[dict]:
    """挑出 entries 里属于 ai-memory 的 hook（按包装脚本名识别，换客户端也要认出来）。

    兼容两种形态：Claude 式分组 entry["hooks"]，以及 Cursor 式扁平 entry 本身。
    """
    found: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        candidates = entry.get("hooks") if isinstance(entry.get("hooks"), list) else [entry]
        for hook in candidates:
            if not isinstance(hook, dict):
                continue
            command = str(hook.get("command") or "").lower()
            if "ai-memory-brief-" in command or ".ai-memory-hook" in command:
                found.append(hook)
    return found


def _has_command(entries: list, needle: str) -> bool:
    return any(
        needle.lower() in str(h.get("command") or "").lower() for h in _ai_memory_hooks(entries)
    )


def cmd_install_hooks(
    clients: list[str] | None,
    dry_run: bool = False,
    extra_config: str | None = None,
    events: tuple[str, ...] | None = None,
) -> int:
    """把 hook 装到本机所有（或指定）AI coding 客户端，幂等、保留既有 hook。"""
    targets: list[tuple[str, Path]] = []
    if extra_config:
        targets.append(("custom", Path(extra_config).expanduser()))
    names = [c.lower() for c in (clients or CLIENTS.keys())]
    for name in names:
        spec = _client_spec(name)
        if spec is None:
            print(f"  ??  {name}: 未登记的客户端，用 --config 指定配置路径", file=sys.stderr)
            continue
        targets.append((name, spec["config"]()))

    changed = 0
    for name, path in targets:
        spec = _client_spec(name)
        wanted = events or (spec["events"] if spec else ("SessionStart",))
        flat = _hook_style_flat(spec)
        if not path.exists() and not path.parent.exists():
            print(f"  --  {name}: 未安装（{path}）")
            continue
        data = _load_json(path)
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
        wrapper = _wrapper_path(name if name != "custom" else "custom")
        wrapper_name = wrapper.name.lower()
        # Windows 上有 hidden-hook.ps1 时新装也走隐藏窗口，避免 cmd.exe 黑窗；
        # WSL / 无该脚本的平台保持原样（.sh 或裸 .cmd）。
        hidden = HOME / ".codebuddy" / "hidden-hook.ps1"
        if os.name == "nt" and hidden.is_file():
            command = (
                "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass"
                f' -File "{hidden}" "{wrapper}"'
            )
        else:
            command = str(wrapper).replace("\\", "/")
        expected = command.replace("\\", "/")
        added: list[str] = []
        for event in wanted:
            key = _event_key(spec, event)
            entries = list(hooks.get(key) or [])
            existing = _ai_memory_hooks(entries)
            if existing:
                # 已有 ai-memory hook：同一个包装脚本就跳过，换了客户端名就原地改写，
                # 不叠加第二条（否则同一个事件会跑两遍 brief）。
                # 经 hidden-hook.ps1 隐藏窗口包装过的也算有效，别改回裸 .cmd（会弹黑窗）。
                if all(
                    str(h.get("command") or "").replace("\\", "/") == expected
                    or (
                        "hidden-hook.ps1" in str(h.get("command") or "").lower()
                        and wrapper_name in str(h.get("command") or "").lower()
                    )
                    for h in existing
                ):
                    continue
                for hook in existing:
                    hook["command"] = command
                    hook["timeout"] = EVENT_TIMEOUT.get(event, 20)
                hooks[key] = entries
                added.append(f"{event}(改写)")
                continue
            if flat:
                entries.append({"command": command, "timeout": EVENT_TIMEOUT.get(event, 20)})
            else:
                entries.append(
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": command,
                                "timeout": EVENT_TIMEOUT.get(event, 20),
                            }
                        ]
                    }
                )
            hooks[key] = entries
            added.append(event)
        # 该客户端不支持的事件（比如 WorkBuddy 没有 Stop），把之前装错的 ai-memory hook 摘掉，
        # 只摘自己写的，别动 rtk / orca 那些别人的 hook。
        wanted_keys = {_event_key(spec, event) for event in wanted}
        for key in list(hooks):
            if key in wanted_keys:
                continue
            entries = hooks.get(key)
            if not isinstance(entries, list):
                continue
            if flat:
                kept = [entry for entry in entries if not _ai_memory_hooks([entry])]
            else:
                kept = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        kept.append(entry)
                        continue
                    inner = [
                        h
                        for h in (entry.get("hooks") or [])
                        if not (
                            isinstance(h, dict)
                            and "ai-memory-brief-" in str(h.get("command") or "").lower()
                        )
                    ]
                    if inner:
                        kept.append({**entry, "hooks": inner})
                    elif entry.get("hooks") or []:
                        continue
            if kept != entries:
                if kept:
                    hooks[key] = kept
                else:
                    hooks.pop(key, None)
                added.append(f"{key}(移除)")
        if not added:
            print(f"  ok  {name}: 已是最新（{path}）")
            continue
        if dry_run:
            print(f"  +   {name}: 将新增 {', '.join(added)} -> {path}")
            continue
        _write_wrapper(name if name != "custom" else "custom")
        data["hooks"] = hooks
        if flat:
            data.setdefault("version", 1)
        if path.exists():
            backup = path.with_name(
                path.name + ".bak-ai-memoryhook-" + time.strftime("%Y%m%d-%H%M%S")
            )
            try:
                backup.write_bytes(path.read_bytes())
            except OSError:
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        changed += 1
        print(f"  +   {name}: 新增 {', '.join(added)} -> {path}")
    print(f"\n完成：{changed} 个客户端已更新" + ("（dry-run，未写盘）" if dry_run else ""))
    return EXIT_OK


# --------------------------------------------------------------------------- 自检

# 装了但不在 CLIENTS 注册表里的客户端：只提示，不假装支持。
_EXTRA_CLIENTS = {
    "windsurf": "Windsurf",
}


def _doctor_row(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def _doctor_interpreter() -> dict:
    ver = sys.version_info
    detail = f"Python {ver.major}.{ver.minor}.{ver.micro} · {sys.executable}"
    if ver < (3, 13):
        return _doctor_row(
            "interpreter", "fail", detail + "（hook 需要 3.13+，当前解释器解析不了括号异常写法）"
        )
    return _doctor_row("interpreter", "ok", detail)


def _doctor_host() -> dict:
    tag = local_host()
    if _HOST_SOURCE == "env":
        origin = "环境变量 AI_MEMORY_HOST_TAG"
    elif _HOST_SOURCE == "file":
        origin = "本机文件 ~/.ai-memory-hook/host-id"
    else:
        origin = "自动推断"
    if _HOST_WARN:
        return _doctor_row("host", "warn", f"{tag} · {origin} · {_HOST_WARN}")
    return _doctor_row("host", "ok", f"{tag} · {origin}")


def _doctor_cli() -> dict:
    path = Path(__file__).resolve()
    detail = f"{CLI_VERSION} · {path}"
    if CLI_INSTALL_PATH.is_file() and path != CLI_INSTALL_PATH.resolve():
        detail += f" · 安装副本 {CLI_INSTALL_PATH}"
    if _cli_in_git_worktree(path):
        return _doctor_row("cli", "ok", detail + " · git 工作区，跳过自动更新")
    return _doctor_row("cli", "ok", detail)


def _doctor_launcher() -> dict:
    launcher = _ai_memory_launcher()
    path = Path(launcher)
    if not path.is_absolute():
        found = shutil.which(launcher)
        path = Path(found) if found else path
    if not path.exists():
        return _doctor_row("launcher", "fail", f"找不到 ai-memory 入口：{launcher}")
    return _doctor_row("launcher", "ok", str(path))


def _doctor_config(cfg: dict) -> dict:
    if not CONFIG_PATH.is_file():
        return _doctor_row("config", "fail", f"缺少 {CONFIG_PATH}")
    parts = [f"{CONFIG_PATH}", f"url={cfg.get('url') or '（空）'}"]
    parts.append("token=已设置" if cfg.get("token") else "token=缺失")
    ca = cfg.get("ca")
    if ca and Path(str(ca)).is_file():
        parts.append("CA=存在")
    elif cfg.get("pin_sha256"):
        parts.append("pin=已设置")
    else:
        parts.append("CA/pin=都缺失")
    ok = bool(cfg.get("token")) and (
        bool(ca and Path(str(ca)).is_file()) or bool(cfg.get("pin_sha256"))
    )
    return _doctor_row("config", "ok" if ok else "warn", " · ".join(parts))


def _doctor_service(cfg: dict) -> dict:
    started = time.perf_counter()
    try:
        data, _ = _call(cfg, "memory_health", {})
    except (TransportError, ServerError, OSError) as exc:
        return _doctor_row("service", "fail", f"不可用：{str(exc)[:200]}")
    elapsed = int((time.perf_counter() - started) * 1000)
    if not isinstance(data, dict):
        return _doctor_row("service", "warn", f"返回不可解析：{str(data)[:120]}")
    detail = (
        f"{data.get('service') or 'ai-memory'} · collection={data.get('collection') or '?'} · "
        f"{elapsed}ms"
    )
    return _doctor_row("service", "ok", detail)


def _doctor_probe(client: str, wrapper: Path) -> str | None:
    """跑一次真实 SessionStart 事件，验证 wrapper → launcher → 解释器整条链。"""
    session_id = f"doctor-probe-{client}-{os.getpid()}-{time.monotonic_ns()}"
    cwd = str(Path.cwd())
    if client == "cursor":
        payload = {
            "hook_event_name": "sessionStart",
            "session_id": session_id,
            "conversation_id": session_id,
            "workspace_roots": [cwd],
            "transcript_path": None,
        }
    else:
        payload = {"hook_event_name": "SessionStart", "cwd": cwd, "session_id": session_id}
    try:
        proc = subprocess.run(
            [str(wrapper)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=12.0,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"wrapper 执行失败：{exc}"
    finally:
        try:
            _state_file(f"s:{session_id}").unlink()
        except OSError:
            pass
    if proc.returncode != 0:
        return f"wrapper 退出码 {proc.returncode}：{(proc.stderr or '').strip()[:120]}"
    out = (proc.stdout or "").strip()
    if not out:
        return None
    try:
        parsed = json.loads(out)
    except ValueError:
        return f"wrapper 输出不是 JSON：{out[:80]}"
    if not isinstance(parsed, dict):
        return "wrapper 输出不是 JSON 对象"
    return None


def _doctor_hooks() -> list[dict]:
    """逐客户端看 hook 注册、包装脚本可执行性，并跑一次 SessionStart 探针。"""
    rows: list[dict] = []
    for name, spec in CLIENTS.items():
        path = spec["config"]()
        label = f"hooks:{name}"
        if not path.parent.exists():
            continue  # 客户端没装
        if not path.is_file():
            rows.append(
                _doctor_row(label, "warn", f"已安装但无 hook 配置（{path} 不存在，可能只用 MCP）")
            )
            continue
        events = spec["events"]
        data = _load_json(path)
        present = [
            e for e in events if _has_command(_hook_entries(data, _event_key(spec, e)), "ai-memory")
        ]
        missing = [e for e in events if e not in present]
        wrapper = _wrapper_path(name)
        if not present:
            rows.append(_doctor_row(label, "warn", f"已安装但未注册 hook（{path}）"))
        elif not wrapper.is_file():
            rows.append(_doctor_row(label, "fail", f"已注册但包装脚本缺失：{wrapper}"))
        elif os.name != "nt" and not os.access(wrapper, os.X_OK):
            rows.append(_doctor_row(label, "fail", f"包装脚本不可执行：{wrapper}"))
        elif missing:
            rows.append(
                _doctor_row(
                    label,
                    "warn",
                    f"{len(present)}/{len(events)} 事件已注册，缺 {', '.join(missing)}",
                )
            )
        else:
            probe_error = _doctor_probe(name, wrapper)
            if probe_error:
                rows.append(_doctor_row(label, "fail", f"已注册但事件跑不通：{probe_error}"))
            else:
                rows.append(
                    _doctor_row(label, "ok", f"{len(present)}/{len(events)} 事件已注册，探针通过")
                )
    for dirname, label in _EXTRA_CLIENTS.items():
        if (HOME / f".{dirname}").exists():
            rows.append(
                _doctor_row(f"hooks:{dirname}", "warn", f"{label} 已安装但未接入（无 hook 注册）")
            )
    return rows


def render_doctor(data: dict, elapsed: float = 0.0) -> str:
    if not isinstance(data, dict):
        return str(data)
    icons = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}
    lines = ["ai-memory doctor"]
    for row in data.get("checks") or []:
        status = str(row.get("status") or "warn")
        lines.append(
            f"[{icons.get(status, status):4}] {str(row.get('name') or '-'):<16} {row.get('detail')}"
        )
    warns = sum(1 for row in data.get("checks") or [] if row.get("status") == "warn")
    if data.get("ok"):
        summary = f"无阻塞问题（{warns} 条警告）" if warns else "全部正常"
    else:
        summary = "存在需要处理的问题"
    lines.append(f"\n{summary}")
    return "\n".join(lines)


def cmd_doctor(as_json: bool = False) -> int:
    started = time.perf_counter()
    checks = [_doctor_interpreter(), _doctor_cli(), _doctor_launcher(), _doctor_host()]
    try:
        cfg = load_config()
    except TransportError as exc:
        checks.append(_doctor_row("config", "fail", str(exc)))
    else:
        config_row = _doctor_config(cfg)
        checks.append(config_row)
        if config_row["status"] != "fail":
            checks.append(_doctor_service(cfg))
    checks.extend(_doctor_hooks())
    ok = not any(row["status"] == "fail" for row in checks)
    data = {
        "ok": ok,
        "checks": checks,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
    print(dump(data) if as_json else render_doctor(data))
    return EXIT_OK if ok else 1


# --------------------------------------------------------------------------- 子命令


def _emit(data: object, as_json: bool, renderer=None, elapsed: float = 0.0, *args) -> None:
    if as_json or renderer is None:
        print(dump(data))
    else:
        print(renderer(data, elapsed, *args))


def _call(cfg: dict, tool: str, arguments: dict) -> tuple[object, float]:
    cli = Client(cfg)
    try:
        return cli.call(tool, arguments)
    finally:
        cli.close()


def _require_ok(data: object) -> dict:
    if not isinstance(data, dict) or data.get("ok") is False:
        detail = data.get("error") if isinstance(data, dict) else data
        raise ServerError(str(detail or "服务端拒绝")[:240])
    return data


def _archive_text(path: str | None) -> str:
    if not path:
        return sys.stdin.read()[-20000:]
    file = Path(path)
    if not file.is_file():
        raise ServerError(f"找不到文件 {path}")
    if file.suffix.lower() == ".jsonl":
        return _transcript_tail(str(file), 20000)
    return file.read_text(encoding="utf-8", errors="replace")[-20000:]


def _print_review_rows(records: list) -> None:
    if not records:
        print("没有记录。")
        return
    for row in records:
        if not isinstance(row, dict):
            continue
        print(
            f"{row.get('memory_id')}  {row.get('status')}  {row.get('tool') or '-'}  "
            f"{row.get('project') or 'global'}"
        )
        print(f"  {row.get('excerpt') or '—'}")


def _print_history(data: dict) -> None:
    versions = data.get("versions") or []
    active = data.get("active_id")
    if not versions:
        print("没有版本链。")
        return
    for version in versions:
        if not isinstance(version, dict):
            continue
        ended = version.get("invalid_at") or version.get("valid_to") or ""
        mark = "当前" if version.get("id") == active else ("失效 " + str(ended) if ended else "旧")
        text = str(version.get("memory") or "")
        flat = " ".join(text.split())
        print(f"{version.get('id')}  {mark}  {_short_date(version.get('created_at'))}")
        print(f"  {flat[:240]}")


def _print_decide(data: dict) -> None:
    if "results" in data:
        print(
            f"成功 {data.get('succeeded', 0)}  跳过 {data.get('skipped', 0)}  "
            f"失败 {data.get('failed', 0)}"
        )
        for item in data.get("results") or []:
            if isinstance(item, dict) and not item.get("ok"):
                print(f"  {item.get('memory_id')}  {item.get('error')}")
        return
    print(f"{data.get('memory_id')}  {data.get('status')}")


def _review_tui(cfg: dict) -> int:
    """Line-oriented review. Batch accept is the whole current page."""
    if not sys.stdin.isatty():
        raise ServerError("review 不带子命令时要在终端里逐条看。管道请用 review list / approve。")
    while True:
        data, _elapsed = _call(cfg, "memory_review_list", {"status": "pending", "limit": 20})
        rows = [row for row in (_require_ok(data).get("records") or []) if isinstance(row, dict)]
        if not rows:
            print("没有待审。")
            return EXIT_OK
        _print_review_rows(rows)
        try:
            choice = input(
                "a 序号采纳 / r 序号拒绝 / d 序号看版本 / e 序号 改正文 / A 本页全采纳 / q 退出: "
            )
        except EOFError:
            print()
            return EXIT_OK
        word = choice.strip()
        if not word or word == "q":
            return EXIT_OK
        if word == "A":
            ids = [str(row.get("memory_id")) for row in rows if row.get("memory_id")]
            decided, _elapsed = _call(
                cfg, "memory_review_decide", {"memory_ids": ids, "decision": "accept"}
            )
            _print_decide(_require_ok(decided))
            continue
        parts = word.split()
        verb = parts[0]
        if verb not in {"a", "r", "d", "e"} or len(parts) < 2 or not parts[1].isdigit():
            print("看不懂。示例：a 1    r 2    d 1    e 1 修正后的原文    A    q")
            continue
        index = int(parts[1]) - 1
        if index < 0 or index >= len(rows):
            print("序号超出本页。")
            continue
        memory_id = str(rows[index].get("memory_id") or "")
        if verb == "d":
            history, _elapsed = _call(cfg, "memory_history", {"memory_id": memory_id})
            _print_history(_require_ok(history))
            continue
        if verb == "e":
            text = " ".join(parts[2:]).strip()
            if not text:
                print("e 后面要写新正文。")
                continue
            updated, _elapsed = _call(cfg, "memory_update", {"memory_id": memory_id, "text": text})
            _require_ok(updated)
            print(f"已改 {memory_id}")
            continue
        decision = "accept" if verb == "a" else "reject"
        decided, _elapsed = _call(
            cfg,
            "memory_review_decide",
            {"memory_id": memory_id, "decision": decision},
        )
        _print_decide(_require_ok(decided))


def _cli_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _cli_version_of(text: str) -> str:
    match = CLI_VERSION_LINE.search(text)
    version = match.group(1).strip() if match else ""
    if not CLI_VERSION_RE.fullmatch(version):
        raise ServerError(f"非法 CLI 版本：{version or '（空）'}")
    return version


def _cli_version_tuple(version: str) -> tuple[int, ...]:
    if not CLI_VERSION_RE.fullmatch(version):
        raise ServerError(f"非法 CLI 版本：{version or '（空）'}")
    return tuple(int(part) for part in version.split("."))


def _cli_in_git_worktree(path: Path | None = None) -> bool:
    current = (path or Path(__file__)).resolve()
    for parent in (current, *current.parents):
        if (parent / ".git").exists():
            return True
    return False


def _cli_state() -> dict:
    try:
        data = json.loads(CLI_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_cli_state(**fields: object) -> None:
    state = _cli_state()
    state.update(fields)
    CLI_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CLI_STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, CLI_STATE_PATH)


def _local_cli_dirty() -> bool:
    if not CLI_INSTALL_PATH.is_file():
        return False
    recorded = str(_cli_state().get("sha256") or "")
    if not recorded:
        return False
    return _cli_sha256(CLI_INSTALL_PATH) != recorded


def _replace_cli_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(source.read_bytes())
    try:
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _backup_installed_cli() -> None:
    if not CLI_INSTALL_PATH.is_file():
        return
    CLI_BACKUP_PATH.write_bytes(CLI_INSTALL_PATH.read_bytes())


def _apply_pending_cli_update() -> None:
    if not CLI_PENDING_PATH.is_file():
        return
    try:
        text = CLI_PENDING_PATH.read_text(encoding="utf-8")
        version = _cli_version_of(text)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        expected = str(_cli_state().get("pending_sha256") or "")
        if expected and digest != expected:
            CLI_PENDING_PATH.unlink()
            return
        _backup_installed_cli()
        os.replace(CLI_PENDING_PATH, CLI_INSTALL_PATH)
        _write_cli_state(sha256=digest, version=version, pending_sha256="")
    except (OSError, ServerError, UnicodeError):
        return


def _install_cli_shim(dry_run: bool = False) -> str:
    name = "ai-memory.cmd" if os.name == "nt" else "ai-memory"
    shim = HOME / "bin" / name
    if shim.exists():
        return f"保留已有入口 {shim}"
    if dry_run:
        return f"将写入入口 {shim}"
    shim.parent.mkdir(parents=True, exist_ok=True)
    target = str(CLI_INSTALL_PATH)
    if os.name == "nt":
        body = (
            "@echo off\r\n"
            "setlocal\r\n"
            'if defined AI_MEMORY_PY (set "PY=%AI_MEMORY_PY%") else (set "PY=python")\r\n'
            f'"%PY%" -S -X utf8 "{target}" %*\r\n'
        )
        shim.write_text(body, encoding="utf-8", newline="")
    else:
        body = (
            "#!/bin/sh\n"
            'if [ -n "${AI_MEMORY_PY:-}" ]; then PY=$AI_MEMORY_PY\n'
            "elif command -v python3 >/dev/null 2>&1; then PY=python3\n"
            "else PY=python\n"
            "fi\n"
            f'exec "$PY" -S -X utf8 "{target}" "$@"\n'
        )
        shim.write_text(body, encoding="utf-8")
        shim.chmod(0o755)
    return f"已写入入口 {shim}"


def cmd_install_cli(dry_run: bool = False, force: bool = False) -> int:
    source = Path(__file__).resolve()
    if not source.is_file():
        raise ServerError(f"找不到当前 CLI：{source}")
    if CLI_INSTALL_PATH.exists() and not force and source != CLI_INSTALL_PATH.resolve():
        action = f"保留已安装 {CLI_INSTALL_PATH}"
    elif dry_run:
        action = f"将安装 {source} -> {CLI_INSTALL_PATH}"
    else:
        CLI_INSTALL_PATH.parent.mkdir(parents=True, exist_ok=True)
        if source != CLI_INSTALL_PATH.resolve():
            if CLI_INSTALL_PATH.exists():
                _backup_installed_cli()
            _replace_cli_file(source, CLI_INSTALL_PATH)
        digest = _cli_sha256(CLI_INSTALL_PATH)
        version = _cli_version_of(CLI_INSTALL_PATH.read_text(encoding="utf-8"))
        _write_cli_state(sha256=digest, version=version)
        action = f"已安装 {CLI_INSTALL_PATH}"
    shim_note = _install_cli_shim(dry_run=dry_run)
    print(action)
    print(shim_note)
    print("未改 config.json 与 CA 证书")
    return EXIT_OK


def _bootstrap_meta(cfg: dict, include_body: bool = False) -> dict:
    update_cfg = dict(cfg)
    update_cfg["timeout"] = min(float(cfg.get("timeout") or CLI_UPDATE_TIMEOUT), CLI_UPDATE_TIMEOUT)
    data, _elapsed = _call(update_cfg, "memory_cli_bootstrap", {"include_body": include_body})
    payload = _require_ok(data)
    version = str(payload.get("version") or "")
    digest = str(payload.get("sha256") or "").lower()
    _cli_version_tuple(version)
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ServerError("服务端返回的 SHA-256 无效")
    if include_body:
        body = payload.get("body")
        if not isinstance(body, str) or not body.strip():
            raise ServerError("服务端返回的 CLI 正文为空")
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != digest:
            raise ServerError("服务端 CLI 正文与 SHA-256 不匹配")
        if _cli_version_of(body) != version:
            raise ServerError("服务端 CLI 正文与版本号不匹配")
    return payload


def _write_updated_cli(body: str, digest: str, version: str, *, pending: bool) -> None:
    CLI_INSTALL_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CLI_PENDING_PATH if pending else CLI_INSTALL_PATH.with_name("ai-memory.py.tmp")
    tmp.write_text(body, encoding="utf-8", newline="\n")
    written = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if written != digest:
        tmp.unlink(missing_ok=True)
        raise ServerError("写入后的 CLI 与 SHA-256 不匹配")
    if pending:
        _write_cli_state(pending_sha256=digest, pending_version=version)
        return
    _backup_installed_cli()
    try:
        os.replace(tmp, CLI_INSTALL_PATH)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ServerError(f"无法替换 CLI：{exc}。请关闭占用进程后重试，或以管理员身份运行") from exc
    _write_cli_state(sha256=digest, version=version, pending_sha256="")


def cmd_self_update(dry_run: bool = False, force: bool = False) -> int:
    cfg = load_config()
    local_version = CLI_VERSION
    if CLI_INSTALL_PATH.is_file():
        local_version = _cli_version_of(CLI_INSTALL_PATH.read_text(encoding="utf-8"))
    meta = _bootstrap_meta(cfg, include_body=False)
    remote_version = str(meta["version"])
    remote_cmp = (_cli_version_tuple(remote_version) > _cli_version_tuple(local_version)) - (
        _cli_version_tuple(remote_version) < _cli_version_tuple(local_version)
    )
    dirty = _local_cli_dirty()
    need = remote_cmp > 0 or (force and (dirty or remote_cmp < 0))
    print(f"当前版本 {local_version}")
    print(f"远端版本 {remote_version}")
    if dirty and not force:
        print("本地 CLI 已被修改，需要 --force 才覆盖")
        return EXIT_USAGE
    if remote_cmp < 0 and not force:
        print("远端版本更低，需要 --force 才降级")
        return EXIT_OK
    if not need:
        print("无需更新")
        return EXIT_OK
    if dry_run:
        print("需要更新（dry-run，未写盘）")
        return EXIT_OK
    payload = _bootstrap_meta(cfg, include_body=True)
    _write_updated_cli(
        str(payload["body"]),
        str(payload["sha256"]).lower(),
        remote_version,
        pending=False,
    )
    print(f"已更新到 {remote_version}")
    return EXIT_OK


def _maybe_auto_update(cmd: str) -> None:
    if cmd in {"hook", "session-start", "self-update", "install-cli"}:
        return
    if _cli_in_git_worktree():
        return
    try:
        cfg = load_config()
    except TransportError:
        return
    if not cfg.get("auto_update"):
        return
    if not cfg.get("url") or not cfg.get("token"):
        return
    if not CLI_INSTALL_PATH.is_file():
        return
    last = float(_cli_state().get("checked_at") or 0)
    if last and (time.time() - last) < CLI_UPDATE_INTERVAL:
        return
    try:
        _write_cli_state(checked_at=time.time())
        local_version = CLI_VERSION
        if CLI_INSTALL_PATH.is_file():
            local_version = _cli_version_of(CLI_INSTALL_PATH.read_text(encoding="utf-8"))
        meta = _bootstrap_meta(cfg, include_body=False)
        remote_version = str(meta["version"])
        if _cli_version_tuple(remote_version) <= _cli_version_tuple(local_version):
            return
        if _local_cli_dirty():
            return
        payload = _bootstrap_meta(cfg, include_body=True)
        _write_updated_cli(
            str(payload["body"]),
            str(payload["sha256"]).lower(),
            remote_version,
            pending=os.name == "nt",
        )
    except (TransportError, ServerError, OSError, ValueError):
        return


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ai-memory",
        description="ai-memory 记忆库 CLI（薄客户端，走 MCP over HTTPS）",
        epilog="需要完整 JSON 时任何子命令都加 --json；其余未封装的工具用 ai-memory call <tool>。",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("brief", help="会话快照：核心槽 + 近期高价值记忆")
    b.add_argument("--project", help="git/SVN 地址或稳定 slug；留空=全局")
    b.add_argument("--limit", type=int, default=6)
    b.add_argument("--offset", type=int, default=0)
    b.add_argument("--json", action="store_true")

    s = sub.add_parser("search", help="语义+关键词混合检索")
    s.add_argument("query", nargs="+")
    s.add_argument("--project")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--as-of", dest="as_of", help="读某个时间点有效的记忆，YYYY-MM-DD")
    s.add_argument("--category", help="fact / gotcha / preference / workflow …")
    s.add_argument("--tag", action="append", default=[], help="按标签过滤，可重复；全部命中才返回")
    s.add_argument("--mode", help="hybrid（默认）/ keyword / vector")
    s.add_argument("--include-private", action="store_true")
    s.add_argument("--include-global", action="store_true", help="带 project 时也捎上全局条目")
    s.add_argument("--json", action="store_true")

    a = sub.add_parser("add", help="原样写入一条记忆")
    a.add_argument("text", nargs="+")
    a.add_argument("--project")
    a.add_argument("--category", help="fact / gotcha / preference / workflow；编号步骤写 workflow")
    a.add_argument("--secret-ref", dest="secret_ref", help="凭证位置，不是值")
    a.add_argument("--supersedes", help="被取代的旧 id（本次只写一条）")
    a.add_argument("--valid-from", dest="valid_from", help="YYYY-MM-DD")
    a.add_argument("--sensitivity", choices=["private", "normal"])
    a.add_argument("--tag", action="append", default=[], help="给这条记忆打标签，可重复")
    a.add_argument("--source", default="cli")
    a.add_argument("--json", action="store_true")

    u = sub.add_parser("update", help="改一条记忆的正文（可补 secret_ref）")
    u.add_argument("memory_id")
    u.add_argument("text", nargs="+")
    u.add_argument("--secret-ref", dest="secret_ref")
    u.add_argument("--tag", action="append", default=[], help="替换标签，可重复")
    u.add_argument("--clear-tags", action="store_true", help="清空标签")
    u.add_argument("--json", action="store_true")

    g = sub.add_parser("get", help="按 id 取一条")
    g.add_argument("memory_id")
    g.add_argument("--json", action="store_true")

    h = sub.add_parser("health", help="服务健康检查")
    h.add_argument("--json", action="store_true")

    pin = sub.add_parser("pin", help="核心槽（who / where / task）读写")
    pin.add_argument("action", choices=["get", "set"])
    pin.add_argument("slot", nargs="?", help="who / where / task；get 时省略=三个都看")
    pin.add_argument("text", nargs="*", help="set 时的正文；传空串=清空该槽")
    pin.add_argument("--project")
    pin.add_argument("--json", action="store_true")

    c = sub.add_parser("call", help="直接调任意 MCP 工具（后门）")
    c.add_argument("tool")
    c.add_argument("--args", default="{}", help="JSON，或 @file")
    c.add_argument("--json", action="store_true")

    ar = sub.add_parser("archive", help="压缩或退出前把一段对话抽成暂存事实，等审核")
    ar.add_argument("--file", help="纯文本或 .jsonl transcript；省略则读 stdin")
    ar.add_argument("--project")
    ar.add_argument("--json", action="store_true")

    sub.add_parser("outbox-flush", help="重放本机 outbox 里未送到的 memory_absorb")

    rv = sub.add_parser("review", help="审核暂存记忆；不带子命令时在终端里逐条看")
    review = rv.add_subparsers(dest="review_cmd")
    rl = review.add_parser("list", help="列出待审，带短摘录")
    rl.add_argument("--status", default="pending", help="pending / accepted / rejected")
    rl.add_argument("--project")
    rl.add_argument("--limit", type=int, default=20)
    rl.add_argument("--json", action="store_true")
    rd = review.add_parser("diff", help="看一条的版本链")
    rd.add_argument("memory_id")
    rd.add_argument("--json", action="store_true")
    ra = review.add_parser("approve", help="采纳一条或多条，清掉 staging")
    ra.add_argument("memory_ids", nargs="+")
    ra.add_argument("--dry-run", action="store_true", help="只列出将处理的条目，不改状态")
    ra.add_argument("--json", action="store_true")
    rr = review.add_parser("reject", help="拒绝一条或多条，保留原文")
    rr.add_argument("memory_ids", nargs="+")
    rr.add_argument("--dry-run", action="store_true", help="只列出将处理的条目，不改状态")
    rr.add_argument("--json", action="store_true")
    re_ = review.add_parser("edit", help="改正文后再决定是否采纳")
    re_.add_argument("memory_id")
    re_.add_argument("text", nargs="+")
    re_.add_argument("--json", action="store_true")

    hk = sub.add_parser("hook", help="hook 总入口：从 stdin 读 payload，按 hook_event_name 分流")
    hk.add_argument("client", nargs="?", default="unknown", help="客户端名：" + " / ".join(CLIENTS))
    hk.add_argument("--event", help="强制指定事件，忽略 payload 里的 hook_event_name")

    ih = sub.add_parser("install-hooks", help="把 SessionStart/Stop hook 装到本机所有客户端")
    ih.add_argument("clients", nargs="*", help="只装这些客户端，默认全部：" + " / ".join(CLIENTS))
    ih.add_argument("--config", help="额外挂一个未登记客户端的配置文件路径")
    ih.add_argument("--events", help="只装这些事件，逗号分隔，默认 SessionStart,Stop")
    ih.add_argument("--dry-run", action="store_true", help="只看会改什么，不写盘")

    ic = sub.add_parser("install-cli", help="把当前 CLI 装到 ~/.ai-memory-hook/ai-memory.py")
    ic.add_argument("--dry-run", action="store_true", help="只看会改什么，不写盘")
    ic.add_argument("--force", action="store_true", help="覆盖已安装的 CLI，并先备份")

    su = sub.add_parser("self-update", help="手动检查并更新已安装的 CLI")
    su.add_argument("--dry-run", action="store_true", help="只显示版本，不改本地文件")
    su.add_argument("--force", action="store_true", help="覆盖本地改动，或降到更低版本")

    d = sub.add_parser("doctor", help="本机自检：解释器、配置、服务连通与各客户端 hook")
    d.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    _apply_pending_cli_update()

    if args.cmd in {"hook", "session-start"}:
        try:
            return cmd_hook(args.client[:24], getattr(args, "event", None))
        except Exception as exc:  # noqa: BLE001 —— hook 绝不能弄坏客户端
            _log(getattr(args, "client", "unknown"), f"fail {exc}")
            return EXIT_OK

    if args.cmd == "doctor":
        _maybe_auto_update(args.cmd)
        return cmd_doctor(args.json)

    if args.cmd == "install-cli":
        try:
            return cmd_install_cli(args.dry_run, args.force)
        except (ServerError, OSError) as exc:
            print(f"ai-memory: install-cli 失败 {exc}", file=sys.stderr)
            return EXIT_USAGE

    if args.cmd == "install-hooks":
        _maybe_auto_update(args.cmd)
        events = None
        if args.events:
            events = tuple(e.strip() for e in args.events.split(",") if e.strip())
        try:
            return cmd_install_hooks(args.clients, args.dry_run, args.config, events)
        except Exception as exc:  # noqa: BLE001
            print(f"ai-memory: install-hooks 失败 {exc}", file=sys.stderr)
            return EXIT_USAGE

    if args.cmd == "outbox-flush":
        try:
            _flush_outbox_standalone("cli", time.perf_counter() + 30.0)
        except Exception as exc:  # noqa: BLE001 —— 定时任务失败也保持 0，避免 cron 重试风暴
            _log("cli", f"outbox hold ({exc})")
        _maybe_auto_update(args.cmd)
        return EXIT_OK

    try:
        cfg = load_config()
        _maybe_auto_update(args.cmd)
        if args.cmd == "self-update":
            return cmd_self_update(args.dry_run, args.force)
        if args.cmd == "health":
            data, el = _call(cfg, "memory_health", {})
            _emit(data, args.json, render_health, el)
        elif args.cmd == "brief":
            body = {"limit": args.limit, "offset": args.offset}
            if args.project:
                body["project"] = args.project
            data, el = _call(cfg, "memory_brief", body)
            _emit(data, args.json, render_brief, el, args.project)
        elif args.cmd == "search":
            body = {"query": " ".join(args.query), "limit": args.limit}
            if args.project:
                body["project"] = args.project
            for key in ("as_of", "category", "mode"):
                if getattr(args, key, None):
                    body[key] = getattr(args, key)
            if args.include_private:
                body["include_private"] = True
            if args.include_global:
                body["include_global"] = True
            if args.tag:
                body["tags"] = args.tag
            data, el = _call(cfg, "memory_search", body)
            _emit(data, args.json, render_search, el)
        elif args.cmd == "add":
            source = args.source or "cli"
            if "host:" not in source:
                source = f"host:{local_host()};{source}"
            body = {"text": " ".join(args.text), "source": source}
            for key in ("project", "category", "secret_ref", "supersedes"):
                if getattr(args, key, None):
                    body[key] = getattr(args, key)
            if args.valid_from:
                body["valid_from"] = args.valid_from
            if args.sensitivity:
                body["sensitivity"] = args.sensitivity
            if args.tag:
                body["tags"] = args.tag
            data, el = _call(cfg, "memory_add", body)
            _emit(data, args.json, render_write, el)
        elif args.cmd == "update":
            body = {"memory_id": args.memory_id, "text": " ".join(args.text)}
            if args.secret_ref:
                body["secret_ref"] = args.secret_ref
            if args.clear_tags:
                body["tags"] = []
            elif args.tag:
                body["tags"] = args.tag
            data, el = _call(cfg, "memory_update", body)
            _emit(data, args.json, render_write, el)
        elif args.cmd == "get":
            data, el = _call(cfg, "memory_get", {"memory_id": args.memory_id})
            rec = data.get("memory") if isinstance(data, dict) else None
            if args.json:
                print(dump(data))
            elif isinstance(rec, dict):
                flag = "" if data.get("active") else "  (已作废)"
                print(
                    f"{rec.get('id')}  [{rec.get('category') or rec.get('kind') or 'fact'}]  "
                    f"{rec.get('project') or 'global'}  {_short_date(rec.get('created_at'))}{flag}"
                )
                print(rec.get("memory") or rec.get("text") or "")
            elif isinstance(data, dict) and data.get("found") is False:
                print(f"没找到 {args.memory_id}")
            else:
                print(data)
        elif args.cmd == "pin":
            body = {"project": args.project} if args.project else {}
            if args.action == "get":
                data, el = _call(cfg, "memory_core_get", body)
                if args.json:
                    print(dump(data))
                else:
                    slots = (data or {}).get("slots") or {}
                    if args.slot:
                        entry = slots.get(args.slot)
                        print(
                            f"({args.slot}) "
                            + (_clip(entry.get("memory"), 2000) if entry else "（空）")
                        )
                    else:
                        for name in ("who", "where", "task"):
                            entry = slots.get(name)
                            print(
                                f"({name}) "
                                + (_clip(entry.get("memory"), 2000) if entry else "（空）")
                            )
            else:
                if not args.slot:
                    raise ServerError("pin set 需要 slot：who / where / task")
                data, el = _call(
                    cfg, "memory_core_set", {**body, "slot": args.slot, "text": " ".join(args.text)}
                )
                if args.json:
                    print(dump(data))
                else:
                    print(f"ok  slot={args.slot}  ({el:.0f}ms)")
        elif args.cmd == "archive":
            text = _archive_text(args.file)
            if len(text.strip()) < 120:
                print("跳过：正文不足 120 字，没有调用模型。")
                return EXIT_OK
            cfg = dict(cfg)
            cfg["timeout"] = max(float(cfg.get("timeout") or 0), 25.0)
            body = {
                "transcript": text,
                "source": f"host:{local_host()};cli:precompact",
                "provenance_writer": "hook",
            }
            if args.project:
                body["project"] = args.project
            data, elapsed = _call(cfg, "memory_absorb", body)
            payload = _require_ok(data)
            if args.json:
                print(dump(payload))
            else:
                print(f"{_absorb_log_fields(payload)} ({elapsed:.0f}ms)")
        elif args.cmd == "review":
            action = args.review_cmd
            if not action:
                return _review_tui(cfg)
            if action == "list":
                body = {"status": args.status, "limit": args.limit}
                if args.project:
                    body["project"] = args.project
                data, _elapsed = _call(cfg, "memory_review_list", body)
                payload = _require_ok(data)
                if args.json:
                    print(dump(payload))
                else:
                    _print_review_rows(payload.get("records") or [])
            elif action == "diff":
                data, _elapsed = _call(cfg, "memory_history", {"memory_id": args.memory_id})
                payload = _require_ok(data)
                if args.json:
                    print(dump(payload))
                else:
                    _print_history(payload)
            elif action in {"approve", "reject"}:
                decision = "accept" if action == "approve" else "reject"
                body = {"memory_ids": args.memory_ids, "decision": decision}
                if getattr(args, "dry_run", False):
                    body["dry_run"] = True
                data, _elapsed = _call(cfg, "memory_review_decide", body)
                payload = _require_ok(data)
                if args.json:
                    print(dump(payload))
                else:
                    _print_decide(payload)
            elif action == "edit":
                data, elapsed = _call(
                    cfg,
                    "memory_update",
                    {"memory_id": args.memory_id, "text": " ".join(args.text)},
                )
                _require_ok(data)
                if args.json:
                    print(dump(data))
                else:
                    print(f"已改 {args.memory_id}  ({elapsed:.0f}ms)")
            else:
                raise ServerError(f"未知审核子命令 {action}")
        elif args.cmd == "call":
            raw = args.args
            if raw.startswith("@"):
                try:
                    raw = Path(raw[1:]).read_text(encoding="utf-8")
                except OSError as exc:
                    raise ServerError(f"--args 文件读取失败：{exc}") from exc
            try:
                arguments = json.loads(raw or "{}")
            except ValueError as exc:
                raise ServerError(f"--args 不是合法 JSON：{exc}") from exc
            if not isinstance(arguments, dict):
                raise ServerError("--args 必须是 JSON 对象")
            data, el = _call(cfg, args.tool, arguments)
            print(dump(data))
        else:  # pragma: no cover
            raise ServerError(f"未知子命令 {args.cmd}")
        return EXIT_OK
    except ServerError as exc:
        print(f"ai-memory: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except TransportError as exc:
        print(f"ai-memory: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT


if __name__ == "__main__":
    sys.exit(main())
