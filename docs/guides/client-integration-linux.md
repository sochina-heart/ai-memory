# 客户端集成（Linux）

Debian / Ubuntu 工作站上的 AI coding 客户端共用远程记忆服务的同一套长期记忆。本文说明通道分工、配置位置、安装与排障；Windows 见 [Windows 集成方案](client-integration-windows.md)。

服务端地址示例：`https://<memory-host>:8765/mcp`。

## 四条通道

只挂 MCP 时 49 个工具的 schema 约 40 KB（≈10k tokens），且模型未必主动调用工具。读、写分成四条：

| 通道 | 触发时机 | 内容 | 开销 | 依赖 |
|---|---|---|---|---|
| MCP `initialize.instructions` | 每次建立 MCP 连接 | playbook + core 三槽（who / where / task） | 约 2.5 KB，一次 | 客户端支持 MCP |
| `SessionStart` hook | 每个新会话 | 只注入已填写的 core 槽 | 约 0.7 KB，一次 | 客户端支持 hook 且认 `hookSpecificOutput.additionalContext`（Grok 认顶层 `systemMessage`，Cursor 认顶层 `additional_context`） |
| `UserPromptSubmit` hook | 每次用户提交（Claude Code / CodeBuddy / Codex / Qoder 默认注册） | `memory_search` 命中前 5 条，并保守写入显式偏好/决策 | 每次一次检索 | 客户端支持 hook 且允许在提交时注入上下文 |
| `Stop` / `SessionEnd` hook | 会话收尾 | 把对话尾部交给 `memory_absorb` 抽事实 | 3–6 s，后台 | 客户端给出 transcript 路径 |

`SessionStart` 调 `memory_core_get`，只渲染 who / where / task 里有正文的槽，按 `session_id` 24 小时去重，state 在 `~/.ai-memory-hook/state`。

`UserPromptSubmit` 取 `prompt` 前 500 字做混合检索，只注入分数不低于 0.35 的前 5 条；同一 prompt 90 秒内重复提交会跳过，检索失败或没有命中就不输出。Claude Code / CodeBuddy / Codex / Qoder 默认注册，Grok 不注册。

`Stop` / `SessionEnd` 从 payload 取 transcript 路径（兼容 `transcript_path` 等字段名），读尾部 512 KB，拼成 `role: text`，截到 12000 字符后发给 `memory_absorb`。开启 `absorb_global` 后会再发一次不带 project 的 `memory_absorb`，把同一段对话抽出的稳定事实同时写进 global scope。正文不足 120 字符、没有 transcript，或同一 session 的 transcript 尾部和上次成功入队时相同，就静默跳过；尾部变了再抽。hook 不向 stdout 写内容。成功日志带 `queued=`。连不上、超时或服务端拒绝时，原始参数写入 `~/.ai-memory-hook/outbox.jsonl`（`0600`，最多 20 条，保留 24 小时），下次 hook 连上后原样重放，成功才删除。`UserPromptSubmit` 因重复提问或检索失败早退时也会尝试重放。新电脑要在无人交互时排空本机队列，按下文「本机 outbox 定时重放」挂当前用户 crontab。

包装脚本只转发：`exec ai-memory hook <client>`，事件由 payload 的 `hook_event_name` 决定。正式客户端的入口是 `~/bin/ai-memory`，执行 `~/.ai-memory-hook/ai-memory.py`。`~/.local/bin/ai-memory` 作为 PATH 入口时，也应指向同一份安装副本，避免终端和 hook 跑两份脚本。开发机仍可把入口指到仓库的 `cli/linux/ai-memory`；这时 `self-update` 只改安装副本，hook 仍跑工作区脚本。包装脚本优先用 `~/bin/ai-memory` 的绝对路径，避免客户端 hook 环境 PATH 里找不到命令。

## 客户端与事件

`ai-memory install-hooks` 的注册表包含 Claude、CodeBuddy、WorkBuddy、Codex、Trae、Grok、Cursor、Qoder：

| 客户端 | hooks 配置 | 事件 |
|---|---|---|
| Claude Code | `~/.claude/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` |
| CodeBuddy CLI | `~/.codebuddy/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` |
| WorkBuddy | `$WORKBUDDY_DATA/settings.json` 或 `$WORKBUDDY_HOME/settings.json`，默认 `~/.workbuddy/settings.json` | `SessionStart`、`SessionEnd` |
| Codex CLI | `~/.codex/hooks.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` |
| Trae / Trae CN | `~/.trae/hooks.json`、`~/.trae-cn/hooks.json` | `SessionStart`、`Stop` |
| Grok | `~/.grok/hooks/ai-memory.json` | `SessionStart`、`Stop`、`PreCompact` |
| Cursor | `~/.cursor/hooks.json`（扁平条目，事件键 camelCase） | `sessionStart`、`stop`、`preCompact` |
| Qoder | `~/.qoder/settings.json` | `SessionStart`、`UserPromptSubmit`、`Stop`、`PreCompact` |

补充说明：

- **Grok**（已在注册表内）：MCP 端点写在 `~/.grok/config.toml` 的 `[mcp_servers.ai-memory]`；hooks 由 `install-hooks` 写 `~/.grok/hooks/ai-memory.json`，`SessionStart` 时 CLI 对 Grok 输出顶层 `systemMessage`（Grok 不认 `hookSpecificOutput.additionalContext`）。Grok 的 `UserPromptSubmit` 允许时会丢弃 hook stdout，无法注入普通记忆上下文，因此不注册该事件；普通记忆在 Grok 里仍需模型调用 MCP 工具检索，开场核心记忆走 MCP instructions 和 SessionStart。
- **Cursor**（已在注册表内）：MCP 端点写在 `~/.cursor/mcp.json` 的 `mcpServers.ai-memory`；hooks 由 `install-hooks` 按 Cursor 的扁平 `[{command, timeout}]` 条目写进 `~/.cursor/hooks.json`（事件键 `sessionStart`/`stop`/`preCompact`），`SessionStart` 时输出顶层 `{"additional_context": "..."}`。不要用 Claude 的分组结构手工改同一文件，否则整份配置会被拒绝。
- **Qoder**（已在注册表内）：用户级配置 `~/.qoder/settings.json`，hooks 结构与 Claude 一致；MCP 端点写在 `~/.qoder/mcp.json` 的 `mcpServers.ai-memory`。

各客户端原有的其他 hook（如 rtk）保留。包装脚本默认生成在 `~/.ai-memory-hook/ai-memory-brief-<client>.sh`；仓库 `cli/linux/hooks/` 与 `cli/linux/hooks/installed/` 提供脱敏示例。超时：`SessionStart` 20 秒，`UserPromptSubmit` 15 秒，`Stop` / `SessionEnd` / `PreCompact` 30 秒。

## 连接层

Hook 共用 `~/.ai-memory-hook/config.json`，模板在 `cli/linux/hooks/installed/config.example.json`：

```json
{
  "url": "https://<memory-host>:8765/mcp",
  "token": "<AI_MEMORY_ACCESS_TOKEN>",
  "ca": "/path/to/ai-memory-ca.crt",
  "pin_sha256": "<叶证书 SHA-256，无冒号大写>",
  "timeout": 8,
  "absorb_global": false
}
```

优先级：环境变量 `AI_MEMORY_MCP_URL` / `AI_MEMORY_TOKEN` / `AI_MEMORY_CA` / `AI_MEMORY_PIN` / `AI_MEMORY_TIMEOUT` / `AI_MEMORY_ABSORB_GLOBAL` > 配置文件 > 内置默认。

`absorb_global` 默认 false。设为 true 且当前目录解析出 project 时，收尾抽取会同时写项目 scope 和 global scope；失败按 scope 分别进 outbox。没有 project 时只写 global，不受该开关影响。

TLS 两层：

- `ca` 指向的文件存在 → `ssl.create_default_context(cafile=...)` 严格链校验（含 SAN 主机名校验）；同时若 `pin_sha256` 非空，再核对叶证书指纹，形成双保险。
- 文件不存在 → 必须提供叶证书 `pin_sha256`。指纹为空或不匹配都直接断开。

**推荐做法（Linux 工作站）**：把服务端签发 CA 拷到本机固定路径并填入 `ca`，而不是只靠 pin。以正式环境为例，CA 在 `<app-dir>/certs/ai-memory-ca.crt`（与 `AI_MEMORY_TLS_CERT` 同目录），导出到 `~/.ai-memory-hook/ai-memory-ca.crt` 后把 `config.json` 的 `ca` 指向它，保留现有 `pin_sha256`。这样服务端只要还由这份 CA 签叶证书，换证书时无需再改 pin；只有 CA 本身更换才需要同步更新本机 CA 文件。拿不到 CA 时才退回 pin-only。

直接挂 MCP 的客户端各自写端点（`~/.grok/config.toml` 的 `[mcp_servers.ai-memory]`、`~/.codex/config.toml` 的 `[mcp_servers.ai-memory]`、`~/.cursor/mcp.json` 或 `~/.config/Trae CN/User/mcp.json` 的 `mcpServers.ai-memory`）。token 只留在本机文件里，不写入仓库。

## 机器 ID

未设置时，客户端仍按 `/etc/os-release` 与主机名推断 `ws-…`。重装、改主机名或升级发行版会让这个标签变化，历史记忆会被当成他机。稳定标识用 `AI_MEMORY_HOST_TAG`。

格式：`<类别前缀>-<标准小写 UUID>`。Linux 实体机用 `linux-`，WSL 用 `wsl-`，Linux 虚拟机用 `vm-linux-`。一台机器一个 UUID，重装后继续用同一个。WSL 与宿主 Windows 各自独立，不要共用。

`scripts/ensure-host-tag.sh` 只用于 Linux 实体机、Linux 虚拟机和 WSL，不能用于原生 Windows。Windows 宿主用 `scripts/ensure-host-tag.ps1`。

在仓库根目录执行：

```sh
bash scripts/ensure-host-tag.sh
```

脚本会：已有合法 ID 就复用；没有则对已确认机器写入映射表里的 ID，未知机器再生成新 UUID。随后写入 `~/.ai-memory-hook/host-id`、`~/.config/environment.d/ai-memory-host.conf`，并在 `~/.profile` 与 `~/.bashrc` 导出 `AI_MEMORY_HOST_TAG`。客户端优先读环境变量，没有时读 `host-id` 文件，所以 hook 不必等 IDE 重启也能用上新 ID。新开终端后环境变量才会进入 shell。

用 `ai-memory doctor` 看 `host` 行。Windows 宿主见 [Windows 集成方案](client-integration-windows.md)。

CLI 正常调用 MCP 时会随请求头把机器 ID 与 `CLI_VERSION` 上报给服务端，管理员在「运行监控 → 节点管理」（`/nodes`）可核对最近上报、版本是否落后和是否过期；旧版 CLI 不报也能照常工作。详见 [CLI 使用说明](cli.md) 的「节点上报」。

## 安装

首次先让本机有一份能跑的 CLI，配好 `~/.ai-memory-hook/config.json` 和 CA，然后：

```sh
ai-memory install-cli               # 装到 ~/.ai-memory-hook/ai-memory.py，已有入口不覆盖
ai-memory install-hooks             # claude codebuddy workbuddy codex trae grok
ai-memory install-hooks --dry-run
ai-memory install-hooks claude codex
ai-memory self-update --dry-run     # 查看是否有新版本
ai-memory self-update               # 手动立即更新
```

之后升级只替换 `~/.ai-memory-hook/ai-memory.py`。非 hook 命令默认每 24 小时自动检查一次；`ai-memory hook` 不检查。`install-cli` 不覆盖已有 `~/bin/ai-memory`。正式客户端若该入口仍执行仓库的 `cli/linux/ai-memory`，先备份再改成执行安装副本，并让 PATH 入口指向同一目标。改完后 `ai-memory doctor` 的 `cli` 行应显示 `~/.ai-memory-hook/ai-memory.py`。

`install-hooks` 会：

1. 写出 `~/.ai-memory-hook/ai-memory-brief-<client>.sh` 并 `chmod 755`；
2. 按 `cli/ai-memory.py` 的 `CLIENTS` 把事件合进配置；已有 ai-memory hook 就改写命令，不叠第二条；
3. 把原配置备份为 `*.bak-ai-memoryhook-<时间戳>`；
4. 摘掉该客户端不支持的事件上的 `ai-memory-brief-*` hook（只摘自己写的）。

装完或改完配置要重启客户端，`SessionStart` 只在新会话触发。

## 本机 outbox 定时重放

outbox 按用户、按机器存放在 `~/.ai-memory-hook/outbox.jsonl`。`install-hooks` 不会自动挂定时任务；每台 Linux 新电脑在客户端配通之后，自己执行一次安装脚本。

前提：

1. 本机已能运行 `ai-memory`，入口指向已安装的 CLI 或开发用的仓库启动器。
2. `~/.ai-memory-hook/config.json`、CA 已配好，`ai-memory health` 能通。
3. 当前用户能用 crontab，且 cron 在跑：`systemctl is-active cron`。

在仓库根目录执行：

```sh
./scripts/install-outbox-flush-cron.sh
./scripts/check-outbox-flush-schedule.sh
```

安装脚本把 `scripts/outbox-flush-cron.sh` 写入当前用户 crontab，默认每 3 分钟一次，标记为 `# ai-memory-outbox-flush`。重复执行不会叠第二条。改间隔：

```sh
OUTBOX_FLUSH_CRON='*/2 * * * *' ./scripts/install-outbox-flush-cron.sh
```

间隔须 ≥120 秒。crontab 里写的是安装当时的仓库绝对路径，仓库挪位置后要重新安装。任务以当前用户运行，才能读到本机 `config.json` 和 CA。

检查脚本只读，退出码：`0` 已挂且调度器在跑，`1` 没挂，`2` 已挂但 cron 没在跑。跑过之后看 `~/.ai-memory-hook/outbox-flush.cron.log`，应出现 `exit=0`。空队列时 `hook.log` 不会新增 `[cli] outbox` 行。

## 验证

```sh
ai-memory health
tail -20 ~/.ai-memory-hook/hook.log
tail -20 ~/.ai-memory-hook/hook-trace.log
```

`hook.log` 中 `ok event=SessionStart project=... shown=1/1 chars=797 ms=441` 表示注入成功；`skip (...)` 是去重或跳过，`fail (...)` 才需处理：

| 日志 | 含义 | 下一步 |
|---|---|---|
| `skip (already injected this session)` | 同一 session 重复触发 | 无 |
| `skip (Stop: no transcript in payload)` | 收尾 payload 没给 transcript 路径 | 看 trace 的 `keys=[...]`，把字段名补进 `_TRANSCRIPT_KEYS` |
| `skip (Stop: already absorbed)` | 这个 session 的 transcript 尾部和上次吸收时相同 | 无 |
| `fail (Stop: absorb 超时（8s）)` | 抽事实仍用 8 秒查询超时 | 确认 `cli/ai-memory.py` 已把 `Stop` 路径超时抬到 25 秒 |

## 已知坑

1. **CA 路径写了但文件不存在**：`config.json` 的 `ca` 文件不存在时会自动退到证书指纹；指纹与叶证书不一致时 `ai-memory health` 在 TLS 阶段断开。按上面「推荐做法」把服务端签发 CA 导出到本机固定路径并指向它，即可改为严格链校验、避免换叶证书就要改 pin。
2. **Grok 不能照搬 Claude 的 SessionStart 输出**：字段不同，要单独适配或依赖 MCP instructions。
3. **Cursor 的 hooks.json 不能和 Claude 分组混写**：`install-hooks` 会按 Cursor 扁平条目写，手工编辑时也要保持扁平，避免整份文件被拒绝。
4. **`install-hooks` 会重写整份 JSON**：注释和手写排版会消失；写前有 `*.bak-ai-memoryhook-<时间戳>` 备份。
5. **包装脚本优先用 `~/bin/ai-memory` 的绝对路径**：入口软链若不在 `~/bin`，会回落 PATH 里的 `ai-memory`；两者都没有时 hook 找不到命令，`hook.log` 不会有新行。
6. **服务端日志不在本机**：工具调用的 `ok=` 行在服务端的 `logs/service.out.log`；本机 `hook.log` 只记录注入和抽取。

## 排查手册

| 现象 | 先查 | 常见原因 |
|---|---|---|
| 新会话没有核心槽 | `tail ~/.ai-memory-hook/hook.log` | 客户端没重启；Grok 的开场本来就不走这条 hook |
| 有 `SessionStart` 但不是 core 三槽 | 包装脚本是否调 `ai-memory hook <client>`，入口是否指向本仓库 CLI | 包装脚本残留旧调用或入口指向别处 |
| 收尾没有 `queued=` | `hook.log` 中同一 session 的 Stop 行 | 没有 transcript、正文太短、尾部未变而跳过，或会话结束 Stop 被掐断。`facts=0 queued=true` 表示已入队，后台还在抽 |
| `ai-memory health` 连不上 | `config.json` 的 url、`ca` 和 pin | 地址不可达、CA 文件缺失或不受信任，或叶证书更换后指纹未更新 |

## 边界

- Claude Code、CodeBuddy、Codex 与 Qoder 默认注册 `UserPromptSubmit`，让普通 global / 项目记忆在每次提问时按检索结果注入；Grok 当前允许时丢弃 `UserPromptSubmit` 的 stdout，因此不注册，开场核心记忆走 MCP instructions / SessionStart。
- Grok 的 `SessionStart` 输出顶层 `{"systemMessage": "..."}`，Cursor 输出顶层 `{"additional_context": "..."}`，其余支持的客户端输出 `hookSpecificOutput.additionalContext`。
- 原始 transcript 不入库，只入抽出来的事实。
- Grok 的开场读走 MCP instructions；Cursor / Qoder 的 hooks 由 `install-hooks` 统一注册。
- hook 只负责搬运，抽取在服务端完成。

## 相关文档

- [Windows 集成方案](client-integration-windows.md)
- [CLI 使用说明](cli.md)
- [运维手册](../operations/operations.md)
- [使用指南](usage.md)
