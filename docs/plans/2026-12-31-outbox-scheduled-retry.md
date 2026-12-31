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
3. 同一台机器上多个客户端（Claude Code / CodeBuddy / Codex）共用该用户的 `~/.ai-memory-hook/outbox.jsonl`，定时重放与 hook 重放可能并发发生。各机器的队列互不共享。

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
- `search failed` 之后若原 `UserPromptSubmit` 预算剩余不足一次重放，补发仍会尝试，且不超过该事件客户端超时（15s）。
- `ai-memory outbox-flush` 在队列为空时快速返回（<0.5s），不产生无意义日志，不改动 `outbox.jsonl`。
- 队列非空时按原参数重放 `memory_absorb`，成功则出队并写 `outbox replayed ... pending=N`，标记 `_mark_done`；失败保留记录。一次调用在预算内尽量重放，不要求清空整队。
- `outbox-flush` 失败仍返回退出码 0，便于挂 cron。
- 定时调用与 hook 调用并发时不重复抽取；距上次 `inflight` 不足 120s 的记录不会被认领。
- 不新增凭据存储，配置读取沿用 `load_config()`；跨平台（Linux / Windows Git Bash）行为一致。

## 当前状态及实现/变更记录

- 2026-12-31：完成只读评估，状态为**需求（未实现）**。
- 2026-12-31：已实现。`duplicate prompt` / `search failed` 早退会调用 `_flush_outbox_standalone`；`search failed` 后若剩余预算不足一次重放，deadline 补到该事件客户端超时上限。新增 `ai-memory outbox-flush`，deadline 用 `time.perf_counter() + 30.0`，失败仍返回 0。未自动注册系统定时任务。用例见 `tests/test_cli.py`。
- 相关代码：`cli/ai-memory.py` 的 `OUTBOX_*` 常量、`_OutboxLock`、`_outbox_flush`、`_flush_outbox_standalone`、`_early_flush_deadline`、hook 早退分支、`outbox-flush` 子命令。
- 调度建议（间隔须 ≥120s，建议 2~5 分钟）：Linux 新电脑在仓库根目录执行 `scripts/install-outbox-flush-cron.sh` 挂当前用户 crontab，用 `scripts/check-outbox-flush-schedule.sh` 检查；也可自行配 systemd user timer。Windows 用任务计划程序在同一用户上下文中调用 `ai-memory outbox-flush`，以保证能读到 `config.json` 与 CA 证书。步骤见 `docs/guides/client-integration-linux.md` 与 `docs/guides/client-integration-windows.md`。

## 技术实现要点（附）

- 早退分支补发：在 `duplicate prompt` 与 `search failed` 的 `return EXIT_OK` 前调用 `_flush_outbox_standalone`。deadline 用 `_early_flush_deadline`：优先沿用事件预算，剩余不足一次 absorb 时补到 `EVENT_TIMEOUT` 上限。
- 子命令：`build_parser()` 注册 `outbox-flush`，`main()` 在通用 `load_config()` 之前调用 `_flush_outbox_standalone("cli", time.perf_counter() + 30.0)` 并返回 `EXIT_OK`；不构造 hook payload。
- 幂等与并发：依赖现有 `inflight` 冷却与跨进程锁；网络调用仍在锁外，避免长时间持锁。
