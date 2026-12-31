# 已安装 hook 的仓库副本（Linux / Git Bash）

完整接法（含 Grok、Cursor、Qoder、Trae CN 的第二份配置）见 [Linux 集成方案](../../../../docs/guides/client-integration-linux.md)。

这里保存 `~/.ai-memory-hook/` 下客户端在用的 hook 包装脚本，便于版本管理和迁移。
所有脚本都调同一个入口 `ai-memory hook <client>`，事件由 stdin payload 的 `hook_event_name` 决定。

| 文件 | 注册位置 | 事件 |
|---|---|---|
| `ai-memory-brief-claude.sh` | `~/.claude/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-codebuddy.sh` | `~/.codebuddy/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-workbuddy.sh` | `~/.workbuddy/settings.json`（或 `$WORKBUDDY_DATA`） | SessionStart、SessionEnd |
| `ai-memory-brief-codex.sh` | `~/.codex/hooks.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-trae.sh` | `~/.trae/hooks.json` → `hooks` | SessionStart、Stop |
| `ai-memory-brief-grok.sh` | `~/.grok/hooks/ai-memory.json` → `hooks` | SessionStart、Stop、PreCompact |
| `ai-memory-brief-cursor.sh` | `~/.cursor/hooks.json` → `hooks`（扁平条目） | sessionStart、stop、preCompact |
| `ai-memory-brief-qoder.sh` | `~/.qoder/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |

不要手工改这些客户端的 hook 配置，用：

```sh
ai-memory install-hooks            # 全部客户端，幂等，保留 rtk 等别人的 hook
ai-memory install-hooks --dry-run
ai-memory install-hooks claude codex
```

`install-hooks` 会写出包装脚本并 `chmod +x`，备份原配置，并按客户端的事件支持矩阵
自动摘掉装错事件的 ai-memory hook。

事件分工：

- `SessionStart`：注入 core 的 who/where/task 三槽。
- `Stop` / `SessionEnd` / `PreCompact`：读 transcript 尾部，调服务端 `memory_absorb` 抽事实入库。同一 session
  里尾部正文和上次成功入队时相同就跳过，尾部变了再抽。成功日志带 `queued=`。开启 `absorb_global`
  后会再发一次不带 project 的 `memory_absorb`，把同一段对话同时写进 global scope。
- `UserPromptSubmit`：Claude Code / CodeBuddy / Codex / Qoder 默认注册，按提问召回前 5 条；Grok 不注册
  （stdout 会被丢弃），其他客户端需要时用 `ai-memory install-hooks <client> --events UserPromptSubmit`。

`config.example.json` 是脱敏模板，真实配置只留在 `~/.ai-memory-hook/config.json`（含 token，不入库）。
CA 文件不存在且 `pin_sha256` 为空时拒绝连接；填了指纹才跳过链校验并核对叶证书。
`hook.log`、`state/`、缓存/trace 属于运行时文件，未复制进仓库。
