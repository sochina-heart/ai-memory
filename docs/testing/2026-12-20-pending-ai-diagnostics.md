# 待生成用例：答案评测、缺口聚类、冲突建议（2026-12-20）

功能：仪表盘「智能诊断」（`/diagnostics`）三项。答案级评测复用冻结题面，先检索再让对话模型作答、裁判模型打分；缺口聚类读取 `retrieval_gap` 的已脱敏查询做主题聚类；冲突与失效建议从待审近重和同 scope 跨层对里筛选候选，给出 `duplicate` / `conflict` / `stale` / `supersede` / `ignore` / `review` 建议。三项默认关闭，报告只落 `data/`；只有人工确认 `supersede` / `stale` 才会标失效侧。`tests/` 里的套件本次不改。

## 答案级评测

1. `app.eval_answer.run()`：fake Qdrant + fake LLM 返回合法作答 JSON 和裁判 JSON 时，报告写入 `data/eval-answer/answer-*.json` 与 `latest.json`，`summary.queries`、`correct`、`partial`、`wrong`、`retrieval_recall`、`citation_accuracy` 与逐题结果一致。
2. 题面缺失、为空或没有可用的 `question` / `id` 时返回「还没有题面，先造题」，不调用模型。
3. `memory_search` 抛异常或返回空页时，该题继续记为检索未命中；作答记 `材料不足`，裁判记 `missing`，其余题不受影响。
4. 作答 JSON 带代码围栏或前后说明时可解析；非法 JSON、缺 `answer` 时保留截断后的原文并标 `parse`；裁判非法 JSON 时退回 `review`，不抛异常。
5. 标准记忆不在库中时裁判退回 `review` 并带 `missing_gold`；回答引用不存在的材料编号时被过滤，只保留实际检索结果里的 id。
6. 诊断项：检索未命中写 `retrieval_miss`，答错或部分正确写 `answer_gap`，低置信命中写 `low_confidence`，记忆巡检里出现过的来源 id 写 `health_flag`；同一 `(kind, ids)` 只出现一次。
7. `_LAST.running` 在后台线程运行期间为真；`snapshot()` 返回 `running`、`summary`、`results`、`diagnosis`、`enabled`、`interval`、`limit`、`top_k`、`history`。
8. `GET /dashboard/eval-answer` 返回同一结构；`POST` 的 `action=run` 启动后台评测，运行中重复启动返回 409；`action=save` 走定时任务配置并返回 `restart_required` / `apply_error`。
9. 定时任务 `eval_answer` 默认关闭；`maybe_due()` 在关闭、未到期或运行中不启动；没有题面时记「还没有题面，先造题」并推进 `answer-state.json`；`snapshot()` 的 `enabled` 与 `AI_MEMORY_EVAL_ANSWER` 一致。
10. 页面「答案评测」显示题数、正确、部分、错误、检索未命中、答案准确率、逐题结果与诊断；运行中按钮禁用并按 5 秒轮询；不出现自动写记忆的路径。

## 检索缺口聚类

11. `gap_log.recent()` 只取 `created_at` 在回看天数内、`query` 非空且 `query_state` 为 `stored` / `redacted` 的行，按时间倒序，遵守上限；数据库缺失或锁住时返回空列表。
12. `app.gap_clusters.run()`：fake LLM 返回合法 `clusters` JSON 时，只保留来源里存在的 `gap_ids`，同一编号只归一个簇；报告含 `source_count`、`cluster_count`、`unclustered`、`input_digest`、`sources` 和代表查询。
13. 模型调用失败、返回非法 JSON、或一个有效簇都没有时退回规则分组，报告 `fallback=true` 并带错误类型；重复运行同一批输入的 `input_digest` 相同。
14. 没有缺口时不调用模型，写入空报告并返回成功；`source_count=0`。
15. `GET/POST /dashboard/gap-clusters` 返回 `clusters`、`sources`、`meta`、`running`、`enabled`、`interval`、`days`、`limit`、`history`；运行中重复启动返回 409。
16. 定时任务 `gap_cluster` 默认关闭，`maybe_due()` 遵守间隔和运行状态；执行记录写 `data/gap_cluster/<编号>.json`，`GET /dashboard/schedules` 的 `running` 在聚类期间为真。
17. 页面「缺口聚类」显示取样缺口、主题簇、未归类、是否回退，以及每簇标签、编号、代表查询和建议；查询原文经过凭证脱敏，页面没有写记忆按钮。

## 冲突与失效建议

18. `app.conflict_review._pairs()` 先读待审 `dedupe_candidate`，再补同 scope 内核心槽 / 日终摘要 / 蒸馏事实的跨层相近对；同一对只出现一次，遵守 `CONFLICT_REVIEW_LIMIT`。
19. 模型返回 `supersede` / `stale` 且保留侧、失效侧有效时，建议带 `keep_id` / `drop_id` 和建议措辞；失效侧是核心槽或受保护记忆时退回 `review`；保留侧与失效侧相同、缺侧或非法动作也退回 `review`。
20. 一侧 point 缺失、已隐藏或没有正文时该对记 `review` 并带错误码，其余对继续；模型调用异常时该对记 `review` 并带异常类型。
21. `decide(suggestion_id, "accepted")` 对 `supersede` / `stale` 在写锁内把失效侧写成 `superseded_by` + `invalid_at`，更新 `supersedes`（保留侧原来没有时），移除 BM25 缓存，并写 `memory_audit`；非 `supersede` / `stale` 只记录确认，不改记忆。
22. `decide(..., "dismissed")` 只写 `data/conflicts/decisions.json` 和审计，不改记忆；未知 `suggestion_id`、非法 decision、写锁超时返回 `ok=false` 和错误，不落半截决定。
23. `snapshot()` 把 `decisions.json` 合并进建议，返回 `decision.decision` 与 `applied`；`health_summary()` 只返回计数和 id，不返回正文，并出现在 `health_report.build()["conflicts"]`。
24. `GET /dashboard/conflict-review` 与 `POST` 的 `action=run`、`POST /dashboard/conflict-review/decide` 返回约定结构；决定失败返回 400 并带错误，成功返回更新后的建议。
25. 定时任务 `conflict_review` 默认关闭，`maybe_due()` 遵守间隔和运行状态；执行记录写 `data/conflict_review/<编号>.json`，`GET /dashboard/schedules` 的 `running` 在巡检期间为真。
26. 页面「冲突建议」显示动作、两侧 id、建议、理由、状态和操作；未处理的建议可「确认」「忽略」，`supersede` / `stale` 的确认弹窗说明会标失效侧，其余动作说明只记录；已处理的建议不再显示按钮。
27. 三项的定时任务页保存开关和参数后热生效（`reload_operator_switches` 更新 globals 和环境变量），`secret_store.field_views` 能返回新增字段的标签与范围。