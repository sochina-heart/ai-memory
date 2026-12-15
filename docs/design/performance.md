# 性能参考

以下数字来自正式环境实测与运行日志采样（多核服务器、约 500 个点的小集合），只用于判断瓶颈和容量，不是基准承诺。工具语义见 [usage.md](../guides/usage.md)，部署方式见 [operations.md](../operations/operations.md)。

## 延迟概览

| 场景 | 典型值 |
|---|---|
| 读工具（`memory_get` / `memory_history` / 列表 / 简报 / 健康） | 1–12 ms，`memory_health` 约 5 ms（只读集合信息，不 scroll） |
| 热检索（命中查询向量缓存） | 服务端约 22 ms，全为 CPU（BM25 + 稠密合并 + MMR + 重排 + 序列化） |
| 冷检索（需要调用嵌入接口） | 热检索 + 嵌入，嵌入稳定约 160 ms |
| 写入（`memory_add`） | 约 400 ms，主要是嵌入调用；事实抽取已在后台，不在请求路径上 |
| 后台整理 | distill / evolve / 冷藏扫描会与检索争抢 GIL，p90 可抬到 100–300 ms |

新建 TLS 连接比 keep-alive 多约 10 ms；跨公网链路会增加网络往返延迟，批量操作建议从内网或同机发起。

## 并发与上限

- 单进程（Granian 单 worker）热检索纯 CPU，理论吞吐约 45 qps；并发上来后每请求会明显劣化（单进程一把 GIL）。
- `limit` 增大时耗时上升：`limit=10` 约 21 ms，`limit=20` 约 62 ms；交互式默认建议不超过 10。
- 混合索引 TTL 过期后的首次查询会重建 BM25 索引，约 15 ms，不是主要瓶颈。
- 集合还在几百个点时 Qdrant 走全量扫描（列表 3–7 ms）是正常现象，不要为“提前建 HNSW”调低 `full_scan_threshold`。

## 容量建议

1. **嵌入是主要等待**：读路径约 160 ms、写路径约 310 ms 都在嵌入端点；压延迟只能换更快的嵌入端点或本地模型，并重新评测。
2. **缓存**：查询向量缓存命中可省去嵌入；持久化缓存（Garnet / Redis / SQLite）的收益是重启后仍命中，本身延迟只有 0.1 ms 量级。
3. **队列**：NATS / Redis 的 publish+ack 都在 0.1 ms 量级，差异在可靠性和运维形态，不在延迟。
4. **多 worker 的代价**：BM25 索引、嵌入缓存和写锁各存一份，单进程架构不要随意放大 `workers`；要扩展检索，需拆独立检索进程或端口。
5. **后台任务**：写入频繁时段可调大 `AI_MEMORY_EVOLVE_INTERVAL`，减少后台整理与检索争抢。
6. **复测**：用 `logs/service.out.log` 的 `elapsed_ms` 按工具统计平均值 / p50 / p90 / 最大值；不要拿“全部读工具混合 p50”和单工具数字直接对比。Qdrant 侧关注 `points_count` 与 `indexed_vectors_count` 的比值。

## 历史结论

- 热检索延迟主要花在本地 CPU 计算，不在 Qdrant；外部嵌入是冷查询和写入的头号成本。
- 缓存换持久化实现、队列换 NATS 不改变热路径延迟，带来的是重启后可复用和任务不丢。
- 单次异常长尾优先查写锁超时（`AI_MEMORY_WRITE_LOCK_TIMEOUT`）和 MCP 会话初始化，而不是先怀疑 Qdrant。
