# 定时任务结果 AI 自动化需求（2026-12-24 盘点）

截至 2026-12-24。承接 [ai-requirements.md](ai-requirements.md) 已上线的诊断能力，讨论「定时任务产出的结果能否更大程度交给 AI 处理」。4 项需求均已于 2026-12-24 开发、部署到 NAS 并在正式环境开启（代码默认仍关闭，现网通过运行时开关打开），本文件保留目标、护栏与验收口径；待生成用例见 [2026-12-24-pending-ai-automation.md](../testing/2026-12-24-pending-ai-automation.md)，明确先不做的项在 [remaining.md](remaining.md)，已上线行为以代码和 [usage.md](../guides/usage.md) 为准。

## 已落地的基础（2026-12-24）

- 审核队列自动分类（`app/review_triage_job.py`）范围扩到 `reject,accept,suggest`，新增置信度门槛 `AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE`（默认 0.6）。`absorb` / `pii` / `fact_audit` 属安全工具，直接自动接受；其他工具需 `provenance_confidence` 达门槛。
- 建议自动应用总开关 `AI_MEMORY_ADVISORY_AUTO_APPLY`（代码默认关，NAS 正式环境已开），共享入口 `app/auto_apply.py`，经各任务自己的 `decide()` 落库：标签 / 类别建议全量自动应用，实体对齐只自动应用 `action == "alias"`。
- 定时报告改滚动归档 `app/report_archive.py`（append-only JSONL，`latest.json` 保留当前副本），全量保留历史并支持存量迁移。

## 实测基线（NAS，2026-12-24 20:22 那轮）

- 199 条待审：`suggest` 197、`hold` 2；工具分布 `absorb` 181、`pii` 13、`distill` 3、`fact_audit` 2。
- 199 条的 `provenance_confidence` 全为空，所以置信度门槛当前几乎不起作用，实际兜底的是安全工具白名单。
- 规则侧（`app/review_triage.py`，纯规则、不调模型）极少产出 `accept` / `reject`：`accept` 只给日终摘要（`enters_search=false`），`reject` 只给点已消失 / 已隐藏 / 命令或路径行 / 过短 / 重复；语义近重（Jaccard 0.65–0.85）与长文本落 `hold`。
- 结论：量已覆盖约 98%，语义判断仍为 0，这是下面 4 项需求的出发点。

## 约束（沿用 ai-requirements.md / ai-dev-plan.md）

- 新增能力默认关闭，或只在后台 / 低置信场景触发。
- 写入链路不同步调用 LLM。
- 涉及写操作的 AI 决策必须可审计、可回滚，且经现有 `decide()` / `memory_feedback()` 路径，不让模型直接改点。
- 不替换现有 RRF / MMR / 弃答门槛，不换嵌入模型和端点，不把 Granian `workers` 加到 1 以上。
- 所有模型调用要有超时、失败回退和可观测指标（耗时、命中率、成本）。
- 评测题面和报告只存服务器 `data/`，不进仓库。
- 不提交、不部署，除非当次对话明确要求。

## 护栏（4 项共用）

- 自动 `accept` 会清 staging 进默认检索，影响最大；`reject` 不删点、不写 `invalid_at`。
- 核心槽、受保护记忆、私密记忆不可被自动失效、合并或改写。
- 模型失败、超时、JSON 解析失败一律回退规则结论或 `hold`，不猜测执行。
- 批量调用 + 每轮条数上限 + `AI_MEMORY_SMALL_LLM_TASKS` 小模型分流，控制延迟与 token 成本。
- AI 的 model、prompt 版本、reason 与置信度写进报告与审计，便于追溯与回滚。

## 1. 审核队列语义疑难项 LLM 复核（建议先做）

**状态**：已开发、部署并在 NAS 正式环境开启（2026-12-24，代码默认关）。

- **目标**：把规则看不清的行交给模型判断，让 `hold` 与非白名单 `suggest` 不再只能靠人读。
- **范围**：
  - 规则先筛（保持可复现、可逐行审计），只把 `hold` 与未达门槛的 `suggest` 批量送对话模型，任务名 `triage`，输出 `{bucket, confidence, reason}`。
  - `confidence` 达 `AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE` 才自动调 `review_api.decide()`，否则留人工；模型失败回退规则结论。
  - 每轮条数上限与超时可配；报告与审计记录模型给出的理由。
- **默认**：新开关 `AI_MEMORY_TRIAGE_LLM_REVIEW` 默认关；关闭时行为与现在完全一致。
- **做法**：复用 `app/llm_observe.invoke` 与 `app/ai_diagnostics.chat` / `parse_object`；不新增写入通道，不改检索链路。
- **验收**：同一批待审重复运行结论可对照；自动接受 / 驳回审计完整；开关关闭时结果与现状一致；失败与超时只降级不中断整轮。

## 2. 待审行 AI 置信度打分

**状态**：已开发、部署并在 NAS 正式环境开启（2026-12-24，随第 1 项开关，代码默认关）。

- **目标**：补上当前几乎恒为空的 `provenance_confidence`，让置信度门槛真正生效，自动化激进度可无代码调节。
- **范围**：
  - 与第 1 项同一次模型调用里产出 `confidence`，写进 triage 报告记录（沿用现有 `confidence` 字段）。
  - 门槛沿用 `AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE`；调高到 0.8 等只改配置即可收紧自动化范围。
  - 缺模型结论时保持为空，行为等同现在（安全工具白名单仍兜底）。
- **默认**：随第 1 项开关启用；不单独新增写路径。
- **做法**：不新增表结构，只补报告字段与日志。
- **验收**：报告里每行有置信度与来源；阈值调整后自动处置数量按预期变化；无模型时行为不变。

## 3. 扩大建议自动应用的安全范围

**状态**：已开发、部署并在 NAS 正式环境开启（2026-12-24，四类逐类开关全开，代码默认关）。

- **目标**：把 `app/auto_apply.py` 从标签 / 实体别名扩展到其他低风险建议，减少人工点击。
- **范围**（每类单独开关 + 门槛，全部默认关）：
  - `cross_scope` 采纳：本来就是 staging 写入，不直接进检索，风险最低。
  - `dedupe_review`：AI 预审给 `merge`、余弦高、两侧都不是核心槽 / 受保护记忆的候选自动合并。
  - `conflict_review` 的 `supersede` / `stale`：保留核心槽与受保护记忆护栏，只在高置信时放行。
  - `entity_align` 的 `review` 类建议。
- **默认**：全部默认关；沿用各任务 `decide()` 原有校验与审计，失败的自动应用保持 pending 不重试。
- **做法**：复用 `auto_apply.apply_pending` 的 `safe` 谓词与既有决定 / 审计文件，不改各任务判定逻辑。
- **验收**：每类开关独立生效；核心槽 / 受保护 / 私密记忆不被自动失效或合并；采纳 / 忽略 / 撤回审计完整可回滚。

## 4. 统一「AI 决策汇总」定时任务

**状态**：已开发、部署并在 NAS 正式环境开启（2026-12-24，代码默认关）。

- **目标**：把「逐条点」变成「一次复核几条」：一个任务汇总所有诊断结果，按统一置信度批量决策，只把低置信或高影响项留给人。
- **范围**：
  - 新定时任务读取各诊断任务的 `latest.json` 与滚动归档（`app/report_archive.py`），产出统一决策批次与一份待复核清单。
  - 决策仍经各任务 `decide()`；报告记录模型、理由、置信度与执行结果。
  - 清单在仪表盘只读展示，不新建写入通道。
- **默认**：任务默认关；不覆盖各任务自己的自动应用开关。
- **做法**：复用滚动归档与现有报告读取接口；不重复实现各任务判定。
- **验收**：清单可追溯到源报告与记忆 id；同一批结果重复运行结论可对照；高影响项（清 staging、失效、合并）不被静默执行。

## 当前状态

- 已开发并部署到 NAS（2026-12-24 22:28）：自动分类范围扩到 `suggest`、置信度门槛、建议自动应用总开关、滚动归档，以及第 1–4 项产品代码；代码默认关闭。
- 2026-12-24 22:44 在 NAS 正式环境开启全部开关并通过配置接口热生效：`triage_llm_review`、`advisory_auto_apply`（原已开）、`auto_apply_cross_scope` / `dedupe` / `conflict` / `entity_review`、`ai_decision`。`ai_decision` 按间隔 86400 秒与错峰 +1 小时 50 分钟排入次日凌晨。待生成用例见 [2026-12-24-pending-ai-automation.md](../testing/2026-12-24-pending-ai-automation.md)。
- 多模态文档接入不在考虑范围；重排模型持续微调暂不排期（见 [ai-requirements.md](ai-requirements.md) 第 7 项）。
