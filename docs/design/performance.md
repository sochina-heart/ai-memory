# 性能参考

以下数字来自 NAS 正式环境实测与日志采样，只用于判断瓶颈和容量，不是基准承诺。工具语义见 [usage.md](../guides/usage.md)，部署方式见 [operations.md](../operations/operations.md)。

当前口径（2026-12-26）：集合 `ai-memory-v5`，3857 个点，`indexed_vectors_count=0`；本机嵌入 `qwen3-embedding-0.6b` 1024 维，对话模型 `deepseek-v4.1-flash-1214`。DashScope 重排已开。采样窗口是 2026-12-25 23:17 重启之后的 `logs/service.out.log`。

## 延迟概览

| 场景 | 典型值 |
|---|---|
| `memory_search` | 2421 次，p50 670.8 ms，p90 1139.5 ms。分段：`embed_ms` p50 229.6，`query_ms` p50 9.6，`rerank_ms` p50 349.6 |
| `memory_add` | 46 次，p50 1384.1 ms。分段：嵌入 p50 104.6 ms，`wait=true` upsert p50 741.8 ms |
| Qdrant 查询 | p50 约 10 ms。现网 `indexed_vectors_count=0`，全量扫描是正常现象 |
| 读工具（`memory_get` / `memory_history` / 列表 / 简报 / 健康） | 小操作约数毫秒到十余毫秒；简报仍高于单次检索以外的轻量读 |

远程重排超时是 3000 ms。这一窗有 3 次 `rerank timed out after 3000 ms`，超时后回退原 RRF 顺序。查询向量缓存按原文精确匹配，这批 2421 次检索里 `embed_ms` 低于 50 ms 的次数是 0。写入变慢主要在 `wait=true` upsert，嵌入仍约 105 ms。

2026-12-19 采样时嵌入车道已在跑，前台 `wait_ms` 为 0。新建 TLS 连接比 keep-alive 多约 10 ms；跨公网链路会增加网络往返延迟，批量操作建议从内网或同机发起。

## 并发与上限

- 单进程（Granian 单 worker）不要随意放大 `workers`：BM25 索引、嵌入缓存和写锁各存一份。
- 现网集合 3857 点，`indexed_vectors_count=0`，Qdrant 走全量扫描是正常现象，不要为「提前建 HNSW」调低 `full_scan_threshold`。
- 混合索引 TTL 过期后的首次查询会重建 BM25 索引，不是主要大头。
- 复测仍看同一条搜索后面的 `timing` 行：`embed_ms`、`query_ms`、`payload_ms`、`stamp_ms`、`rerank_ms`。`memory_add` 看 `exact_ms`、`embed_ms`、`lock_ms`、`near_ms`、`upsert_ms`。

## 容量建议

1. **嵌入是本机服务，不是远端差异**：现网嵌入服务在 `127.0.0.1:18484`（`qwen3-embedding-0.6b`），嵌入调用只占写入的一小段；嵌入车道把前台写入和后台抽取分开。要再降延迟先看分段，换模型必须整库重嵌并重跑评测。
2. **缓存**：正式环境查询向量缓存用 Garnet（`memory` 是缺省回退）；持久化收益是重启后仍命中，调用本身延迟只有 0.1 ms 量级。当前独特问句流量下，查询向量缓存帮不上这批样本。
3. **队列**：正式环境整理和图队列用 NATS；publish+ack 在 0.1 ms 量级，收益是可靠性和运维形态。
4. **多 worker 的代价**：BM25 索引、嵌入缓存和写锁各存一份，单进程架构不要随意放大 `workers`；要扩展检索，需拆独立检索进程或端口。
5. **后台任务**：写入频繁时段可调大 `AI_MEMORY_EVOLVE_INTERVAL`，减少后台整理与检索争抢。
6. **复测**：用 `logs/service.out.log` 的 `elapsed_ms` 按工具统计平均值 / p50 / p90 / 最大值；不要拿「全部读工具混合 p50」和单工具数字直接对比。Qdrant 侧关注 `points_count` 与 `indexed_vectors_count` 的比值。

## 历史结论

- 2026-12-19 / 12-20：集合约 2700 点。hybrid 约 288 ms（同一句第二次），semantic 约 293 ms；`memory_add` 当天 p50 约 770 ms。2026-12-20 复核 `memory_search timing` 247 条：`embed_ms` 中位 551.2 ms，`query_ms` 中位 9.8 ms。当时热检索与写入的慢点都在本机嵌入。
- 2026-12-24：采样窗口集合 3507 点，当次 health 为 3527 点。`memory_search` p50 718 ms，其中嵌入 p50 259 ms、重排 p50 360 ms、Qdrant 查询 p50 10 ms；`memory_add` p50 598 ms。热路径仍靠近这组外部等待，不为这组数字加 worker、拆进程、换嵌入或强制 HNSW。
- 2026-12-26：当次 health 为 3857 点。`memory_search` p50 671 ms，其中嵌入 p50 230 ms、重排 p50 350 ms、Qdrant 查询 p50 10 ms；`memory_add` p50 1384 ms，其中嵌入 p50 105 ms、`wait=true` upsert p50 742 ms。检索仍靠近嵌入和远程重排；写入这窗的大头在 Qdrant upsert，不为这组数字加 worker、拆进程、换嵌入或强制 HNSW。
- 缓存换持久化实现、队列换 NATS 不改变热路径延迟，带来的是重启后可复用和任务不丢。
- 单次异常长尾优先查写锁超时（`AI_MEMORY_WRITE_LOCK_TIMEOUT`）、远程重排超时和 MCP 会话初始化，而不是先怀疑 Qdrant。
