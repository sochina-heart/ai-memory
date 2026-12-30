# 不做与暂不排期

截至 2026-12-30。已上线能力以代码、[usage.md](../guides/usage.md) 与 [operations.md](../operations/operations.md) 为准；发布记录见 [CHANGELOG.md](../../CHANGELOG.md)。这里只留明确不做或暂不排期的项。

## 明确不做

- **不把 Granian `workers` 加到 1 以上。** BM25 索引、嵌入缓存和写锁会各存一份。
- **不拆检索进程、不新开端口**，除非当次会话里明确要求现在就拆。2026-12-29 18:48 现网集合 `ai-memory-v5` 4257 点、`indexed_vectors_count=0`。延迟仍用 12-27 19:40 到 12-29 12:21 窗口（当时 4166 点）：`memory_search` p50 752 ms（`embed_ms` 237 ms、重排 344 ms、Qdrant 查询 10 ms），`memory_add` p50 1546 ms（其中 `wait=true` upsert 757 ms）。不要为了这组数字直接加 `workers` 或拆进程，先看 `timing` 分段；测量见 [performance.md](../design/performance.md)。
- **不换嵌入模型和端点。** 现网嵌入是本机 `qwen3-embedding-0.6b`（1024 维，`127.0.0.1:18484`），对话模型是 `deepseek-v4.1-flash-1214`。换模型要整库重嵌，并在 [eval-history.md](../testing/eval-history.md) 另起一行写明模型名，不能和 2026-12-13 的 `text-embedding-v4` 那一行直接比。
- **不把 `workers` 改大来躲后台任务。** distill / evolve / 冷藏扫描不在 `memory_search` 的调用栈里。写入变频繁时加大 `AI_MEMORY_EVOLVE_INTERVAL`，说明在 [operations.md](../operations/operations.md)。
- **不做多租户、端到端加密、文档块版本链。** 见 [open-questions.md](../design/open-questions.md)。按项目删除已经落地，不要对正式环境库执行 `memory_delete_scope`。

## 暂不排期

- **重排模型持续微调**（2026-12-23 确认）：仓库只有 `onnxruntime` / `tokenizers`，缺少训练框架依赖，也需先积累足够的人工决定数据；不排期，除非重新提出或环境条件变化。
- **多模态文档接入**（2026-12-23 确认）：不在考虑范围。
- **文档入库扩到纯文本 / PDF 抽字**（2026-12-30 确认）：先不做。
