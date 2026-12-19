# 还没做的功能

截至 2026-12-19。这里只记还没做、而且还能改的项，尚未排期。落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

2026-12-19 部署后对 NAS 现网复核：集合 `ai-memory-v5` 约 2727 条，`indexed_vectors_count` 为 0；嵌入是本机 `qwen3-embedding-0.6b`（1024 维），对话模型 `deepseek-v4.1-flash-1214`。缓存走 Garnet，整理和图队列走 NATS，Graphiti 已连上。嵌入车道已在跑，前台 `wait_ms` 为 0。keyword 检索「部署」约 30 ms；同一句第二次 hybrid 约 288 ms，semantic 约 293 ms。当天 `memory_add` p50 约 770 ms，前台嵌入大约 57 ms。

本分支的存量近重回填扫描、检索/写入分段计时、负反馈回归题与分数趋势、服务健康检查定时任务（定时任务页可改间隔和立即运行，结果接口 `GET/POST /dashboard/health-check`）、负反馈回归独立定时任务与 `GET/POST /dashboard/eval-feedback` 接口已于 2026-12-19 部署到 NAS（后端+前端，最近一次 21:43/21:44 再次部署）；相关文档已按现网更新，页面契约和用例都在 `tests/`。

## 优先推荐

### 1. 正式环境存量近重回填

- 已有：写入近重、跨层折叠、审核合并。扫描默认走完整库；「可合并」可以先出报告，确认后再写入候选表。建议保留会优先留核心槽和受保护记忆。定时任务「存量近重」默认每天扫描并写入候选，自动合并默认关。代码见 [open-questions.md](../design/open-questions.md) N1。
- 还没做：正式环境已扫描并写入 92 对待审（2026-12-19 查），还没人工合并。同一条偏好仍可能同时出现在核心槽、日终摘要和蒸馏 fact 里。定时任务已于 2026-12-19 20:32 部署，21:43 再次部署；服务重启后首轮只计时，尚未再扫。
- 做法：先按档审这 92 对：`contains` 且落选侧不是核心槽或受保护记忆的可以按建议保留处理；牵涉核心槽的必须人看；其余近重一对一看正文。不整批自动合并，不物理删除。对正式库执行前要在当次对话里明确同意。

### 2. 热检索里的向量查询

- 已有：keyword 大约 30 ms。成功的 `memory_search` 另写一行 `timing`，拆开 `embed_ms`、`query_ms`（`points/query`）、`payload_ms`（单独 retrieve）和 `stamp_ms`（访问回写）。这行不进返回值，召回、RRF 和弃答不变。已部署到 NAS。
- 还没做：决定是否减往返或改请求字段。现网日志已有 5 条 `memory_search` timing 样本：`embed_ms` 中位约 617 ms（526–1032 ms），`query_ms` 8–13 ms、`payload_ms` 0–1.3 ms、`stamp_ms` 1.5–1.9 ms，慢点在本机嵌入，不在 `points/query` 或 payload 回读。命中查询向量缓存后，hybrid / semantic 仍约 288/293 ms。
- 做法：用同一句热查询看这四个数，再决定。不提前建 HNSW，不调低 `full_scan_threshold`。测量口径见 [performance.md](../design/performance.md)。

### 3. 写入返回前的剩余等待

- 已有：嵌入车道把前台写入和后台抽取分开。返回的编号必须已经能搜到原文。成功的 `memory_add` 另写一行 `timing`，拆开 `exact_ms`、`embed_ms`、`lock_ms`、`near_ms`、`upsert_ms`。这行不进返回值。已部署到 NAS。
- 还没做：决定减哪一跳。现网日志已有 17 条 `memory_add timing` 样本：`exact_ms` 中位约 8 ms、`embed_ms` 约 104 ms、`near_ms` 约 5 ms、`lock_ms` 0、`upsert_ms` 约 171 ms（去重样本为 0，最大 260 ms）；慢点在嵌入和 `wait=true` 的 upsert。
- 做法：看这几个数，再减能减的往返。不改成先返回编号、后台再嵌。

## 建议优先级

1. 存量近重回填（先 dry-run）
2. 向量查询计量
3. 写入剩余等待计量
