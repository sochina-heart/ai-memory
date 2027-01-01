# 待排查：ai-memory hook 日志与 Stop 吸收相关问题（2026-12-31）

本文件记录 2026-12-31 在 WSL 本机（ws-ubuntu24-wrathfist）排查 hook 时发现的问题。所有结论基于本机 `~/.ai-memory-hook/` 日志、本机 `cli/ai-memory.py` 源码和 NAS `10.147.17.23` 上 ai-memory-mcp 服务日志/数据库的只读查询。

2026-12-31 已按下面范围改客户端：Stop / PreCompact 在 transcript 尾部变化后再吸收；成功日志补 `queued=`；CodeBuddy 注册 `PreCompact`；Codex 注册 `UserPromptSubmit`。连通性、超时熔断和 NAS 告警这次不改。

## 已确认：原先 Stop 每个 session 只吸收一次

排查当时的代码和文档把「同一 session 抽过就跳过」写成有意行为。Claude Code / CodeBuddy 的 Stop 每轮回复结束都会触发，实际效果是每个 session 只吸收第一轮 transcript；CodeBuddy 当时也未注册 PreCompact。

2026-12-31 已改为：同一 session 里，送给 `memory_absorb` 的尾部正文摘要没变才跳过；尾部变了再抽。比较用尾部正文摘要，不用字符数。CodeBuddy 已注册 `PreCompact`。

## 待排查问题

### 1. hook 日志缺少 queued 与 reason，facts=0 易被误判为抽取失败

- 位置：`cli/ai-memory.py:1769-1774`（`_hook_stop` 主日志）、`cli/ai-memory.py:1303-1304`（outbox 补发日志）。
- 现状：Stop 日志只打印 `facts=`/`skipped=`，但服务端 `memory_absorb` 是异步入队，立即返回 `{"ok": true, "facts": 0, "skipped": 0, "queued": true}`（`app/ai_memory_background.py:1416-1451`），后台任务才调用模型抽事实。因此日志里 178 条 Stop 有 158 条 `facts=0`，并不代表没有产出。
- 服务端实际数据：`review_item` 中 `tool='absorb'` 共 1039 条（accepted 872、rejected 163、pending 4），12-24 至 12-31 每天都有产出，说明抽取链路正常。
- 已做：成功日志、outbox 重放日志和 `ai-memory archive` 输出补 `queued=`；响应里已有 `reason` 时一并写出。`nothing durable` 只出现在后台抽取结果里，hook 当场拿不到，不作为本次验收。

### 2. Stop 每 session 一次带来的吸收覆盖问题（设计意图已确认，效果待评估）

- 本机 `hook.log` 中 `skip (Stop: already absorbed)` 累计 834 次，远多于成功 Stop 次数（约 100+）。
- 排查当时的位置：`cli/ai-memory.py` 的 `_hook_stop` 按 session 去重；CodeBuddy 注册事件当时是 `SessionStart` / `UserPromptSubmit` / `Stop`，没有 PreCompact。
- 已做：同一 session 里 transcript 尾部摘要变了再抽；尾部没变仍记 `skip (Stop: already absorbed)`。比较用尾部正文摘要，不用字符数，因为送出上限是 12000 字。CodeBuddy 已注册 `PreCompact`。

### 3. 客户端到 NAS 的连通性与延迟

- 12-16 至 12-31 `hook.log` 共 744 次调用中 71 次失败（约 10%），原因为 `10.147.17.23:8765` 超时、ZeroTier `No route to host`、`Connection refused`；2026-12-31 00:27-00:39 仍有 3 次 12s 超时。
- UserPromptSubmit 每次调用耗时 p50 6.2s、p90 8.2s、max 19.4s（含 TLS 握手与检索）；失败时会白等满 12s 超时。
- 待排查：NAS 侧服务/ZeroTier 稳定性；客户端是否降低 timeout 并在连续失败时熔断跳过本轮。

### 4. NAS 服务端近期告警

来源：`/tmp/zfsv3/sata11/18574262289/data/document/ai-memory/logs/ai-memory-mcp.log*`。

- `remote backup prune failed`（2026-12-31 01:00:04，带 Traceback）。
- `qdrant snapshot failed: Server disconnected without sending a response`（1 次）。
- `rerank timed out after 3000ms`（12-30 共 8 次左右）。
- `point retrieve failed for topic_card:*`（12-30 共 7 次 ERROR）。正式 Qdrant 客户端不再拿 `topic_card:*` 去 `retrieve`。用例见 `tests/test_review_gone_points.py`、`tests/test_topic_card.py`。2027-01-01 11:08 已部署到 NAS。
- 配置告警：`Qdrant TLS hostname verification is disabled`（已知取舍，需确认是否接受）。
- 审核队列：4 条 2026-12-31 00:35 的 absorb 审核项仍为 `pending`。

### 5. Codex 未注册 UserPromptSubmit

- 排查当时 Codex 仅注册 `SessionStart` / `Stop` / `PreCompact`，因此 Codex 只在会话开始注入召回，提问时不召回；本机日志 Codex 也仅有 13 次 ok。
- 已确认是漏配。Codex 支持 `UserPromptSubmit`，并能用 `additionalContext` 注入。注册表已补上该事件。

## 观察但不视为故障

- `transcript too short` 跳过 27 次，短对话无可沉淀事实属正常。
- `skip (already injected this session)` 81 次，SessionStart 24h 去重属预期行为。
- `skip (duplicate prompt)` 2 次、`skip (search failed)` 0 次。
