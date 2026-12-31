# 已安装 hook 的仓库副本（Windows）

这里保存 `~/.ai-memory-hook/` 下客户端在用的 8 个 hook 包装脚本，便于版本管理和迁移。
所有脚本都调同一个入口 `ai-memory.cmd hook <client>`，事件由 stdin payload 的 `hook_event_name` 决定。

| 文件 | 注册位置 | 事件 |
|---|---|---|
| `ai-memory-brief-claude.cmd` | `~/.claude/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-codebuddy.cmd` | `~/.codebuddy/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-workbuddy.cmd` | `%WORKBUDDY_DATA%/settings.json`（默认 `C:\WorkBuddyData\.workbuddy`） | SessionStart、SessionEnd |
| `ai-memory-brief-codex.cmd` | `~/.codex/hooks.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| `ai-memory-brief-trae.cmd` | `~/.trae/hooks.json` → `hooks` | SessionStart、Stop |
| `ai-memory-brief-grok.cmd` | `~/.grok/hooks/ai-memory.json` → `hooks` | SessionStart、Stop、PreCompact |
| `ai-memory-brief-cursor.cmd` | `~/.cursor/hooks.json` → `hooks`（扁平条目） | sessionStart、stop、preCompact |
| `ai-memory-brief-qoder.cmd` | `~/.qoder/settings.json` → `hooks` | SessionStart、UserPromptSubmit、Stop、PreCompact |

不要手工往这些配置里写 hook，用：

```sh
ai-memory install-hooks            # 全部客户端，幂等，保留 rtk / orca 等别人的 hook
ai-memory install-hooks --dry-run  # 只看会改什么
ai-memory install-hooks claude trae
ai-memory install-hooks --config ~/.windsurf/hooks.json  # 未登记的客户端
```

`install-hooks` 会顺手写出包装脚本、备份原配置（`*.bak-ai-memoryhook-<时间戳>`），
并把「该客户端不支持的事件」上之前装错的 ai-memory hook 摘掉（只摘自己写的）。

事件分工：

- `SessionStart`：注入 core 的 who/where/task 三槽（不再灌 12 条 ranked 记忆）。
- `Stop` / `SessionEnd` / `PreCompact`：读 `transcript_path` 的尾部对话，调服务端 `memory_absorb`
  抽 3–6 条跨会话事实入库；payload 里没有 transcript 就静默跳过。同一 session 里尾部正文和上次成功入队时相同也跳过，尾部变了再抽。成功日志带 `queued=`。开启 `absorb_global`
  后会再发一次不带 project 的 `memory_absorb`，把同一段对话同时写进 global scope。
- `UserPromptSubmit`：Claude Code / CodeBuddy / Codex / Qoder 默认注册，按提问召回前 5 条；Grok 不注册
  （stdout 会被丢弃），其他客户端需要时用 `ai-memory install-hooks <client> --events UserPromptSubmit`。

`config.example.json` 是脱敏模板，真实配置只留在 `~/.ai-memory-hook/config.json`（含 token，不入库）。
`hook.log`、`state/`、`*.retired`、`*.bak` 属于运行时或历史文件，未复制进仓库。
