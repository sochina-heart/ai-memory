# 需求：记忆质量治理与检索写入优化（2026-12-31）

## 背景与目标

本轮记忆库清理后，主库核心指标已明显改善：`secret_without_ref` 从 9 降到 0，`orphan_fact` / `cold` / `expired` 为 0，归一化全文重复与 global 子集包含关系为 0；召回评测 recall@5 95.98%、top1 78.89%，答案评测准确率 96.67%、引用准确率 100%，事实审计 suspect=0。

但清理过程中暴露出一批代码层和流程层的遗留问题，且现网仍有结构性债务：

- `memory_update` 更新正文后不会清除旧的 `pointer_missing` 元数据，导致健康报告持续误报，只能通过删除重建绕过。
- `memory_health_report` 扫描所有 Qdrant 点（含 inactive/历史点），与 `memory_list` 的 active 口径不一致（当前 `global_without_project` 501 vs active global 453，差 48）。
- 记忆迁移/删除/去重后，`data/eval-questions.json` 的 gold 指向容易失效，目前靠人工发现和手工修补。
- `workdir` / `demo` / `soft` 等临时或非项目 slug 仍承载约 933 条记忆，影响 scope 清晰度与召回准确性。
- 审核队列 pending 会随 hook 吸收继续增长（文档初稿写 59，2026-12-31 22:21 只读核对为 87）；冲突扫描仍有 2 组 duplicate 待确认。审核批量入口已经存在，缺口主要在冲突建议批处理和操作前确认。
- `docs/plans/remaining.md` 已明确检索热路径优化空间有限（嵌入约 50–230ms、重排约 350–500ms、Qdrant 查询约 10ms），但仍可在重排和写入等待链路上做低风险优化。

目标：在**不破坏现有召回基线和门禁**的前提下，修复元数据误报与计数口径问题，自动化评测题面同步，推进 scope 治理与冲突收尾，并对重排、写入路径先测量再决定是否优化。

## 使用场景

1. 修复带 `[REDACTED:*]` 占位或错误标记的记忆后，健康报告立即反映真实状态，不再需要删除重建。
2. 运行 `memory_health_report(refresh=true)` 时，既能看到与 `memory_list` 一致的 active 建议计数，也能继续看到 cold / expired 等历史或不可检索点，不被口径混在一起。
3. 迁移、合并或删除记忆后，自动检查并更新评测题面中的 gold id / project / scope，避免评测出现新的 `gold_invalid`。
4. 开发或运维时对 `workdir` / `demo` / `soft` 等历史 scope 先 dry-run 出清单，确认后再分批归类。
5. 审核人员继续用现有批量审核入口处理 pending；冲突建议可先出影响清单，确认后再批量核对。
6. 查询延迟或写入延迟回退时，通过 timing 分段验证是否来自重排/写入等待链路，而不是误判 Python 计算。

## 已确认口径（2026-12-31）

- **健康报告**：保留现有 `counts` / `items` 字段和 cold、expired 建议；新增 `active_counts` 与 `history_counts`。`active_counts.global_without_project` 与默认 `memory_list` 的 active global 数量一致。`cold` / `expired` 继续按“不可检索但仍要提示”统计，不改成只统计 active。
- **`pointer_missing`**：只修以后的 `memory_update`。旧脏标记等到该条下次改正文时清除。当前 `secret_without_ref=0`，本期不做一次性全库清理。
- **伪项目写入**：本期只提供 dry-run 治理工具，写入/吸收路径不拒绝、不自动映射。`workbuddy` 是否算真实项目，留到真正做写入约束时再定。
- **审核与冲突**：审核批量复用现有 MCP / CLI / 审核页能力，不重复建设。本期补冲突建议的 dry-run、确认后批处理和审计。
- **性能**：先按 `timing` 分段测量。不把“p50 降 15%”写成必须达成。未测出稳定收益前，不改现网默认行为。
- **机器 ID 存量迁移**：不在本需求范围内执行。任何治理或迁移都不得删除、清空、格式化磁盘。未经当次明确授权，不得删除任何目录。

## 范围

### 包含

1. **修复 `pointer_missing` 陈旧标记**（`app/ai_memory_write.py`）
   - `memory_update` 重写正文且不再携带脱敏占位、未提供 `secret_ref` 时，清除旧的 `pointer_missing` 标记；提供 `secret_ref` 时写入指向并清除标记。
   - 语义保持：真正仍需指针的条目继续标记；`secret_ref` 仍只存位置不存值。
   - 旧数据中 `pointer_missing=true` 但正文已无占位的记录，等到该条下次 `memory_update` 改正文时清除；本期不做全库扫描清理。

2. **健康报告口径修正**（`app/health_report.py`）
   - 保留现有 `counts`、`items`、`eval_guard` 等字段名与类型。
   - 新增 `active_counts`：只统计默认 `memory_list` 可见的 active 点。
   - 新增 `history_counts`：统计被 active 口径排除、但仍被现有建议规则命中的点。
   - `cold`、`expired` 继续出现在现有 `counts` 中，避免这两类建议变成恒为 0。
   - 不破坏前端「智能诊断」页面；旧调用方忽略新字段仍能工作。

3. **评测题面同步自动化**（`scripts/eval-recall.py` 及配套脚本/门禁）
   - 提供工具或流程：在记忆迁移、删除、去重前检查 `eval-questions.json` 是否引用受影响 id，并支持批量重指向、更新 project/scope/category。
   - 保留备份、差异输出和校验；校验项包括 JSON 可解析、键集合一致、UUID 合法唯一、gold 当前可见、问题正文不变。
   - 不静默改动人工题面文本和弃答集。

4. **scope 治理**（迁移工具/管理脚本）
   - 对 `workdir`、`demo`、`soft` 等伪项目提供批量归类/迁移到真实项目、global 或归档的能力，并支持先 dry-run 输出清单。
   - 迁移前先导出映射与确认，不在无人确认时批量改正式库。
   - 本期不改写入/吸收路径，不拒绝、不自动映射伪项目 slug。

5. **冲突建议批处理，审核批量复用现有入口**
   - 审核：继续使用现有 `memory_review_decide`、`ai-memory review approve/reject`、审核页批量采纳/驳回；补 dry-run 影响清单和明确确认。不新做一套审核批处理。
   - 冲突：提供建议核对与批处理入口，复用现有冲突 `decide` 逻辑。
   - 风险操作仍需明确确认；不自动删除或改写未经确认的条目。

6. **检索与写入性能：先测量**
   - 先在同一环境、同一集合/题面口径下记录 `timing` 分段。
   - 只有测出稳定收益、且 eval 门禁不回归时，才评估低候选跳过重排、降低 top_n、缓存重排、写入等待等方案。
   - 所有候选优化默认关闭，保持现网行为；`wait=true` 的持久性与写入后可见性语义不先改。

### 不包含

- 不增加 Granian `workers`、不拆检索进程、不新开端口（见 `docs/plans/remaining.md`）。
- 不更换嵌入模型/端点，不做整库重嵌；不微调/更换重排模型。
- 不做多租户、端到端加密、文档块版本链、多模态接入。
- 不自动注册系统级定时任务，不做未经确认的批量删除/迁移。
- 不修改 `OUTBOX_TTL`、`OUTBOX_MAX`、hook 时间预算等基础约束，除非单独立项评审。
- 不修改评测题面自然语言问题与弃答集；不为了分数好看而放宽阈值。
- 本期不做 `pointer_missing` 一次性全库清理，不改写入路径拒绝伪项目，不把性能降幅写成硬门槛。
- 不执行机器 ID 存量 `source` 迁移；该事项见 `docs/plans/2026-12-31-machine-id-env.md`，且不得删除磁盘或任何目录。
- 任何治理脚本、备份、回滚都不得 `rm -rf`、清空、格式化磁盘。未经当次明确授权，不得覆盖、删除或搬移任何目录。

## 优先级

- **P0**：修复 `pointer_missing` 清除；健康报告增加 active / history 分列。
- **P1**：eval 题面同步自动化与校验；scope 批量 dry-run 迁移工具；冲突建议 dry-run 与确认后批处理。
- **P2**：性能测量后的可选优化；伪项目写入约束。未完成测量前不改现网默认检索/写入行为。

## 验收标准

> 说明：下文出现的 pending 条数、2 组 duplicate、501/453 global 等数字是 2026-12-31 的现状参考，不是固定验收阈值；验收以行为、差异和可复现结果为准。

### 0. 全局验收（所有改动适用）

- **代码检查与测试**：按项目 testing 规则与仓库约定执行：`.venv/bin/ruff format --check`、`.venv/bin/ruff check` 通过；测试范围按 testing skill 判定（ai-memory 新功能不写 pytest，只登记 pending；补既有模块测试时不改产品代码；默认只跑相关测试文件，用户明确要求全量时才跑全量，或使用仓库约定的等价命令）。新增/变更用例覆盖正常、边界、失败、幂等路径，不修改既有受保护断言。
- **测试文档**：新增测试按 `docs/testing/` 指定文件与落点生成；完成后按约定勾选 pending 清单、标注落点，并同步更新 `docs/testing/tests.md` 状态。
- **功能文档**：实现功能变更时同步更新 `docs/guides/usage.md`、`docs/guides/usage.en.md`、`docs/testing/tests.md`、`CHANGELOG.md`，并在 CHANGELOG 记录部署情况；已上线能力以代码和文档为准。
- **发布后验证**：部署后执行 `ai-memory brief`（连通性）、`ai-memory doctor`（各客户端 hook 事件一致）、`ai-memory install-hooks --dry-run`（无客户端需要补写），均正常；服务 `memory_health` 通过。
- **评测门禁**：涉及检索/写入/题面的改动，运行 `scripts/eval-recall.py run` 并在 `docs/testing/eval-history.md` 记录新一行（写明配置口径与可比性）；若有评测门禁，所有 `eval_guard` 类型 `issue_count=0`、`compatible=true`、`compared=true`；不得为通过而放宽阈值或删题。
- **安全与兼容**：不得引入明文密钥、绕过脱敏或新增不受控凭据读取；保持现有 MCP 返回字段兼容，新增字段需确认前端/客户端兼容；不破坏 `staged`/`private`/`cold`/`superseded` 语义与审计记录。
- **回滚与数据安全**：任何对正式库的批量迁移/删除必须先 dry-run 并输出影响清单、取得明确确认；操作前备份或生成可回滚 manifest；失败时可恢复原状；操作后核对目标 scope 与数量。备份和回滚只允许写约定的备份目录与目标数据，不得删除磁盘或任何目录。
- **可回退开关**：影响现网行为的优化需有配置开关或环境变量，默认保持现网行为，回退步骤写入文档。

### 1. pointer_missing 修复

- 对一条带 `[REDACTED:*]` 且 `pointer_missing=true` 的记忆执行 `memory_update`：若新正文无脱敏标记且未传 `secret_ref`，更新后响应与落盘 payload 均不再出现 `pointer_missing=true`，`memory_get` 不再返回该标记，健康报告不再计入 `secret_without_ref`。
- **反向用例**：若新正文仍含脱敏标记且未传 `secret_ref`，继续返回 `pointer_required=true`、`pointer_missing=true` 并保留标记；若传入合法 `secret_ref`，正文追加 `→ 真实值：<ref>`、`pointer_missing` 清除；传入包含真实密钥的 `secret_ref` 仍被拒绝且不写入。
- **边界用例**：仅更新 `category`/`tags`/`protected` 等非正文字段时，不得误清或误置 `pointer_missing`；更新为完全相同的正文保持幂等；旧数据中 `pointer_missing=true` 但正文已无占位的记录在更新后可清除标记。
- **兼容与测试**：更新后 `memory_get`/`memory_search`/健康报告对 active/searchable 的判定保持一致；补充对应单元测试与 API 回归用例，不破坏现有脱敏/重建测试用例。
- **旧标记策略**：已确认保留到该条下次改正文，不做一次性全库清理。

### 2. 健康报告口径

- **分列定义**：
  - active：与默认 `memory_list` 一致，排除 superseded / hidden / expired / cold / private / staged；`AI_MEMORY_REVIEW_GATE` 打开时，pending / rejected 审核行也不计入 active。
  - history：被上述规则排除、但仍被现有建议规则命中的点。
  - `cold`、`expired` 继续留在现有 `counts`，不改成只统计 active。
- `memory_health_report(refresh=true)` 的 `active_counts.global_without_project` 与同口径默认 `memory_list` 的 active global 数量一致。
- 现有 `counts.global_without_project` 可继续反映全点扫描结果，但文档和页面必须能区分 active 与 history，避免把 501 和 453 的差额当成待迁移条数。
- **构造测试**：用包含 active、inactive/superseded、hidden/删除、staged、private、cold、expired 的测试数据验证：被排除的点不会计入 `active_counts`，但仍可出现在 `counts` 或 `history_counts`；`items` 列表上限（现有 40）与计数口径关系明确并有测试。
- **兼容性**：保留 `counts`/`items`/`eval_guard` 等既有字段名与类型，前端「智能诊断」页和 `memory_health_report` 调用方不报错；旧缓存快照刷新后能得到新口径结果，`generated_at`/`elapsed_ms` 等字段正常工作。

### 3. eval 题面同步自动化

- 在迁移/去重/删除工具或脚本中（或提供独立检查命令），能列出受影响的 `eval-questions.json` 条目；支持 `--dry-run`，输出受影响旧 id、新 id、题目、project/scope/category 变更及原因；写入前自动备份且备份文件名带时间戳。
- **映射规则明确**：支持一对一、多对一、一对多场景的冲突检测；若目标 id 不存在/不可见、映射有歧义、或文件 JSON 损坏，必须失败退出并**阻断依赖的重命名/删除操作**（或明确要求操作者确认后再继续），不得静默写入或留下悬空 gold。
- **写入与校验**：采用临时文件 + 原子替换写入，保持原文件权限/属主；写入后自动校验 JSON 可解析、顶层键一致、`items` 条数不变、每条键集合一致、UUID 合法且唯一、旧 id 无残留、问题正文与 `abstain` 不变、gold 当前可见、`gold_project_stale=0`；可按需更新 `project`/`scope`/`category`，并记录 `repaired_at`/`repair` 或明确说明保持原样。
- 重跑 `scripts/eval-recall.py run` 后 `gold_invalid` 不因本次操作增加（基线原有 1 条 hidden 除外）；`recall@5`/`top1` 下降不超过 `eval_guard` 阈值；若因题面指向长 summary 等导致单题未命中，需在变更记录中列出影响。
- **回滚**：提供从备份恢复的一步命令并验收恢复后文件与操作前一致。回滚只恢复题面文件，不删除磁盘或其他目录。
- 本次已知的 4 条 gold 修复（`ea2c425b→f87d8fec`、`8974f016→4d356be6`、`07eb6892→3b781dce`、`cd78a91a→626b4c41`）可被工具正确识别并保持校验通过。

### 4. scope 治理

- **映射规则**：文档列出允许的目标 scope 白名单及 `workdir`/`demo`/`soft` 等来源的建议映射规则；无法确定目标或涉及 private/staged/核心槽/group 的条目默认只报告不迁移。`workbuddy` 在写入约束落地前只列入 dry-run 盘点，不自动归类。
- dry-run 输出机器可读清单（id、原 scope、目标 scope/global/归档、原因、涉及标签与是否被 eval 引用），不实际改动；支持按 scope/项目/类别过滤与统计，重复执行结果幂等。
- 经确认执行后保留原标签、类别、kind、source、provenance 等可用元数据，并在 manifest 中记录 old→new；每条迁移前先联动第 3 项检查/更新 eval 引用；操作后核对目标 scope 计数与检索可用性。
- 本期不实现“阻止新写入伪项目”。若后续单独立项，再明确拒绝 / 告警映射 / 可覆盖参数，并验证真实项目 slug 不受影响。
- 失败/中断可恢复：已迁移/未迁移条目有清单，可重试且不重复创建；rollback 可按 manifest 恢复原 scope；完成后目标 scope 计数为 0 或剩余项逐条列明保留理由；召回评测不触发新增回归告警。
- 迁移和回滚只改记忆库 scope 元数据，不删除、清空或搬移本机/NAS 上的任何目录和磁盘。

### 5. 审核与冲突批处理

- 审核继续走现有入口：`memory_review_list` / `memory_review_decide`、`ai-memory review approve/reject`、审核页批量采纳/驳回。单次上限沿用现有 200。补 dry-run 影响清单和明确确认后，不另做一套审核批处理。
- 冲突建议可查看当前 duplicate 列表，支持过滤；批量操作前输出 dry-run 影响清单并要求明确确认；支持逐条或批量确认/驳回；部分失败时输出逐条结果，不因单条失败重复执行已成功项。
- 审核逻辑复用现有 `memory_review_decide`：accept 清 staging、置信度达标；reject 走 wrong 逻辑且不删点、不写 invalid_at。冲突 duplicate 按“保留侧/删除侧/驳回”规则执行，误报可驳回且不被自动应用；删除/归档前检查 eval gold 引用。
- 所有批量动作写审计记录（操作者、时间、目标 id、动作、结果），重复执行幂等；执行后 `memory_review_list(status="pending")`、健康报告/冲突计数与操作结果一致，未确认/失败项不受影响；提供失败回滚或人工恢复说明。

### 6. 性能优化

- **测量先行**：在同一台环境与同一集合/题面口径下，先做 warm-up，至少重复 3 次或使用完整 `eval-recall` 报告，记录 `timing={embed_ms,query_ms,payload_ms,rerank_ms,...}` 的 p50/p99、样本量、集合点数与配置开关；不得在不同开关或不同题面下直接对比。
- **本期不设硬性降幅**：不把 `rerank_ms` 或查询 p50 下降 15% 写成必须验收项。测量后若无明显稳定收益，保持现网默认行为并记录结论。
- **若后续做优化**：必须先写入变更记录中的目标指标，且 `eval_recall`/`eval_answer`/`brief_eval` 等所有兼容评测不触发 `eval_guard` 回归（默认分数降幅 ≤0.05、延迟不超 1.5 倍且增量 <100ms、弃答返空率不恶化 >0.10）。
- **重排跳过/缓存**：若做，须明确跳过条件、配置开关默认关闭、缓存失效规则；验证超时/异常回退旧逻辑。
- **写入优化**：不得先把 `wait=true` 改成异步来换延迟。若评估 `wait`，必须验证失败注入下 outbox 重放、重试、并发锁与持久性语义不丢记忆；写入后检索可见性语义与文档一致。
- **并行化与其余优化**：嵌入与 BM25/实体并行需先证明收益来自外部等待；不得改变 `workers=1`、不拆进程/加端口、不更换模型/端点。
- **可观测性**：若新增路径，现有日志/统计中可看到开关状态、命中/回退/跳过次数与耗时。

## 当前状态及实现/变更记录

- 2026-12-31：整理本轮清理与代码评估结论，状态为**需求（未实现）**。
- 2026-12-31 深夜：P0 / P1 代码与脚本已在本地落地，当时状态为**已实现（未部署）**。P2 只做了客户端检索测量，未改现网默认行为。
- 2026-12-31 23:33：前后端已部署到 NAS。健康报告刷新后出现 `active_counts` / `history_counts`。当时机器 ID 存量迁移尚未执行。
- 2027-01-01：机器 ID 存量替换已单独执行，不在本治理需求的代码范围内。集合快照后只改 `source`，映射内旧标签清零。治理脚本仍默认 dry-run，确认后才写库。P0 / P1 已部署；P2 仍只测量、不改现网默认。对应测试已写入 `tests/test_ai_memory_writes.py`、`tests/test_health_report.py`、`tests/test_conflict_review.py`、`tests/test_review_queue.py`、`tests/test_eval_gold.py`、`tests/test_scope_govern.py`。
- 完成背景验证：`secret_without_ref=0`、`orphan_fact=0`、`global_without_project=501`（active global 453）、`conflicts duplicate=2`、`review pending=59`；召回评测 recall@5 0.9598、top1 0.7889、gold_invalid=1；答案评测 96.67% / 引用准确率 100%。
- 2026-12-31 22:21：只读复核存量健康报告仍为 `global_without_project=501`、其余建议项 0、冲突 duplicate=2；审核队列 pending 已增至 87。数字只作参考。
- 2026-12-31：按可行性评估确认口径：健康报告分列、`pointer_missing` 只修更新路径、伪项目写入本期不动、审核批量复用现有入口、性能先测量、机器 ID 存量迁移不在本需求执行且不得清盘。
- 相关代码：`app/ai_memory_write.py`（memory_update / 脱敏标记）、`app/health_report.py`（建议计数）、`app/eval_gold.py`、`scripts/eval-recall.py`（题面与评测）、`app/scope_govern.py`、`scripts/scope-govern.py`、`app/conflict_review.py`、`scripts/conflict-batch.py`、`app/review_api.py`、`app/dashboard.py`、`cli/ai-memory.py`、`docs/plans/remaining.md`（不做什么约束）。
- 2026-12-31 23:09 测量：现网 `ai-memory-v5` 4966 点；warmup 后 3 次 `memory_search` 客户端 `elapsed_ms` 为 435.5 / 1129.2 / 374.7。无 `timing` 分段，未测写入，未改默认开关。
- 关联文档：`docs/plans/2026-12-31-memory-quality-fix-list.md`（本轮清理记录与清单）、`docs/testing/eval-history.md`（评测基线与协议）、`docs/guides/usage.md`、`docs/operations/operations.md`、`docs/testing/tests.md`（用例落点）。

## 技术实现要点（附）

- `pointer_missing`：在 `memory_update` 更新 payload 时按新正文是否仍 `carries_redaction`、是否有有效 `secret_ref` 显式写入或删除该字段；不要只在写入时置 True。`store.update` 会跳过 `None`，清除标记需走删除 payload 键。参考 `app/ai_memory_write.py` 中 `_pointer_suffix` 与 update payload 组装逻辑。
- 健康口径：`app/health_report.py::build` 继续产出原 `counts`；另按默认 `memory_list` 可见性统计 `active_counts`，其余命中点进入 `history_counts`。保持现有 `counts`、`items`、`eval_guard` 字段兼容。
- eval 同步：沿用 `scripts/eval-recall.py` 的 `resolve_gold` / inspect / repair 思路，增加 `remap` 或迁移钩子；修改前备份，输出 diff 与校验报告。现有 `repair` 遇到已删除 gold 会跳过，不能覆盖删除/合并场景。
- 正文写入/重排优化：先看 `memory_search` 日志的 `timing={embed_ms,query_ms,payload_ms,rerank_ms,...}` 与写入明细。所有开关用环境变量/配置控制并默认保持现网行为。
- 文档要求：实现功能变更时同步更新 `docs/guides/usage.md`、`usage.en.md`、`docs/testing/tests.md`、`CHANGELOG.md`（按项目约定），并补充对应测试与验收记录。
