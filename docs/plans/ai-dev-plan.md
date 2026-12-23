# AI 能力开发计划

截至 2026-12-23（2026-12-21 的排期结论之后新增的第 6、7、8 项及第 1–6 项 AI 候选能力，均已开发并部署到 NAS 正式环境，默认关闭）。按可行性结论排期，一次只做一项。落地前确认默认开关、兼容性和评测方案。明确先不做的项在 [remaining.md](remaining.md)。未排期功能与后续方向在 [new-features.md](new-features.md)。

## 前置

前置三项已于 2026-12-20 完成：正式环境存量近重 85 对待审已按预审结果处理完（合并 78 对、驳回 7 对，待审 0）、热检索 `timing` 计量与写入剩余等待计量均已结项。对正式库执行近重处理前仍需在当次对话里明确同意；不整批自动合并，不物理删除。

现网基线（2026-12-19）：集合 `ai-memory-v5` 约 2700 条；hybrid 热检索约 288 ms；冷查询 `embed_ms` 中位约 617 ms；召回 `recall@5 0.950`、`top1 0.635`。`memory_search` 不调对话模型。

## 已落地并部署（2026-12-20）

本轮 1–3 的产品代码已落地并部署（默认关闭）：仪表盘新增「智能诊断」（`/diagnostics`），含答案级评测、检索缺口聚类、冲突与失效建议三页；接口为 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review`，人工决定走 `POST /dashboard/conflict-review/decide`；定时任务页新增同名三项。报告只写 `data/eval-answer/`、`data/gap-clusters/`、`data/conflicts/`，不改召回标尺、不改默认检索链路，`supersede` / `stale` 只有人工确认才标失效侧。用例见 `tests/test_eval_answer.py`、`tests/test_gap_clusters.py`、`tests/test_conflict_review.py`。

## 已开发，模型已拷贝并完成离线评测（2026-12-21）

第 4、5 项产品代码已完成：本地 ONNX 重排（`AI_MEMORY_ONNX_RERANK*`，hybrid 只重排 RRF 前 20 条，失败/超时回退原排序，`timing` 增 `rerank_ms`；离线评测 `scripts/eval-rerank.py`）与本地注入标记（`AI_MEMORY_INJECTION_WRITE` / `_SEARCH`，只标记不拒绝不改写，记录落 SQLite `injection_mark`，`GET /dashboard/injections` 和「智能诊断 → 注入标记」可回看并可显式送审；样例评测 `scripts/eval-injection.py`）。模型已拷到 NAS，离线评测已跑完。本地 ONNX 重排未过 1000 ms 门槛；DashScope `qwen3.7-text-rerank` 过了门槛，NAS 现网已打开该重排。注入标记开关仍默认关闭。用例见 `tests/test_local_rerank.py`、`tests/test_injection_guard.py`。

第二批产品代码已落地（默认关闭）：ONNX 预热、`memory_health.onnx` 健康状态、`/metrics` 的 ONNX/简报指标和「智能诊断 → 重排评测 / 注入评测」；查询改写（`AI_MEMORY_QUERY_REWRITE*`，`rewrite` / `hyde` / `multi`）与消融评测（`app/rewrite_eval.py`、`GET/POST /dashboard/rewrite-eval`、定时任务 `rewrite_eval`、页面「改写评测」）；`memory_brief` 压缩（`AI_MEMORY_BRIEF_COMPRESS*`）与质量评测（`scripts/eval-brief-compress.py`、`GET /dashboard/brief-compress-eval`、页面「简报压缩」）；技能草稿 LLM 增强（`AI_MEMORY_SKILL_DRAFT_LLM*`，失败回退原文草稿）。所有配置在「系统设置 → 应用配置 → 运行时开关」对应分组修改，保存后热生效。用例见 `tests/test_small_llm.py`、`tests/test_onnx_observability.py`、`tests/test_query_rewrite.py`、`tests/test_brief_compress.py`、`tests/test_rewrite_eval.py`、`tests/test_skill_drafts_llm.py`、`tests/test_brief_eval.py`、`tests/test_rerank_remote.py`；安全扫描修复回归见 `tests/test_security_scan_fixes.py`。NAS 已用真实题面跑过 `scripts/eval-rewrite.py` 并记入评测记录；首次是每题都改写的消融，2026-12-21 部署收尾后已按产品路径重跑：baseline 0.945/0.805，rewrite 0.950/0.810、hyde 0.955/0.810、multi 0.945/0.805，改写增益最多 2 题但弃答误返回增加，查询改写继续默认关闭，详见 [eval-history.md](../testing/eval-history.md)。

## 2026-12-21 收尾（已完成）

在第二批基础上完成：重排保留完整 MMR 池、冲突归档报告与撤回、查询改写评测对齐与检索开关记录、评测回归门禁与告警、Semgrep 规则进 CI、统一 LLM 调用观测、注入评测定时任务、缺口聚类人工草稿。对应测试见 `tests/test_rerank_mmr_pool.py`、`tests/test_conflict_review.py`、`tests/test_eval_regression.py`、`tests/test_llm_observe.py`、`tests/test_semgrep_rules.py`、`tests/test_injection_eval.py`、`tests/test_gap_cluster_drafts.py`。

## 已开发并部署（2026-12-23，第 1–6 项，默认关闭）

第 1 项「事实一致性校验」的代码已落地（默认关闭，已部署到 NAS 正式环境）：后台任务逐条核对 `source=distilled_fact` 的失败事实与来源原文，原文子串一致直接通过，否则调对话模型（任务名 `fact_audit`，可分流到本地小模型）给支持分数；疑点在写锁内标 `fact_audit=suspect` 并向审核队列写一条 `tool=fact_audit` 待审行，不改正文、不隐藏、不删除。报告落 `data/fact-audit/`，新增「智能诊断 → 事实校验」只读页与 `GET/POST /dashboard/fact-audit`；审核页来源「事实校验」采纳清标记并记 useful、驳回保留标记并记 wrong，`fact_audit` 待审行不受审核门禁影响。定时诊断任务的报告归档、状态、线程与时钟生命周期抽到公共层 `app/advisory_task.py`，`tag_suggest` / `entity_align` / `pii_suggest` 的接口包装也复用同一套 dashboard helper。开关 `AI_MEMORY_FACT_AUDIT` / `AI_MEMORY_FACT_AUDIT_INTERVAL` / `AI_MEMORY_FACT_AUDIT_LIMIT`（默认 false / 86400 / 30）。用例见 `tests/test_fact_audit.py`。

第 2 项「检索参数自 tuning 建议」的代码也同期落地（默认关闭，已部署到 NAS 正式环境）：后台任务读取冻结题面 `data/eval-questions.json`，以当前运行时值为基线，对 `rrf_k` / `rrf_w_dense` / `rrf_w_bm25` / `rrf_w_entity` / `mmr_lambda` / `abstain_cosine_min` 做单因子扫描，复用 `scripts/eval-recall.py` 的 hybrid 打分路径；推荐项需通过回归门禁且优于基线，报告落 `data/tuning-suggest/`，新增「智能诊断 → 参数调优」页与 `GET/POST /dashboard/tuning-suggest`；人工 `action=apply` 才把参数写入 `retrieval` profile 并经现有热生效路径重载，`action=revert` 可回滚。开关 `AI_MEMORY_TUNING_SUGGEST` / `_INTERVAL` / `_LIMIT`（默认 false / 86400 / 8）。用例见 `tests/test_tuning_suggest.py`。

第 3 项「缺口驱动主动提问」的代码也同期落地（默认关闭，已部署到 NAS 正式环境）：后台任务读取最新缺口聚类报告，按簇大小取前 N 个簇，调用当前对话模型（任务名 `gap_questions`，可分流小模型）生成 1–3 个可直接问用户的问题，附主题、代表查询、补充建议与原始缺口行 id；问题与理由过凭证与 PII 检查；成功结果按簇签名缓存到 `data/gap-questions/cache.json`，重复运行得到相同问题；报告落 `data/gap-questions/`，新增「智能诊断 → 缺口提问」只读页与可复制的 Markdown 导出、`GET/POST /dashboard/gap-questions`；不写记忆、不接 Qdrant、不改检索链路。开关 `AI_MEMORY_GAP_QUESTIONS` / `_INTERVAL` / `_LIMIT`（默认 false / 86400 / 10），任务清单 `SMALL_LLM_TASK_NAMES` 新增 `gap_questions`。用例见 `tests/test_gap_questions.py`。

第 4 项「Git 变更决策接入」的代码也同期落地（默认关闭，已部署到 NAS 正式环境）：新增 MCP 工具 `memory_import_git(commits, project=None, dry_run=False)`，接收客户端提供的 commit 消息 / diff 摘要 JSON，渲染后通过共用层 `app/import_support.py`（`provenance_writer=import`）交给 `memory_absorb`，事实进 staging 和审核队列；服务端不拉取仓库，dry-run 只计数，单条失败跳过，一次最多 50 条；`transcript_import` 同步改为复用 `import_support`。开关 `AI_MEMORY_GIT_IMPORT`（默认 false，运行时开关「记忆与检索」可热切换）。用例见 `tests/test_git_import.py`。

第 5 项「scope 级知识全景」的代码也同期落地（默认关闭，已部署到 NAS 正式环境）：新增只读 MCP 工具 `memory_digest(project=None, include_global=True, limit=80, refresh=False)`，从 scope 记忆和可选 Graphiti 实体生成带 `memory_ids` 引用的 summary / decisions / pitfalls / environment / entities，条目过凭证与 PII 检查；缓存键含 `rt.cache_epoch()`（随 `_invalidate_brief_cache` 自增），受 `AI_MEMORY_DIGEST_TTL`（默认 300 秒）限制；关闭、记忆不足、模型或解析失败时回退 `memory_brief` 并带 `fallback=true` / `digest_reason`。开关 `AI_MEMORY_DIGEST`（默认 false，运行时开关「记忆与检索」），任务名 `digest` 可分流小模型；`access_tokens._READ` 已加入 `memory_digest`。用例见 `tests/test_memory_digest.py`。

第 6 项「跨项目经验迁移建议」的代码也同期落地（默认关闭，已部署到 NAS 正式环境）：后台任务扫描带标签的项目 scope 可见记忆，按共享标签 Jaccard 分数（≥0.34）找跨项目来源-锚点对，调对话模型（任务名 `cross_scope`，可分流小模型）判断是否建议迁移并给理由；报告落 `data/cross-scope/`，建议累计在 `suggestions.json`；新增「智能诊断 → 跨项目迁移」页、`GET/POST /dashboard/cross-scope` 与 `POST /dashboard/cross-scope/decide`；采纳先校验来源未变，再以 `staged=true`、`source=cross_scope` 写入目标项目并写 `tool=cross_scope` 待审行，撤回在审核确认前删除候选；审核页来源新增「跨项目迁移」。开关 `AI_MEMORY_CROSS_SCOPE` / `_INTERVAL` / `_LIMIT`（默认 false / 86400 / 20）。用例见 `tests/test_cross_scope.py`。

## 约束

- 新增能力默认关闭，或只在后台 / 低置信场景触发。
- 写入链路不同步调用 LLM。
- 涉及写操作的 AI 建议必须先进入人工确认或审核流程，可审计、可回滚。
- 不替换现有 RRF / MMR / 弃答门槛，不换嵌入模型和端点，不把 Granian `workers` 加到 1 以上。
- 不建会话记忆层。会话结束抽候选记忆已经由 hook 调用 `memory_absorb`，低信誉进 staging。
- 评测题面和报告只存服务器 `data/`，不进仓库。对外质量口径仍以现有召回协议为准。
- 所有模型调用要有超时、失败回退和可观测指标（耗时、命中率、成本）。
- 产品代码与用例分步推进：需要后补的用例先列清单，按清单生成后直接进 `tests/`，并同步 [tests.md](../testing/tests.md) 的落点；清单完成后删除。
- 对外行为变化同步更新 [usage.md](../guides/usage.md) 和运维文档。
- 不提交、不部署，除非当次对话明确要求。

## 已开发并部署（2026-12-23）

### 6. 自动标签与类别纠正

代码与用例已完成，2026-12-23 21:51 已部署到 NAS 正式环境（默认关闭）。后台任务扫描未打标签的可见记忆，调用当前对话模型给出 1 到 5 个标签建议和分类纠正，建议写入 `data/tag-suggest/`（`latest.json`、归档报告与累计未决列表 `suggestions.json`），决定记在 `decisions.json`；不写记忆正文、不改检索链路、不进写入同步路径。

- **默认**：`AI_MEMORY_TAG_SUGGEST` 默认关闭，间隔 `AI_MEMORY_TAG_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮上限 `AI_MEMORY_TAG_SUGGEST_LIMIT`（默认 30，范围 1–200）；可在「定时任务 → 标签与类别建议」修改。
- **跳过**：私密、已失效、核心槽、日终摘要、文档块和已有标签的记忆；同一文本签名见过或已有决定的记忆不再重复调用模型，模型失败的不标记已见，下一轮重试。
- **仪表盘**：「智能诊断 → 标签建议」读 `GET /dashboard/tag-suggest`（`?report=<归档文件名>` 看历史报告），「生成标签建议」走 `POST /dashboard/tag-suggest`（`action=run` 或 `save`）；采纳 / 忽略 / 撤回走 `POST /dashboard/tag-suggest/decide`。采纳在写锁内置 `tags` / `category` 并重挂图谱 category、失效 brief 缓存，键不存在时撤回会删掉该键而不是写回空值；采纳和撤回都写 `memory_audit`（`tag_suggest_accepted` / `tag_suggest_revoked` / `tag_suggest_dismissed`，tool 为 `tag_suggest`）。记忆正文变化、已失效或标签分类已被改动时拒绝采纳 / 撤回。
- **用例**：`tests/test_tag_suggest.py`；`tests/test_schedules_api.py` 的任务清单同步新增 `tag_suggest`。

### 7. 实体对齐建议

代码与用例已完成，2026-12-23 21:51 已部署到 NAS 正式环境（默认关闭）。后台任务用固定只读 Cypher 读取 Graphiti 实体名与摘要，先用名称规则（包含、分词重叠、公共前缀、相似度 ≥0.75）筛出候选对，再调用当前对话模型判断是否同义 / 缩写 / 别名；建议累计写入 `data/entity-align/`（`suggestions.json`、`latest.json`、归档 `entity-align-*.json` 与 `decisions.json`），不自动合并实体、不改图，也不物理删除。

- **默认**：`AI_MEMORY_ENTITY_ALIGN` 默认关闭，间隔 `AI_MEMORY_ENTITY_ALIGN_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_ENTITY_ALIGN_LIMIT`（默认 20 对，范围 1–100）；可在「定时任务 → 实体对齐建议」修改。
- **跳过**：已有别名的名字、已有决定的建议对、相同文本签名的已见对；模型返回 `ignore` 或无法确认时标记已见。模型失败或返回无法解析记入 `failures` 且不标记已见，下一轮重试；图库未配置或不可用时整轮失败并记执行日志。
- **仪表盘**：图谱页「AI 对齐建议」读 `GET /dashboard/entity-align`（`?report=<归档文件名>` 看历史报告），「生成对齐建议」走 `POST /dashboard/entity-align`（`action=run` 或 `save`）；采纳 / 忽略 / 撤回走 `POST /dashboard/entity-align/decide`。采纳只调用 `entity_admin.save_alias` 写 `entity_alias`（别名已指向其他实体或已指向该规范名时拒绝），撤回恢复原别名（原来没有则删除该别名行）；采纳、忽略、撤回都写 `entity_audit`（`entity_admin.record_audit` / `list_audit`，`GET /dashboard/entities` 返回最近 30 条 `audits`），不调 `merge_entities`，图和检索结果不受影响。
- **用例**：`tests/test_entity_align.py`；`tests/test_schedules_api.py` 的任务清单同步新增 `entity_align`。

### 8. PII 脱敏与 `private` 建议

代码与用例已完成，2026-12-23 21:51 已部署到 NAS 正式环境（默认关闭）。两条线互不自动改写已有正文：

- **PII 脱敏**：`policy` 新增 `PII_RULES` / `pii_spans` / `contains_pii`（邮箱 `email`、手机号 `phone`、证件号 `id_card`），与凭证规则分开记 kind；运行时开关 `AI_MEMORY_PII_REDACT` 默认关闭，打开后 `policy.screen(..., pii=True)` 把 PII 并入同一趟脱敏，仍用 `[REDACTED:种类]` 与 `secret_ref` 指针约定，`reject` / `allow` / `regex` / `model` / `both` 语义不变。Guard 新增 `detect_pii`，本地模型带 `PII_MODEL_KINDS` 标签时一并识别；默认模型只出 `common_secret`，不因开关改变。配置在「运行时开关 → 记忆与检索 → PII 脱敏」，保存后热生效。
- **隐私建议**：后台任务 `pii_suggest` 用正则扫描项目范围内未隐藏、非 private、非核心槽、非摘要/文档的可见记忆，命中后只往审核队列写一条 `tool=pii` 的待审行（`data/pii-suggest/` 留存报告，只记 memory id 与各类命中次数，不落正文和命中值）；默认关闭，`AI_MEMORY_PII_SUGGEST` / `AI_MEMORY_PII_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400） / `AI_MEMORY_PII_SUGGEST_LIMIT`（默认 30，范围 1–200），可在「定时任务 → 隐私建议」修改，另有 `GET/POST /dashboard/pii-suggest`（`action=run|save`，`?report=` 看历史报告）。审核页来源筛选新增「隐私建议」：采纳由 `review_api._decide_pii` 在写锁内给该记忆写 `sensitivity=private`（缺少到期日时补默认 90 天）并记 `pii_private_accepted` 审计，没有项目范围或已失效的记忆被拒绝；驳回只改队列状态并记 `pii_private_rejected`；`tool=pii` 的行不进入审核门禁 `held_ids`，待审时不会把记忆移出检索。
- **用例**：`tests/test_pii.py`；`tests/test_schedules_api.py` 的任务清单同步新增 `pii_suggest`。

> 2026-12-23 的三项已排期项（第 6、7、8 项）至此全部开发并部署完成，当前没有待排期项。

## 后面再排

这些项可以做，但不进本轮：

1. **多模态文档**：现网还没配 parser 档案和 `doc_dir`。Markdown 增量同步已经可用。以后按格式逐类接入 PDF、Word、HTML、代码和 OCR；`source=document` 仍不蒸馏，文档块不走版本链；单文件失败不影响其他文件。

已完成并保留在历史记录里的：查询改写、技能草稿增强、`memory_brief` 压缩、本地小模型 provider（见上方已落地说明和 [usage.md](../guides/usage.md)）。本地小模型已支持 `provider=onnx` 的进程内解码（100–200MB 级 int8 模型无需 llama.cpp/Ollama）和 `provider=openai` 的本地 OpenAI 兼容端点，后台任务按比例分流并支持失败回退。

## 本轮不做

- 用对话模型做检索重排。
- 把查询改写、重排或注入拦截放进默认热路径。
- 重做会话结束抽候选记忆。
- 更换现网嵌入模型或端点。
- 自动合并近重、自动采纳候选、物理删除。
- 为这些能力加 Granian worker 或拆检索进程。
