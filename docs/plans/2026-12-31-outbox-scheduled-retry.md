# 需求：outbox 定时重试与 hook 早退分支补发（2026-12-31）

## 背景与目标

客户端 `memory_absorb`（Stop / PreCompact 收尾抽取）在连不上服务时把原始参数暂存到 `~/.ai-memory-hook/outbox.jsonl`，由 `_outbox_flush` 重放。当前重放只挂在 hook 的同步路径上，依赖"下一次 hook 触发"：

- 最后一条 Stop 超时入队后若用户长时间不交互，队列只能滞留到下次 hook，超过 `OUTBOX_TTL`（24h）会被丢弃，是当前唯一可能丢记忆的窗口。
- hook 时间预算紧（SessionStart 18s、UserPromptSubmit 12s、其余 28s，`OUTBOX_MIN_BUDGET = 4.0`），每次交互都重试会拖慢召回。
- `UserPromptSubmit` 的 `duplicate prompt` 与 `search failed` 两个早退分支直接返回，未调用 `_flush_outbox_standalone`，白白浪费重放机会。

目标：在不引入常驻进程和系统级安装的前提下，提高断线队列的重放及时性，降低 TTL 过期丢记忆的概率，并让需要的人可以低成本挂定时重试。

## 使用场景

1. 会话结束时服务短暂不可达，Stop 的 `memory_absorb` 超时入队（带 120s 冷却）；用户随后关闭客户端，数小时后才再次打开。
2. 服务恢复后，用户希望在不触发交互 hook 的情况下排空积压队列。
3. 多客户端（Claude Code / CodeBuddy / Codex）、多机共用同一个 `~/.ai-memory-hook/outbox.jsonl`，定时重放与 hook 重放可能并发发生。

## 范围

### 包含

- 补齐 `UserPromptSubmit` 早退分支（`duplicate prompt`、`search failed`）的 `_flush_outbox_standalone` 调用。
- 新增 `ai-memory outbox-flush` 子命令，内部调用 `_flush_outbox_standalone`，供用户自行挂 cron / systemd user timer / Windows 计划任务。
- 定时重放复用现有 `_OutboxLock`、`_outbox_claim`、`_outbox_release` 与 `OUTBOX_INFLIGHT_MS`（120s）冷却，不新增锁或状态文件。
- 空队列时快速退出（一次 stat），不写额外日志；有事件时沿用 `outbox replayed` / `outbox hold` / `outbox retry` 日志格式。

### 不包含

- 不自动注册系统级定时任务（systemd user timer、Windows 任务计划程序），不引入常驻守护进程。
- 不修改 `OUTBOX_TTL`、`OUTBOX_MAX`、`OUTBOX_INFLIGHT_MS` 及 hook 时间预算。
- 不修改服务端抽取逻辑，不新增凭据或配置文件。

## 优先级

中（P2）。2026-12-31 实测网络为"慢但稳定"，历史 17 次入队中有 9 次 `outbox replayed ... pending=0`，当前队列为空；早退分支补齐成本极低，定时子命令作为按需能力。

## 验收标准

- `duplicate prompt` 与 `search failed` 触发早退时，若 outbox 非空，会执行一次重放尝试（日志可见 `outbox replayed` / `outbox hold` / `outbox retry`）。
- `ai-memory outbox-flush` 在队列为空时快速返回（<0.5s），不产生无意义日志，不改动 `outbox.jsonl`。
- 队列非空时按原参数重放 `memory_absorb`，成功则出队并写 `outbox replayed ... pending=N`，标记 `_mark_done`；失败保留记录。
- 定时调用与 hook 调用并发时不重复抽取；距上次 `inflight` 不足 120s 的记录不会被认领。
- 不新增凭据存储，配置读取沿用 `load_config()`；跨平台（Linux / Windows Git Bash）行为一致。

## 当前状态及实现/变更记录

- 2026-12-31：完成只读评估，状态为**需求（未实现）**。
- 相关代码：`cli/ai-memory.py` 的 `OUTBOX_*` 常量（86-89）、`_OutboxLock`（1069）、`_outbox_flush`（1288）、`_flush_outbox_standalone`（1356）、hook 早退分支（1672、1693-1702、1740）。
- 调度建议（由使用者自行配置，间隔须 ≥120s，建议 2~5 分钟）：Linux 可用 systemd user timer 或 cron 调用 `ai-memory outbox-flush`；Windows 用任务计划程序在同一用户上下文中调用，以保证能读到 `config.json` 与 CA 证书。

## 技术实现要点（附）

- 早退分支补发：在 `duplicate prompt` 与 `search failed` 的 `return EXIT_OK` 前加 `_flush_outbox_standalone(client, _hook_deadline(event, started))`，与 `SessionStart` 的 `already injected` 分支保持一致。
- 子命令：在 `main()` 的 `argparse` 子命令中注册 `outbox-flush`，仅调用 `_flush_outbox_standalone("cli", time.monotonic() + 30.0)` 并返回 `EXIT_OK`；不构造 hook payload。
- 幂等与并发：依赖现有 `inflight` 冷却与跨进程锁；网络调用仍在锁外，避免长时间持锁。
