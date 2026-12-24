# 待生成：审核 LLM 复核、分类置信度、分类自动应用、AI 决策汇总

本清单只列还没写进 `tests/` 的行为。生成用例时不要改产品代码。解释器 `.venv/bin/python`。假对象沿用 `tests/fakes.py` 的 `World` / `FakeQdrant` / `FakeLLM`，把报告目录和 `rt.BACKUP_HISTORY_DB` 指到 `tmp_path`，并隔离 `AI_MEMORY_SECRETS_PATH` / `AI_MEMORY_SECRETS_KEY_FILE` / `AI_MEMORY_SECRETS_OVERLAY`。不连真 Qdrant，不调真对话模型，不读仓库 `data/`。不要为了让旧断言变绿去改产品代码。

建议落点：`tests/test_review_triage_job.py`、`tests/test_auto_apply.py`、`tests/test_cross_scope.py`、`tests/test_dedupe_review.py`、`tests/test_conflict_review.py`、`tests/test_entity_align.py`、`tests/test_schedules_api.py`、`tests/test_runtime_switches.py`、`tests/test_schedule_plan.py`、`tests/test_scheduler.py`。AI 决策汇总可新建 `tests/test_ai_decision.py`。前端契约可放现有诊断页测试，或只断言 `web/src/pages/DiagnosticsPage.tsx` 含 `ai-decision` 与 `loadAiDecision`。

现有用例里仍有这些断言未同步，生成时改断言，不要改产品：

- `tests/test_schedules_api.py::test_all_eight_jobs_are_listed` 的任务清单还没有 `ai_decision`。
- `tests/test_schedules_api.py::test_each_job_carries_its_own_knobs` 的自动分类字段还没有 `triage_llm_review` / `triage_llm_limit` / `triage_llm_batch` / `triage_llm_timeout_ms`。
- `tests/test_entity_align.py` 里 `decide(review_sid, "accepted")["ok"] is False`：现在 `review` 建议也可以确认别名。
- `tests/test_conflict_review.py::test_diagnostics_page_contract_for_conflict_panel` 仍断言 `<th>两侧</th>` 和 `item.decision ? null : (`。当前冲突表头是「动作 / 来源 / 建议 / 理由 / 状态 / 操作」，操作列是 `{item.decision ? (`。HEAD 上这两处字符串已经不在页面里，不是本批 AI 决策汇总面板引入的。
- `tests/test_conflict_review.py::test_diagnostics_page_history_and_revoke_contract_keeps_existing_actions` 同样还在断言 `item.decision ? null : (`。

## 1–2. 审核队列 LLM 复核与置信度

- [ ] `AI_MEMORY_TRIAGE_LLM_REVIEW` 默认关。关闭时 `review_triage_job.run` 不调模型，报告记录没有 `confidence_source=llm`，自动处置与现在一致。
- [ ] 打开后，规则仍先分桶；只有 `hold`、以及非 `absorb`/`pii`/`fact_audit` 且置信度空或低于 `AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE` 的 `suggest` 进入模型。安全工具 `suggest` 和已达门槛的行不送模型。
- [ ] 假模型按批返回 `{items:[{memory_id,bucket,confidence,reason}]}`。命中行改写 `bucket`/`reason`/`confidence`，并写 `confidence_source=llm`、`rule_bucket`、`rule_reason`、`llm_model`、`llm_prompt_version=triage-v1`。
- [ ] 模型超时、抛错、或 JSON 无法解析时，该批保留规则 `bucket`/`reason`，整轮不中断，`llm.failed` 计数增加。
- [ ] 模型 `reason` 含密钥或 PII 时该字段被清空，不把原文写进报告。
- [ ] 每轮最多 `TRIAGE_LLM_LIMIT` 条，每批最多 `TRIAGE_LLM_BATCH` 条。
- [ ] LLM 改写后的 `accept`/`reject`/`suggest` 只有 `confidence >= TRIAGE_SUGGEST_CONFIDENCE` 且该行不是核心槽 / 受保护 / 私密时才自动 `review_api.decide()`。低于门槛留 pending。
- [ ] 核心槽 / 受保护 / 私密的 `suggest` 即使是安全工具也不自动接受。
- [ ] LLM 自动接受 / 驳回各写一条 `memory_audit`：`triage_llm_accepted` / `triage_llm_rejected`，tool 为 `triage`。
- [ ] 报告 Markdown 表含置信度和来源列。同一批待审在模型答案不变时重复运行，桶和置信度可对照。
- [ ] 定时任务页自动分类字段含 LLM 开关、每轮条数、每批条数、超时毫秒；运行时开关「审核队列」能保存这些字段并热生效。

## 3. 分类自动应用

- [ ] `apply_pending(..., on=True)` 在总开关 `ADVISORY_AUTO_APPLY` 关闭时仍执行；`on=None` 时仍跟总开关。
- [ ] `AUTO_APPLY_CROSS_SCOPE` 默认关。打开后，分数 `>= AUTO_APPLY_CROSS_SCOPE_CONFIDENCE` 的建议经 `cross_scope.decide(..., "accepted")` 写成 staging；低于门槛保持 pending。失败的自动应用保持 pending，不重试。
- [ ] `AUTO_APPLY_DEDUPE` 默认关。打开后，仅 `action=merge`、有 `keep_id`、余弦 `>= AUTO_APPLY_DEDUPE_COSINE`、两侧都不是核心槽 / 受保护 / 私密时才合并。`dismiss`/`review` 不自动合并。`decide(..., "revoked")` 被拒绝。
- [ ] 近重预审报告给每条建议补 `suggestion_id`、`left_id`、`right_id`、`cosine`；决定写 `data/dedupe/pre-review-decisions.json`。
- [ ] `AUTO_APPLY_CONFLICT` 默认关。打开后，仅 `supersede`/`stale`、分数达标、失效侧不是核心槽 / 受保护 / 私密时才自动确认。`conflict`/`duplicate`/`review` 不自动失效。
- [ ] 实体对齐 `review` 行现在带 `alias_name`/`canonical_name`（较长名为规范名）和名称相似度 `score`。`decide(review, "accepted")` 可写别名。
- [ ] 总开关打开时实体对齐仍只自动应用 `alias`。`AUTO_APPLY_ENTITY_REVIEW` 打开后，有名字且 `score` 达标的 `review` 才自动确认。
- [ ] 四个分类开关互相独立，也独立于总开关。核心槽 / 受保护 / 私密记忆不会被这四类自动失效或合并。
- [ ] 运行时开关「审核队列」能保存这四类开关和门槛。

## 4. AI 决策汇总

- [ ] `AI_MEMORY_AI_DECISION` 默认关。`maybe_due` 在关闭时不跑。
- [ ] `collect()` 读 triage `latest.json`，以及标签 / 实体 / 跨项目的累计建议、近重预审 `latest.json`、冲突 `latest.json`。每条有 `item_id`、`source`、`source_id`、`memory_ids`、`report`。
- [ ] 分类 `reject`、标签、实体别名、跨项目 staging 为低影响；分类 `accept`/`suggest`/`hold`、冲突 `supersede`/`stale`/`duplicate`、近重 `merge` 为高影响。
- [ ] 打开任务后，只有低影响、置信度 `>= AI_MEMORY_AI_DECISION_CONFIDENCE`、未决定、且记忆不是核心槽 / 受保护 / 私密的项才自动处理。高影响项即使高置信也只进清单，不调用合并或失效。
- [ ] 缺置信度的项保持待复核。已有决定的项不再自动处理。
- [ ] 自动处理走 `review_api.decide` 驳回，或 `tag_suggest` / `entity_align` / `cross_scope` 的 `decide(..., "accepted")`。失败记 `error`，保持待复核。
- [ ] 每轮最多自动处理 `AI_MEMORY_AI_DECISION_LIMIT` 条。报告 `meta` 含 `model`、`prompt_version=ai-decision-v1`、`applied`/`held`/`failed`。
- [ ] 任务不改写各任务自己的自动应用开关。
- [ ] `GET /dashboard/ai-decision` 返回清单；`POST {"action":"run"}` 立即汇总。页面「智能诊断 → AI 决策汇总」只读，没有逐条写入按钮。
- [ ] `GET /dashboard/schedules` 含 `ai_decision`，字段为间隔、每轮上限、置信度门槛。`schedule_plan.PRIORITY` 里 `ai_decision` 在 `cross_scope` 之后。
- [ ] 同一批源报告重复运行，清单条目可对照；第二次已处理项不再次写入。

## 前端

- [ ] `web/src/pages/DiagnosticsPage.tsx` 有 `ai-decision` 标签「AI 决策汇总」，表格列出来源、动作、影响、置信度、理由，详情能看到源 id、记忆 id 和源报告路径。
- [ ] `npx tsc -b` 与 `npx oxlint` 在 `web/` 通过。本清单阶段不要求浏览器点选。
