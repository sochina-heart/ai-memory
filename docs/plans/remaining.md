# 不做与暂不排期

截至 2027-01-01。已上线能力以代码、[usage.md](../guides/usage.md) 与 [operations.md](../operations/operations.md) 为准；发布记录见 [CHANGELOG.md](../../CHANGELOG.md)。这里只留明确不做或暂不排期的项。

## 明确不做

- **不把 Granian `workers` 加到 1 以上。** BM25 索引、嵌入缓存和写锁会各存一份。
- **不拆检索进程、不新开端口**，除非当次会话里明确要求现在就拆。2027-01-01 10:49 现网集合 `ai-memory-v5` 5407 点、`indexed_vectors_count=0`。延迟仍用 12-27 19:40 到 12-29 12:21 窗口（当时 4166 点）：`memory_search` p50 752 ms（`embed_ms` 237 ms、重排 344 ms、Qdrant 查询 10 ms），`memory_add` p50 1546 ms（其中 `wait=true` upsert 757 ms）。2026-12-31 23:09 另有一组客户端 `memory_search` 测量，不能和这窗日志 p50 直接比。不要为了这组数字直接加 `workers` 或拆进程，先看 `timing` 分段；测量见 [performance.md](../design/performance.md)。
- **不换嵌入模型和端点。** 现网嵌入是本机 `qwen3-embedding-0.6b`（1024 维，`127.0.0.1:18484`），对话模型是 `deepseek-v4.1-flash-1214`。换模型要整库重嵌，并在 [eval-history.md](../testing/eval-history.md) 另起一行写明模型名，不能和 2026-12-13 的 `text-embedding-v4` 那一行直接比。
- **不把 `workers` 改大来躲后台任务。** distill / evolve / 冷藏扫描不在 `memory_search` 的调用栈里。写入变频繁时加大 `AI_MEMORY_EVOLVE_INTERVAL`，说明在 [operations.md](../operations/operations.md)。
- **不做多租户、端到端加密、文档块版本链。** 见 [open-questions.md](../design/open-questions.md)。按项目删除已经落地，不要对正式环境库执行 `memory_delete_scope`。

## 暂不排期

- **重排模型持续微调**（2026-12-23 确认）：仓库只有 `onnxruntime` / `tokenizers`，缺少训练框架依赖，也需先积累足够的人工决定数据；不排期，除非重新提出或环境条件变化。
- **多模态文档接入**（2026-12-23 确认）：不在考虑范围。
- **检索与写入性能优化**（2026-12-31 确认）：先测量，未测出稳定收益前不改现网默认行为，也不把 p50 降幅写成硬门槛。
- **性能优化候选**（2027-01-02）：重排缓存、HTTP 连接复用、批量嵌入的范围和验收见 [retrieval-performance-followup.md](2027-01-02-retrieval-performance-followup.md)；不新增 Rust 扩展，除非 profile 证明本地纯计算已成为显著热点。
- **伪项目写入约束**（2026-12-31 确认）：本期只提供 dry-run 治理工具，写入和吸收路径不拒绝、不自动映射。
