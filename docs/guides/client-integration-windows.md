# 客户端集成（Windows）

多个 AI coding 客户端共用同一套长期记忆。本文说明 Windows 工作站的通道分工、配置、安装、验证与排障；Linux 见 [Linux 集成方案](client-integration-linux.md)。

服务端地址示例：`https://<memory-host>:8765/mcp`。

## 为什么不是只挂一次 MCP

1. **工具 schema 太贵**：49 个工具约 40 KB（≈10k tokens），每个会话都要加载。
2. **客户端要人工授权**：部分客户端需要点“信任”或审阅 hook，忘了就静默失效。
3. **没人主动调用**：MCP 只提供工具，调不调靠模型自觉。

因此方案是**四条通道各管一段**。

## 四条通道

| 通道 | 触发时机 | 内容 | 开销 | 依赖 |
|---|---|---|---|---|
| MCP `initialize.instructions` | 每次建立 MCP 连接 | playbook + core 三槽（who / where / task） | 约 2.5 KB，一次 | 客户端支持 MCP |
| `SessionStart` hook | 每个新会话 | 只注入 core 三槽 | 约 0.7 KB，一次 | 客户端支持 hook 且已注册 |
| `UserPromptSubmit` hook | 每次用户提交（Claude Code / CodeBuddy / Codex / Qoder 默认注册） | `memory_search` 命中前 5 条，并保守写入显式偏好/决策 | 每次一次检索 | 客户端支持 hook 且允许在提交时注入上下文 |
| `Stop` / `SessionEnd` hook | 会话结束 | 把对话尾部交给模型抽事实入库 | 3–6 s，后台 | 同上，且客户端提供 transcript |

**instructions 兜底通道**：MCP 协议标准字段，客户端 `initialize` 时注入 system prompt。服务端把它拆成 `_BASE_INSTRUCTIONS`（静态 playbook）+ `_core_block()`（动态 core），连接后拼装并定时刷新。这是唯一零配置通道，hook 全挂时仍可用。

**SessionStart 只给三槽**：早期版本注入 12 条 `memory_brief`（约 1800 字符），但会话开始时不知道用户要做什么，大部分无关。现在只取 `memory_core_get` 的 who / where / task 三槽（约 700 字符），按 `session_id` 24 小时去重（state 在 `~/.ai-memory-hook/state`）。

**UserPromptSubmit 按提问召回**：取 `prompt` 前 500 字做混合检索，只注入分数不低于 0.35 的前 5 条；同一 prompt 90 秒内重复提交会跳过，检索失败或没有命中就不输出。Claude Code / CodeBuddy / Codex / Qoder 默认注册，Grok 不注册。

**Stop / SessionEnd 写入侧**：从 payload 取 transcript 路径（兼容 10 个字段名），读文件尾部 512 KB，拼成 `role: text`，截到 12000 字符后发给 `memory_absorb`；服务端让模型抽 3–6 条跨会话事实，以 `kind=fact` 入库，原始 transcript 不落库。开启 `absorb_global` 后会再发一次不带 project 的 `memory_absorb`，把同一段对话抽出的稳定事实同时写进 global scope。正文不足 120 字符、无 transcript，或同一 session 的 transcript 尾部和上次成功入队时相同，就静默跳过；尾部变了再抽。异常一律吞掉，不阻断客户端退出。成功日志带 `queued=`。

## 客户端与事件

| 客户端 | hooks 配置 | 事件 | 备注 |
|---|---|---|---|
| Claude Code | `~/.claude/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` | 保留原有其他 hook |
| CodeBuddy CLI | `~/.codebuddy/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` | |
| WorkBuddy | `%WORKBUDDY_DATA%/settings.json`（默认 `C:\WorkBuddyData\.workbuddy`） | `SessionStart`、`SessionEnd` | 没有 `Stop` 事件，收尾叫 `SessionEnd` |
| Codex CLI | `~/.codex/hooks.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` | 首次需在客户端里信任 hook |
| Trae CN | `~/.trae/hooks.json` | `SessionStart`、`Stop` | |
| Grok | `~/.grok/hooks/ai-memory.json` | `SessionStart`、`Stop`、`PreCompact` | `SessionStart` 输出顶层 `systemMessage`；`UserPromptSubmit` 不注册（stdout 会被丢弃） |
| Cursor | `~/.cursor/hooks.json` | `sessionStart`、`stop`、`preCompact` | 扁平 `{command}` 条目；`sessionStart` 输出顶层 `additional_context` |
| Qoder | `~/.qoder/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` | hooks 结构与 Claude 一致 |

包装脚本统一在 `~/.ai-memory-hook/ai-memory-brief-<client>.cmd`；仓库副本在 `cli/windows/hooks/`（模板）和 `cli/windows/hooks/installed/`（示例）。正式客户端的入口是 `%USERPROFILE%\bin\ai-memory.cmd`，执行 `%USERPROFILE%\.ai-memory-hook\ai-memory.py`。PATH 里的 `ai-memory.cmd` 也应执行同一份安装副本。仓库里的 `cli/windows/ai-memory.cmd` 从自身位置找 `cli/ai-memory.py`，只供开发使用。超时配置：

```python
EVENT_TIMEOUT = {
    "SessionStart": 20,
    "UserPromptSubmit": 15,
    "Stop": 30,
    "SessionEnd": 30,
    "PreCompact": 30,
}
```

`Stop` 路径内部的 HTTP 超时单独抬到 25 秒（`cfg["timeout"] = max(cfg.timeout, 25.0)`），因为普通查询的 8 秒不够等模型抽事实。

## 连接层

所有客户端共用 `~/.ai-memory-hook/config.json`：

```json
{
  "url": "https://<memory-host>:8765/mcp",
  "token": "<AI_MEMORY_ACCESS_TOKEN>",
  "ca": "C:\\path\\to\\ai-memory-ca.crt",
  "pin_sha256": "<叶证书 SHA-256，无冒号大写>",
  "timeout": 8,
  "absorb_global": true
}
```

优先级：环境变量 `AI_MEMORY_MCP_URL` / `AI_MEMORY_TOKEN` / `AI_MEMORY_CA` / `AI_MEMORY_PIN` / `AI_MEMORY_TIMEOUT` / `AI_MEMORY_ABSORB_GLOBAL` > 配置文件 > 内置默认。

`absorb_global` 默认 false。设为 true 且当前目录解析出 project 时，收尾抽取会同时写项目 scope 和 global scope；失败按 scope 分别进 outbox。没有 project 时只写 global，不受该开关影响。环境变量 `AI_MEMORY_ABSORB_GLOBAL` 可覆盖配置文件。

## 机器 ID

未设置时，客户端仍按系统与主机名推断 `ws-…`。稳定标识用 `AI_MEMORY_HOST_TAG`。

格式：`<类别前缀>-<标准小写 UUID>`。Windows 实体机用 `win-`，Windows 虚拟机用 `vm-win-`。一台机器一个 UUID，重装后继续用同一个。同一台电脑上的 Windows 与 WSL 各自独立，不要共用。

原生 Windows 只用 PowerShell 脚本，不要跑 `scripts/ensure-host-tag.sh`。后者是 bash 脚本，依赖 `/proc`、`hostname -s`、`~/.profile` 和 `environment.d`，在 Windows 命令行里不能用。

在仓库根目录执行：

```powershell
powershell -File scripts/ensure-host-tag.ps1
```

若执行策略拦截，改用：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/ensure-host-tag.ps1
```

脚本会：已有合法 ID 就复用；没有则对已确认机器写入映射表里的 ID，未知机器再生成新 UUID。随后写入 `%USERPROFILE%\.ai-memory-hook\host-id`，并设置用户级环境变量。客户端优先读环境变量，没有时读 `host-id` 文件。新开的终端和 IDE 才会继承用户环境变量。用 `ai-memory doctor` 看 `host` 行。同一台电脑上的 WSL 要另开 Linux 终端跑 `bash scripts/ensure-host-tag.sh`，见 [Linux 集成方案](client-integration-linux.md)。

TLS 分两层：

- 有 `ca` 文件 → 严格链校验（含 SAN 主机名）。
- 没有 CA → 必须提供叶证书 `pin_sha256`。指纹为空或不匹配都直接断开。

CLI 正常调用 MCP 时会随请求头把机器 ID 与 `CLI_VERSION` 上报给服务端，管理员在「运行监控 → 节点管理」（`/nodes`）可核对最近上报、版本是否落后和是否过期；旧版 CLI 不报也能照常工作。详见 [CLI 使用说明](cli.md) 的「节点上报」。

## 安装

首次先让本机有一份能跑的 CLI，配好 `%USERPROFILE%\.ai-memory-hook\config.json` 和 CA，然后执行 `ai-memory install-cli`，把脚本装到 `%USERPROFILE%\.ai-memory-hook\ai-memory.py`。已有入口、配置和 CA 不覆盖。之后用 `ai-memory self-update` 升级。升级只替换安装副本。若 `%USERPROFILE%\bin\ai-memory.cmd` 或 PATH 里的 `ai-memory.cmd` 仍指向仓库的 `cli/windows/ai-memory.cmd`，hook 会继续跑仓库脚本。正式客户端先备份再改入口，改完用 `ai-memory doctor` 确认 `cli` 行已是安装副本。Windows 自动更新先写 `ai-memory.py.next`，下次启动再替换；手动更新若文件被占用，保留原文件并报错。

hook 安装一条命令，幂等：

```sh
ai-memory install-hooks             # 装到全部已登记客户端
ai-memory install-hooks --dry-run   # 只看会改什么
ai-memory install-hooks claude trae # 只装指定的
ai-memory install-hooks --config ~/.windsurf/hooks.json --events SessionStart  # 未登记的新客户端
```

它做四件事：写出 `~/.ai-memory-hook/ai-memory-brief-<client>.cmd`；按注册表把事件合进对应配置（已有 ai-memory hook 就原地改写，不叠第二条）；备份原配置为 `*.bak-ai-memoryhook-<时间戳>`；摘掉该客户端不支持的事件上的错误 ai-memory hook（只摘自己写的 `ai-memory-brief-*`）。

### 加一个新客户端

改 `cli/ai-memory.py` 的 `CLIENTS` 注册表，加一条即可：

```python
"windsurf": {
    "label": "Windsurf",
    "config": lambda: HOME / ".windsurf" / "hooks.json",
    "events": ("SessionStart", "Stop"),
},
```

然后 `ai-memory install-hooks windsurf`，不需要新写包装脚本逻辑——所有客户端共用一个入口 `ai-memory hook <client>`，事件由 payload 里的 `hook_event_name` 决定。

如果客户端像 Cursor 一样用扁平 `[{command, timeout}]` 条目和 camelCase 事件键，在注册表条目里加 `"style": "flat"` 和 `"event_names"` 映射即可，参考 `CLIENTS["cursor"]`。

## 本机 outbox 定时重放

outbox 按用户、按机器存放在 `~/.ai-memory-hook/outbox.jsonl`。`install-hooks` 不会自动挂定时任务。Windows 新电脑在 `ai-memory health` 能通之后，用任务计划程序以当前用户定时执行：

```bat
ai-memory outbox-flush
```

间隔须 ≥120 秒，建议 2～5 分钟。任务必须跑在能读到本机 `config.json` 和 CA 的同一用户下。Linux 的 crontab 脚本不用于 Windows。

## 验证

```sh
# 1. 服务端通不通
ai-memory health

# 2. hook 有没有在跑
tail -20 ~/.ai-memory-hook/hook.log

# 3. payload 到底传了什么（找不到 cwd / transcript 时才需要）
tail -20 ~/.ai-memory-hook/hook-trace.log
```

健康日志形如 `ok event=SessionStart project=... shown=3/3 chars=693 ms=480` 或 `ok event=SessionEnd project=... chars=2841 facts=0 skipped=0 queued=true ms=4120`。异常对照：

| 日志 | 含义 | 下一步 |
|---|---|---|
| `skip (already injected this session)` | 同一 session 重复触发，正常 | 无 |
| `skip (SessionEnd: no transcript in payload)` | 客户端没给 transcript 路径 | 看 trace 里 `keys=[...]`，把字段名补进 `_TRANSCRIPT_KEYS` |
| `skip (Stop: already absorbed)` | 这个 session 的 transcript 尾部和上次吸收时相同 | 无 |
| `fail (SessionEnd: absorb 超时（8s）)` | HTTP 超时太短 | 确认 `Stop` 路径超时已抬到 25 秒；仍超时说明服务端模型卡了 |

装完或改完配置必须重启客户端，`SessionStart` 只在新会话触发。

## 已知坑

1. **WorkBuddy 的 `SessionStart` payload 不带 `cwd`**：CLI 会回落到 `os.getcwd()`，可能拿到客户端自己的安装目录。`_hook_cwd()` 按优先级尝试多个字段名（`cwd` / `workingDirectory` / `workspace` / `workspaceFolders` / `workspace_roots` / `project_path` 等）和 4 个环境变量（`WORKBUDDY_WORKSPACE` / `CODEBUDDY_WORKSPACE` / `CLAUDE_PROJECT_DIR` / `PWD`），最后才用 `os.getcwd()`；`_project_slug()` 遇到纯版本号目录名（如 `5.12.3`、`v1.2`）折叠成 `workbuddy`，避免污染 project scope。找不到 cwd 时把 payload 快照写进 trace。
2. **WorkBuddy 的收尾事件叫 `SessionEnd`，不是 `Stop`**：写 `Stop` 不会报错但永不触发；`install-hooks` 会顺手摘掉装错的 `Stop`。
3. **`Stop` 的 8 秒超时不够抽事实**：模型抽取通常 3–6 秒，慢时更久。`_hook_stop` 把超时抬到 25 秒；仍超时或连不上时原始参数进 `~/.ai-memory-hook/outbox.jsonl`，下次 hook 或 `ai-memory outbox-flush` 重放。
4. **Python 版本**：项目要求 3.14（`pyproject.toml` 限定 `>=3.14,<3.15`，代码用到 `datetime.UTC`）。修改服务端代码后可在部署目录用 `.runtime/venv/bin/python -m py_compile app/*.py` 验证。
5. **Windows 上跑不了完整测试套件**：`tests/fakes.py` → `secret_store` 依赖 `fcntl`，Windows 没有该模块；本地能跑纯函数用例（如 `tests/test_cli.py`），完整套件在 Linux 或 CI 上跑。Windows 上不要塞 `fcntl` 桩。
6. **日志分流**：工具调用的 `ok=` 行写在服务端的 `logs/service.out.log`，不是 `logs/ai-memory-mcp.log`；只看一个文件会误判“没有请求”。
7. **hook 是单点故障**：客户端配置路径变化会导致 hook 静默失效；`instructions` 通道是兜底。

## 排查手册

| 现象 | 先查 | 常见原因 |
|---|---|---|
| 记忆记录明显变少 | `grep " ok=" logs/service.out.log` 按小时统计 | 客户端没调用或 hook 失效 |
| 新会话没有注入 | `tail ~/.ai-memory-hook/hook.log` | 没重启客户端；或配置里 hook 被覆盖 |
| 注入了但内容不对 | trace 里看 `cwd=` 和 `project=` | project 解析错，回落到版本号目录 |
| 收尾没有 `queued=` | `hook.log` 里同一 session 的 Stop 行 | transcript 太短 / 字段名不认 / 尾部未变而跳过 / 超时。`facts=0 queued=true` 表示已入队，后台还在抽 |
| `ai-memory health` 连不上 | `config.json` 的 url 和 ca | 服务端没起；或证书换了 pin 不匹配 |

## 边界

- Claude Code、CodeBuddy、Codex 与 Qoder 默认注册 `UserPromptSubmit` 每轮检索；Grok 不注册（stdout 会被丢弃），普通记忆在 Grok 里走 MCP 工具检索。
- Grok 的 `SessionStart` 输出顶层 `systemMessage`，Cursor 输出顶层 `additional_context`，其余客户端输出 `hookSpecificOutput.additionalContext`。
- 不把原始 transcript 入库，只入抽出来的事实。
- 不保证所有客户端都支持 hook，不支持的靠 `instructions` 通道兜底。
- hook 不做重活，抽取都在服务端。

## 相关文档

- [Linux 集成方案](client-integration-linux.md)
- [CLI 使用说明](cli.md)
- [运维手册](../operations/operations.md)
- [使用指南](usage.md)
