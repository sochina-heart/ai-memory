# 性能参考

以下数字来自 2026-12-19 / 2026-12-20 NAS 正式环境（集合 `ai-memory-v5`，约 2700 个点，`indexed_vectors_count=0`；本机嵌入 `qwen3-embedding-0.6b` 1024 维，对话模型 `deepseek-v4.1-flash-1214`）的实测与日志采样，只用于判断瓶颈和容量，不是基准承诺。工具语义见 [usage.md](../guides/usage.md)，部署方式见 [operations.md](../operations/operations.md)。

## 延迟概览

| 场景 | 典型值 |
|---|---|
| keyword 检索 | 约 30 ms（2026-12-19 测「部署」） |
| 热检索（命中查询向量缓存） | hybrid 约 288 ms，semantic 约 293 ms（同一句第二次）；旧文档的约 22 ms 已不代表现网 |
| 冷检索（需要调用嵌入接口） | 热检索再加一次本机嵌入请求；2026-12-19 前台嵌入约 57 ms 一档 |
| 写入（`memory_add`） | 当天 p50 约 770 ms；前台嵌入约 57 ms，其余在精确查重、近重查询和 `wait=true` 的 upsert 等路段，分段见 `memory_add timing` |
| 读工具（`memory_get` / `memory_history` / 列表 / 简报 / 健康） | 小操作约数毫秒到十余毫秒（2026-12-18 旧采样 `memory_core_get` p50 9.8 ms）；`memory_brief` 单次 300.5 ms，样本少不能当分布 |

2026-12-19 采样时嵌入车道已在跑，前台 `wait_ms` 为 0。新建 TLS 连接比 keep-alive 多约 10 ms；跨公网链路会增加网络往返延迟，批量操作建议从内网或同机发起。

## 并发与上限

- 单进程（Granian 单 worker）不要随意放大 `workers`：BM25 索引、嵌入缓存和写锁各存一份。
- 现网集合约 2700 点，`indexed_vectors_count=0`，Qdrant 走全量扫描是正常现象，不要为「提前建 HNSW」调低 `full_scan_threshold`。
- 混合索引 TTL 过期后的首次查询会重建 BM25 索引，不是主要大头。
- 2026-12-20 复核现网日志：`memory_search timing` 247 条（2026-12-19 17:55 至 2026-12-20 10:25，全为 hybrid）`embed_ms` 中位 551.2 ms（最小 171.5、p90 917.6、最大 1494.1）、`query_ms` 中位 9.8 ms（最大 17.7）、`payload_ms` 中位 2.1 ms（最大 5.6）、`stamp_ms` 中位 0.0 ms（最大 2.3）；246/247 条 `embed_ms` > 250 ms，说明实际流量查询向量缓存基本未命中，慢点在本机嵌入请求，不在 Qdrant 查询或 payload 回读。`memory_add timing` 89 条：`exact_ms` 中位 8.2 ms、`embed_ms` 中位 107.4 ms（最大 822.6）、`near_ms` 中位 4.8 ms、`lock_ms` 0、`upsert_ms` 中位 172.4 ms（p90 233.3，最大 320.1）；慢点在嵌入和 `wait=true` 的 upsert。2026-12-19 晚首批 5 / 17 条样本结论一致。

## 容量建议

1. **嵌入是本机服务，不是远端差异**：现网嵌入服务在 `127.0.0.1:18484`（`qwen3-embedding-0.6b`），嵌入调用只占写入的一小段；嵌入车道把前台写入和后台抽取分开。要再降延迟先看分段，换模型必须整库重嵌并重跑评测。
2. **缓存**：正式环境查询向量缓存用 Garnet（`memory` 是缺省回退）；持久化收益是重启后仍命中，调用本身延迟只有 0.1 ms 量级。
3. **队列**：正式环境整理和图队列用 NATS；publish+ack 在 0.1 ms 量级，收益是可靠性和运维形态。
4. **多 worker 的代价**：BM25 索引、嵌入缓存和写锁各存一份，单进程架构不要随意放大 `workers`；要扩展检索，需拆独立检索进程或端口。
5. **后台任务**：写入频繁时段可调大 `AI_MEMORY_EVOLVE_INTERVAL`，减少后台整理与检索争抢。
6. **复测**：用 `logs/service.out.log` 的 `elapsed_ms` 按工具统计平均值 / p50 / p90 / 最大值；不要拿「全部读工具混合 p50」和单工具数字直接对比。Qdrant 侧关注 `points_count` 与 `indexed_vectors_count` 的比值。hybrid / semantic 再看同一条搜索后面的 `timing` 行：`embed_ms`、`query_ms`、`payload_ms`、`stamp_ms`。`memory_add` 看后面的 `timing` 行：`exact_ms`、`embed_ms`、`lock_ms`、`near_ms`、`upsert_ms`。

## 历史结论

- 2026-12-19 的现网数据表明热检索已不是旧文档的约 22 ms（全 CPU），本机嵌入也不是旧文档的远端 160 ms 档。现在 hybrid / semantic 约 290 ms、写入 p50 约 770 ms；2026-12-20 的 247 / 89 条样本复核后结论不变：热检索与写入的慢点都在本机嵌入，`points/query`、payload 回读和访问回写均不是主因；不换模型与端点，也不为这组数字加 worker 或拆进程。
- 缓存换持久化实现、队列换 NATS 不改变热路径延迟，带来的是重启后可复用和任务不丢。
- 单次异常长尾优先查写锁超时（`AI_MEMORY_WRITE_LOCK_TIMEOUT`）和 MCP 会话初始化，而不是先怀疑 Qdrant。
