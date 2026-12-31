# 待排查：ai-memory hook 日志与 Stop 吸收相关问题（2026-12-31）

本文件记录 2026-12-31 在 WSL 本机（ws-ubuntu24-wrathfist）排查 hook 时发现、尚未修改代码的问题。所有结论基于本机 `~/.ai-memory-hook/` 日志、本机 `cli/ai-memory.py` 源码和 NAS `10.147.17.23` 上 ai-memory-mcp 服务日志/数据库的只读查询。

## 已确认：Stop 每个 session 只吸收一次是设计意图

- 代码：`cli/ai-memory.py` 的 `_hook_stop` 去重键为 `kind:session_id`（约 1725-1727 行），成功后写入 state，后续同 session Stop 走 `skip (Stop: already absorbed)`。
- 文档明确写明这是有意行为：
  - `docs/guides/cli.md`：Stop 按 session 去重；PreCompact 使用独立键 `precompact:<session>`，不会和稍后的 Stop 互相挡住。
  - `docs/guides/client-integration-linux.md`：同一 session 已经抽过时静默跳过，跳过原因表列出 `skip (Stop: already absorbed)`。
  - `docs/guides/client-integration-windows.md`：同一 session 已抽过时静默跳过。
- 结论：**不是代码缺陷，是已写入文档的设计**。但 Claude Code / CodeBuddy 的 Stop 是每轮回复结束触发，实际效果是每个 session 只吸收第一轮 transcript；CodeBuddy 未注册 PreCompact，长会话后续内容基本不会进入 absorb。是否需要改为增量吸收（按 transcript 增长或按轮次）属于产品设计待确认项，不是单纯 bug。

## 待排查问题

### 1. hook 日志缺少 queued 与 reason，facts=0 易被误判为抽取失败

- 位置：`cli/ai-memory.py:1769-1774`（`_hook_stop` 主日志）、`cli/ai-memory.py:1303-1304`（outbox 补发日志）。
- 现状：Stop 日志只打印 `facts=`/`skipped=`，但服务端 `memory_absorb` 是异步入队，立即返回 `{"ok": true, "facts": 0, "skipped": 0, "queued": true}`（`app/ai_memory_background.py:1416-1451`），后台任务才调用模型抽事实。因此日志里 178 条 Stop 有 158 条 `facts=0`，并不代表没有产出。
- 服务端实际数据：`review_item` 中 `tool='absorb'` 共 1039 条（accepted 872、rejected 163、pending 4），12-24 至 12-31 每天都有产出，说明抽取链路正常。
- 待办：日志补充 `queued=` 与 `reason=`（如 `transcript too short`、`nothing durable`）；`memory_absorb` 子命令输出也可补 `queued`。

### 2. Stop 每 session 一次带来的吸收覆盖问题（设计意图已确认，效果待评估）

- 本机 `hook.log` 中 `skip (Stop: already absorbed)` 累计 834 次，远多于成功 Stop 次数（约 100+）。
- 位置：`cli/ai-memory.py:1722-1727`；CodeBuddy 注册事件见 `CLIENTS["codebuddy"]["events"]`（`SessionStart` / `UserPromptSubmit` / `Stop`，无 PreCompact）。
- 待确认：是否接受“每会话只抽首轮”，或改为按 transcript 增量吸收 / 增长阈值再抽。

### 3. 客户端到 NAS 的连通性与延迟

- 12-16 至 12-31 `hook.log` 共 744 次调用中 71 次失败（约 10%），原因为 `10.147.17.23:8765` 超时、ZeroTier `No route to host`、`Connection refused`；2026-12-31 00:27-00:39 仍有 3 次 12s 超时。
- UserPromptSubmit 每次调用耗时 p50 6.2s、p90 8.2s、max 19.4s（含 TLS 握手与检索）；失败时会白等满 12s 超时。
- 待排查：NAS 侧服务/ZeroTier 稳定性；客户端是否降低 timeout 并在连续失败时熔断跳过本轮。

### 4. NAS 服务端近期告警

来源：`/tmp/zfsv3/sata11/18574262289/data/document/ai-memory/logs/ai-memory-mcp.log*`。

- `remote backup prune failed`（2026-12-31 01:00:04，带 Traceback）。
- `qdrant snapshot failed: Server disconnected without sending a response`（1 次）。
- `rerank timed out after 3000ms`（12-30 共 8 次左右）。
- `point retrieve failed for topic_card:*`（12-30 共 7 次 ERROR）。
- 配置告警：`Qdrant TLS hostname verification is disabled`（已知取舍，需确认是否接受）。
- 审核队列：4 条 2026-12-31 00:35 的 absorb 审核项仍为 `pending`。

### 5. Codex 未注册 UserPromptSubmit

- `cli/ai-memory.py:498-502` 中 Codex 仅注册 `SessionStart` / `Stop` / `PreCompact`，因此 Codex 只在会话开始注入召回，提问时不召回；本机日志 Codex 也仅有 13 次 ok。
- 待确认：是 Codex 不支持该事件，还是漏配。

## 观察但不视为故障

- `transcript too short` 跳过 27 次，短对话无可沉淀事实属正常。
- `skip (already injected this session)` 81 次，SessionStart 24h 去重属预期行为。
- `skip (duplicate prompt)` 2 次、`skip (search failed)` 0 次。
