# 还没做的功能

截至 2026-12-20。这里只记还没做、而且还能改的项，尚未排期。落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。AI 能力开发计划见 [ai-dev-plan.md](ai-dev-plan.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

2026-12-19 部署后对 NAS 现网复核：集合 `ai-memory-v5` 约 2727 条，`indexed_vectors_count` 为 0；嵌入是本机 `qwen3-embedding-0.6b`（1024 维），对话模型 `deepseek-v4.1-flash-1214`。缓存走 Garnet，整理和图队列走 NATS，Graphiti 已连上。嵌入车道已在跑，前台 `wait_ms` 为 0。keyword 检索「部署」约 30 ms；同一句第二次 hybrid 约 288 ms，semantic 约 293 ms。当天 `memory_add` p50 约 770 ms，前台嵌入大约 57 ms。

本分支的存量近重回填扫描、检索/写入分段计时、负反馈回归题与分数趋势、服务健康检查定时任务（定时任务页可改间隔和立即运行，结果接口 `GET/POST /dashboard/health-check`）、负反馈回归独立定时任务与 `GET/POST /dashboard/eval-feedback` 接口已于 2026-12-19 部署到 NAS（后端+前端，最近一次 21:43/21:44 再次部署）；相关文档已按现网更新，页面契约和用例都在 `tests/`。

## 已结项（2026-12-20）

### 答案评测、缺口聚类、冲突建议

- 已完成：仪表盘「智能诊断」三页，接口 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review`，人工决定 `POST /dashboard/conflict-review/decide`；定时任务页新增「答案级评测」「检索缺口聚类」「冲突与失效建议」，默认关。答案评测读冻结题面、取前 K 条作答并裁判，报告落 `data/eval-answer/`；缺口聚类读 `retrieval_gap` 已脱敏查询，报告落 `data/gap-clusters/`；冲突建议从待审近重和跨层相近对出建议，报告落 `data/conflicts/`，只有人工确认 `supersede` / `stale` 才标失效侧。待生成用例见 [2026-12-20-pending-ai-diagnostics.md](../testing/2026-12-20-pending-ai-diagnostics.md)，文档见 [usage.md](../guides/usage.md) 与 [operations.md](../operations/operations.md)。

### 正式环境存量近重回填

- 已完成：写入近重、跨层折叠、审核合并。扫描默认走完整库；「可合并」可以先出报告，确认后再写入候选表。建议保留会优先留核心槽和受保护记忆。定时任务「存量近重」默认每天扫描并写入候选，自动合并默认关。代码见 [open-questions.md](../design/open-questions.md) N1。
- 2026-12-20 按预审结果处理完正式库 85 对待审：合并 78 对、驳回 7 对（含候选 40 的既有取代链，直接记为 merged）。候选表待审 0：merged 86（含此前 8 对）、dismissed 7；78 个落选点均已隐藏且不含核心槽/受保护记忆。合并只标失效，不物理删除。
- 同日上线审核页「AI 预审」：当前对话模型逐对给出建议合并/忽略/需人工及理由，只写 `data/dedupe/pre-review-*.json` 与 `pre-review-latest.json`，仍需人工确认，不自动合并。文档见 [usage.md](../guides/usage.md) 与 [operations.md](../operations/operations.md)，待生成用例见 [2026-12-20-pending-dedupe-pre-review.md](../testing/2026-12-20-pending-dedupe-pre-review.md)。

### 热检索里的向量查询

- 已完成：keyword 约 30 ms。成功的 `memory_search` 另写一行 `timing`，拆开 `embed_ms`、`query_ms`（`points/query`）、`payload_ms`（单独 retrieve）和 `stamp_ms`（访问回写）。这行不进返回值，召回、RRF 和弃答不变。已部署到 NAS。
- 现网复核（2026-12-20）：247 条 `memory_search timing`（2026-12-19 17:55 至 2026-12-20 10:25，全为 hybrid）中，`embed_ms` 中位 551.2 ms（p90 917.6，最大 1494.1）、`query_ms` 中位 9.8 ms、`payload_ms` 中位 2.1 ms、`stamp_ms` 中位 0.0 ms；246/247 条 `embed_ms` > 250 ms，真实流量里查询向量缓存基本未命中，慢点在本机嵌入，不在 `points/query` 或 payload 回读。
- 结论：不减 `points/query` 往返、不改请求字段；不提前建 HNSW，不调低 `full_scan_threshold`。测量口径见 [performance.md](../design/performance.md)。

### 写入返回前的剩余等待

- 已完成：嵌入车道把前台写入和后台抽取分开。返回的编号必须已经能搜到原文。成功的 `memory_add` 另写一行 `timing`，拆开 `exact_ms`、`embed_ms`、`lock_ms`、`near_ms`、`upsert_ms`。这行不进返回值。已部署到 NAS。
- 现网复核（2026-12-20）：89 条 `memory_add timing` 样本中，`exact_ms` 中位 8.2 ms、`embed_ms` 中位 107.4 ms（最大 822.6）、`near_ms` 中位 4.8 ms、`lock_ms` 0、`upsert_ms` 中位 172.4 ms（p90 233.3，最大 320.1）；慢点在本机嵌入和 `wait=true` 的 upsert。
- 结论：不改成先返回编号、后台再嵌；本轮不调整写入链路。测量口径见 [performance.md](../design/performance.md)。

## 建议优先级

当前没有待排期项；下一项按 [ai-dev-plan.md](ai-dev-plan.md) 的本轮顺序执行。
