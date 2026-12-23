# AI 能力开发计划

截至 2026-12-23（2026-12-21 的排期结论之后新增第 6、7、8 项，均已开发并于 2026-12-23 21:51 部署到 NAS 正式环境，默认关闭）。按可行性结论排期，一次只做一项。落地前确认默认开关、兼容性和评测方案。明确先不做的项在 [remaining.md](remaining.md)。未排期功能与后续方向在 [new-features.md](new-features.md)。

## 前置

前置三项已于 2026-12-20 完成：正式环境存量近重 85 对待审已按预审结果处理完（合并 78 对、驳回 7 对，待审 0）、热检索 `timing` 计量与写入剩余等待计量均已结项。对正式库执行近重处理前仍需在当次对话里明确同意；不整批自动合并，不物理删除。

现网基线（2026-12-19）：集合 `ai-memory-v5` 约 2700 条；hybrid 热检索约 288 ms；冷查询 `embed_ms` 中位约 617 ms；召回 `recall@5 0.950`、`top1 0.635`。`memory_search` 不调对话模型。

## 已落地并部署（2026-12-20）

本轮 1–3 的产品代码已落地并部署（默认关闭）：仪表盘新增「智能诊断」（`/diagnostics`），含答案级评测、检索缺口聚类、冲突与失效建议三页；接口为 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review`，人工决定走 `POST /dashboard/conflict-review/decide`；定时任务页新增同名三项。报告只写 `data/eval-answer/`、`data/gap-clusters/`、`data/conflicts/`，不改召回标尺、不改默认检索链路，`supersede` / `stale` 只有人工确认才标失效侧。用例见 `tests/test_eval_answer.py`、`tests/test_gap_clusters.py`、`tests/test_conflict_review.py`。

## 已开发，模型已拷贝并完成离线评测（2026-12-21）

第 4、5 项产品代码已完成：本地 ONNX 重排（`AI_MEMORY_ONNX_RERANK*`，hybrid 只重排 RRF 前 20 条，失败/超时回退原排序，`timing` 增 `rerank_ms`；离线评测 `scripts/eval-rerank.py`）与本地注入标记（`AI_MEMORY_INJECTION_WRITE` / `_SEARCH`，只标记不拒绝不改写，记录落 SQLite `injection_mark`，`GET /dashboard/injections` 和「智能诊断 → 注入标记」可回看并可显式送审；样例评测 `scripts/eval-injection.py`）。模型已拷到 NAS，离线评测已跑完。本地 ONNX 重排未过 1000 ms 门槛；DashScope `qwen3.7-text-rerank` 过了门槛，NAS 现网已打开该重排。注入标记开关仍默认关闭。用例见 `tests/test_local_rerank.py`、`tests/test_injection_guard.py`。

第二批产品代码已落地（默认关闭）：ONNX 预热、`memory_health.onnx` 健康状态、`/metrics` 的 ONNX/简报指标和「智能诊断 → 重排评测 / 注入评测」；查询改写（`AI_MEMORY_QUERY_REWRITE*`，`rewrite` / `hyde` / `multi`）与消融评测（`app/rewrite_eval.py`、`GET/POST /dashboard/rewrite-eval`、定时任务 `rewrite_eval`、页面「改写评测」）；`memory_brief` 压缩（`AI_MEMORY_BRIEF_COMPRESS*`）与质量评测（`scripts/eval-brief-compress.py`、`GET /dashboard/brief-compress-eval`、页面「简报压缩」）；技能草稿 LLM 增强（`AI_MEMORY_SKILL_DRAFT_LLM*`，失败回退原文草稿）。所有配置在「系统设置 → 应用配置 → 运行时开关」对应分组修改，保存后热生效。用例见 `tests/test_small_llm.py`、`tests/test_onnx_observability.py`、`tests/test_query_rewrite.py`、`tests/test_brief_compress.py`、`tests/test_rewrite_eval.py`、`tests/test_skill_drafts_llm.py`、`tests/test_brief_eval.py`、`tests/test_rerank_remote.py`；安全扫描修复回归见 `tests/test_security_scan_fixes.py`。NAS 已用真实题面跑过 `scripts/eval-rewrite.py` 并记入评测记录；首次是每题都改写的消融，2026-12-21 部署收尾后已按产品路径重跑：baseline 0.945/0.805，rewrite 0.950/0.810、hyde 0.955/0.810、multi 0.945/0.805，改写增益最多 2 题但弃答误返回增加，查询改写继续默认关闭，详见 [eval-history.md](../testing/eval-history.md)。

## 2026-12-21 收尾（已完成）

在第二批基础上完成：重排保留完整 MMR 池、冲突归档报告与撤回、查询改写评测对齐与检索开关记录、评测回归门禁与告警、Semgrep 规则进 CI、统一 LLM 调用观测、注入评测定时任务、缺口聚类人工草稿。对应测试见 `tests/test_rerank_mmr_pool.py`、`tests/test_conflict_review.py`、`tests/test_eval_regression.py`、`tests/test_llm_observe.py`、`tests/test_semgrep_rules.py`、`tests/test_injection_eval.py`、`tests/test_gap_cluster_drafts.py`；当前没有待生成用例，见 [pending-tests.md](../testing/pending-tests.md)。

## 约束

- 新增能力默认关闭，或只在后台 / 低置信场景触发。
- 写入链路不同步调用 LLM。
- 涉及写操作的 AI 建议必须先进入人工确认或审核流程，可审计、可回滚。
- 不替换现有 RRF / MMR / 弃答门槛，不换嵌入模型和端点，不把 Granian `workers` 加到 1 以上。
- 不建会话记忆层。会话结束抽候选记忆已经由 hook 调用 `memory_absorb`，低信誉进 staging。
- 评测题面和报告只存服务器 `data/`，不进仓库。对外质量口径仍以现有召回协议为准。
- 所有模型调用要有超时、失败回退和可观测指标（耗时、命中率、成本）。
- 产品代码与用例分步推进：需要后补的用例先写到 `docs/testing/YYYY-MM-DD-pending-<english-slug>.md` 并链到 [pending-tests.md](../testing/pending-tests.md)；补测试时按清单生成用例，完成后删除对应待生成条目（当前没有待生成项）。
- 对外行为变化同步更新 [usage.md](../guides/usage.md) 和运维文档。
- 不提交、不部署，除非当次对话明确要求。

## 本轮顺序

### 1. 答案级评测与诊断

- **目标**：补上「检索到了但没答对」的度量。召回评测继续只打 `recall@5` / `top1`。
- **范围**：
  - 独立任务：用现有冻结题面做检索，再对前 K 条调用对话模型作答，并由 judge 打分。
  - 难负例和缺口回归题单独存放，不改冻结题面。
  - 对 `memory_health` 中长期未命中或低质量记忆做摘要诊断，结论附来源记忆 id。
- **默认**：任务默认关闭。仪表盘可手动或定时触发。报告归档，可对比前后版本。
- **做法**：复用现有 LLM 档案和 `data/` 归档方式。答案级分数不写入对外召回标尺，也不改 `scripts/eval-recall.py` 的检索打分路径。
- **验收**：任务可跑通；报告含作答、judge 结论和来源 id；失败可回退；冻结题面的 `recall@5` / `top1` 重跑结果不变。

### 2. 检索缺口聚类

- **目标**：把 `retrieval_gap` 里的空结果和低分查询归纳成知识库缺口，并给出记忆补充建议。
- **范围**：后台任务读取已脱敏的缺口记录，LLM 聚类后只读展示。结果可重复运行、可追溯到原始缺口行。
- **默认**：任务默认关闭。不改默认检索链路，不在 `memory_search` 里改写查询。
- **做法**：查询文本继续走现有凭证脱敏。聚类结果进 SQLite 或 `data/`，仪表盘只读。补充建议不自动写入记忆。
- **验收**：同一批缺口重复运行得到可对照的簇；仪表盘能看到簇、代表查询和建议；搜索热路径耗时不变。

### 3. 冲突与失效建议

- **目标**：给近重、矛盾和可能过时的记忆对出可解释建议，辅助人工审核；2026-12-20 已上线审核页「AI 预审」对近重候选给出合并/忽略建议，本项在此基础上补 `supersedes` / 失效措辞与周期巡检。
- **范围**：
  - 先用现有近重候选、核心槽 / 日终摘要 / distill fact 交叉对，缩小要送给模型的对数。
  - LLM 判断矛盾或过时，给出 `supersedes` / 失效 / 合并措辞建议和理由。
  - 周期性巡检结果进入健康报告，只作建议。
- **默认**：任务默认关闭，频率可配。人工确认后才写入。
- **做法**：复用审核队列和审计记录。`staging` 默认不进检索的规则不变。
- **验收**：样例近重 / 冲突对给出稳定建议与理由；确认、拒绝和审计记录完整；不自动合并、不物理删除。

### 4. 本地 ONNX 重排

- **目标**：在召回已经够用的前提下，看 cross-encoder 能否把正确结果排到第一。
- **范围**：
  - 先做离线评测：对现有冻结题面取 RRF 前 20 条，用本地 ONNX cross-encoder 重排，记录 `recall@5`、`top1` 和耗时。
  - 离线结果达到「`recall@5` 不降、`top1` 有可见提升、耗时可接受」后，再做成 `memory_search` 的后置可选阶段。
- **默认**：产品开关默认关闭。只重排 RRF 前 20 条，再截断到前 K。RRF / MMR / 弃答保持原样。
- **做法**：优先本地 ONNX，沿用现有 `onnxruntime`。在目标机器上先量 20 对的 CPU 延迟。失败或超时回退到原排序。`timing` 增加重排分段。
- **验收**：离线报告归档；打开开关后默认关闭路径的检索结果与现在一致；打开后记录前后 `recall@5` / `top1` / `timing`。
- **停手条件**：离线 `top1` 没有可见提升，或重排把热检索明显拉长，本项停止，不接入热路径。

### 5. 注入检测（只标记）

- **目标**：识别写入和检索内容中的提示注入、恶意指令，结果可观测、可回溯。
- **范围**：本地 ONNX 分类器；写入和检索两个环节可分别启用。命中后标记风险等级，可进入审核队列。
- **默认**：默认关闭。开启后只标记，不拒绝、不改写、不把已有正常记忆移出检索。
- **做法**：与 AstrLink Guard 分开，Guard 继续只做凭证脱敏。先准备注入样例集，量召回和误报。讨论注入本身的正常文档不得被默认拦截。
- **验收**：样例集上的召回与误报有记录；开启标记后，正常检索结果和耗时目标不变；检测记录能按记忆 id 回看。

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
