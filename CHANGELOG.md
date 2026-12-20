# 变更

## 未发布 — 2026-12-20

- 修复答案级评测执行记录里的「未命中」统计：按 `queries - retrieved` 计算并写入 `stats.retrieval_misses`。
- 定时任务按优先级错峰：新增 `app/schedule_plan.py`，间隔类任务在配置间隔外叠加固定错峰；定时任务页 `next_at` 按优先级做分钟级去重，`cadence` 标「错峰 +N 分钟」，到期判断、维护 tick 与页面共用同一偏移；日终总结和每日备份仍按固定钟点。
- 审核页「可合并」新增「AI 预审」：调用当前对话模型对存量近重候选逐对给出合并 / 忽略 / 需人工建议和理由，只写 `data/dedupe/` 报告与页面展示；核心槽和受保护记忆不会被建议失效，仍需人工确认，不自动合并、不物理删除。
- `POST /dashboard/dedupe-candidates` 新增 `action=pre_review` 后台启动预审；`GET` 返回 `pre_review` 快照、运行历史和定时状态。
- 新增定时任务「近重 AI 预审」：默认关闭，可在定时任务页修改开关与间隔（`AI_MEMORY_DEDUPE_REVIEW_INTERVAL`），无待审候选时不调用模型；审核页「预审记录」和定时任务页可查看最近运行日志。
- 存量近重 85 对待审已按预审结果处理完：合并 78 对、驳回 7 对，待审清零（合并只标失效，不物理删除）。
- 定时任务页「调整」改为任务详情窗口：可切换定时开关、修改参数，并新增「执行记录」页；执行日志改为只写 `data/<任务英文名>/<自增编号>.json`（每个任务保留最新 2000 份），不再重复写 SQLite 的 `schedule_run`；新增 `GET /dashboard/schedules/logs` 和 `GET /dashboard/schedules/log`。
- 同步客户端集成文档：Linux / Windows 都补齐 `UserPromptSubmit` 通道、Grok 的 `SessionStart` 顶层 `systemMessage`，以及 Claude / CodeBuddy / Codex / Grok 的最新事件表。
- 系统设置移除「召回测评」tab：召回测评只保留「定时任务 → 召回测评」的开关、参数、立即运行和执行记录，结果改从 `/dashboard/eval-recall` 接口读取；定时任务页去掉「最近一次」列和调整弹窗里的「最近一次」区块。
- 定时任务执行记录的「时间」改为完整年月日 + 时分；「审核归档」补上「下次」运行时间（按 5 分钟清扫间隔估算，TTL 关闭时不显示）。
- 仪表盘新增「智能诊断」：答案级评测（冻结题面检索后作答 + 裁判，附来源 id 和诊断）、检索缺口聚类（读 `retrieval_gap`，可回退规则分组）、冲突与失效建议（待审近重 + 跨层相近对，人工确认后才可标失效）。三项默认关闭，写 `data/eval-answer/`、`data/gap-clusters/`、`data/conflicts/`；新增 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review` 和 `POST /dashboard/conflict-review/decide`，定时任务页新增同名开关与执行记录。

## v0.0.1 — 2026-12-15

开源首个版本。
