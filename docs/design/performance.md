# 性能参考

以下数字来自 NAS 正式环境实测与日志采样，只用于判断瓶颈和容量，不是基准承诺。工具语义见 [usage.md](../guides/usage.md)，部署方式见 [operations.md](../operations/operations.md)。

当前口径（2027-01-01 10:49）：集合 `ai-memory-v5`，5407 个点，`indexed_vectors_count=0`；本机嵌入 `qwen3-embedding-0.6b` 1024 维，对话模型 `deepseek-v4.1-flash-1214`。DashScope 重排已开。采样窗口是 2026-12-27 19:40 到 12-29 12:21 的 `logs/service.out.log`，当时集合 4166 点。这一窗的 NAS 进程仍直连 Garnet 取查询向量。2026-12-29 14:10 已把本机 LRU 和 1 秒缓存超时部署到 NAS；上表数字仍是部署前窗口。

## 延迟概览

| 场景 | 典型值 |
|---|---|
| `memory_search` | 2720 次，p50 752.2 ms，p90 1204.9 ms。分段：`embed_ms` p50 236.5，`query_ms` p50 9.7，`rerank_ms` p50 344.2 |
| 缓存命中 | 1865 次（68.6%），检索 p50 658 ms，`embed_ms` p50 220.7 ms |
| 缓存未命中 | 855 次，检索 p50 1004 ms，`embed_ms` p50 530.3 ms；本机嵌入 `call_ms` p50 55.3 ms |
| `memory_add` | 129 次，p50 1546.2 ms。分段：嵌入 p50 106.8 ms，`wait=true` upsert p50 756.6 ms |
| Qdrant 查询 | p50 约 10 ms。现网 `indexed_vectors_count=0`，全量扫描是正常现象 |
| 读工具（`memory_get` / `memory_history` / 列表 / 简报 / 健康） | 小操作约数毫秒到十余毫秒；简报仍高于单次检索以外的轻量读 |

远程重排超时是 3000 ms。这一窗有 3 次 `rerank timed out after 3000 ms`，超时后回退原 RRF 顺序。查询向量缓存按原文精确匹配。部署前 Garnet 在 VPS `10.147.17.150:6379`，命中要跨 ZeroTier 做 `GET + LREM + RPUSH`，所以 `embed_ms` 仍在 200 ms 以上。2026-12-29 10:04 Garnet 卡住时，一次检索被当时 30 秒的缓存超时拖到 30.5 s。写入变慢主要在 `wait=true` upsert，嵌入仍约 107 ms。

2026-12-19 采样时嵌入车道已在跑，前台 `wait_ms` 为 0。新建 TLS 连接比 keep-alive 多约 10 ms；跨公网链路会增加网络往返延迟，批量操作建议从内网或同机发起。

## 并发与上限

- 单进程（Granian 单 worker）不要随意放大 `workers`：BM25 索引、嵌入缓存和写锁各存一份。
- 现网集合 5407 点，`indexed_vectors_count=0`，Qdrant 走全量扫描是正常现象，不要为「提前建 HNSW」调低 `full_scan_threshold`。
- 混合索引 TTL 过期后的首次查询会重建 BM25 索引，不是主要大头。
- 复测仍看同一条搜索后面的 `timing` 行：`embed_ms`、`query_ms`、`payload_ms`、`stamp_ms`、`rerank_ms`、`inject_ms`、`rewrite_ms`。`memory_add` 看 `exact_ms`、`embed_ms`、`lock_ms`、`near_ms`、`upsert_ms`。

## 容量建议

1. **嵌入是本机服务，不是远端差异**：现网嵌入服务在 `127.0.0.1:18484`（`qwen3-embedding-0.6b`），嵌入调用只占写入的一小段；嵌入车道把前台写入和后台抽取分开。要再降延迟先看分段，换模型必须整库重嵌并重跑评测。
2. **缓存**：正式环境查询向量缓存用 Garnet（`memory` 是缺省回退）。代码路径是本机 LRU 先查，未命中再向 Garnet 回填；Redis / Garnet 写穿异步。缓存套接字超时 1 秒。2026-12-29 14:10 已部署；上表数字仍是部署前的 Garnet 直连口径。
3. **队列**：正式环境整理和图队列用 NATS；publish+ack 在 0.1 ms 量级，收益是可靠性和运维形态。
4. **多 worker 的代价**：BM25 索引、嵌入缓存和写锁各存一份，单进程架构不要随意放大 `workers`；要扩展检索，需拆独立检索进程或端口。
5. **后台任务**：写入频繁时段可调大 `AI_MEMORY_EVOLVE_INTERVAL`，减少后台整理与检索争抢。
6. **复测**：用 `logs/service.out.log` 的 `elapsed_ms` 按工具统计平均值 / p50 / p90 / 最大值；不要拿「全部读工具混合 p50」和单工具数字直接对比。Qdrant 侧关注 `points_count` 与 `indexed_vectors_count` 的比值。判断缓存命中看检索前有没有 foreground embed，不要用 `embed_ms` 低于 50 ms。

## 历史结论

- 2026-12-19 / 12-20：集合约 2700 点。hybrid 约 288 ms（同一句第二次），semantic 约 293 ms；`memory_add` 当天 p50 约 770 ms。2026-12-20 复核 `memory_search timing` 247 条：`embed_ms` 中位 551.2 ms，`query_ms` 中位 9.8 ms。当时热检索与写入的慢点都在本机嵌入。
- 2026-12-24：采样窗口集合 3507 点，当次 health 为 3527 点。`memory_search` p50 718 ms，其中嵌入 p50 259 ms、重排 p50 360 ms、Qdrant 查询 p50 10 ms；`memory_add` p50 598 ms。热路径仍靠近这组外部等待，不为这组数字加 worker、拆进程、换嵌入或强制 HNSW。
- 2026-12-26：当次 health 为 3857 点。`memory_search` p50 671 ms，其中嵌入 p50 230 ms、重排 p50 350 ms、Qdrant 查询 p50 10 ms；`memory_add` p50 1384 ms，其中嵌入 p50 105 ms、`wait=true` upsert p50 742 ms。检索仍靠近嵌入和远程重排；写入这窗的大头在 Qdrant upsert，不为这组数字加 worker、拆进程、换嵌入或强制 HNSW。
- 2026-12-29：窗口内集合 4166 点。`memory_search` p50 752 ms，其中 `embed_ms` p50 237 ms、重排 p50 344 ms、Qdrant 查询 p50 10 ms；缓存命中率约 68.6%。`memory_add` p50 1546 ms，其中嵌入 p50 107 ms、`wait=true` upsert p50 757 ms。不为这组数字加 worker、拆进程、换嵌入或强制 HNSW。
- 单次异常长尾优先查写锁超时（`AI_MEMORY_WRITE_LOCK_TIMEOUT`）、远程重排超时、缓存超时和 MCP 会话初始化，而不是先怀疑 Qdrant。
- 2026-12-31 23:09：本机经现网 MCP 测集合 `ai-memory-v5`，当时 `memory_health` 为 4966 点，`indexed_vectors_count=0`，DashScope 重排开启，`rrf_k=10`，嵌入缓存 `garnet`。同一问句 warmup 后连续 3 次 `memory_search`（`limit=5`，project=`ai-memory`）的客户端 `elapsed_ms` 为 435.5、1129.2、374.7，p50 435.5 ms。这组数字含客户端往返，MCP 响应没有 `timing` 分段，不能和上表日志窗口的 p50 直接比。写入测量会写入共用库，本轮没有测 `memory_add`。未改现网默认检索或写入行为，也不把 p50 降幅写成验收门槛。
- 2027-01-01 10:49：当次 `memory_health` 为 5407 点，`indexed_vectors_count=0`。点数只作容量参考，延迟仍以上面的日志窗口和 12-31 客户端测量为准。
