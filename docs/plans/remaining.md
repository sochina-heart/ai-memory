# 先不做

还没做的功能在 [new-features.md](new-features.md)。已经上线的能力以代码和 [usage.md](../guides/usage.md) 为准。这里只留明确先不做的项。

- **不把 Granian `workers` 加到 1 以上。** BM25 索引、嵌入缓存和写锁会各存一份。
- **不拆检索进程、不新开端口**，除非当次会话里明确要求现在就拆。2026-12-19 现网集合 `ai-memory-v5` 约 2727 点：keyword 约 30 ms，命中查询向量缓存后的 hybrid / semantic 约 290 ms，写入 p50 约 770 ms（前台嵌入约 57 ms）。不要为了这组数字直接加 `workers` 或拆进程，先看 `timing` 分段；测量见 [performance.md](../design/performance.md)。
- **不换嵌入模型和端点。** 现网嵌入是本机 `qwen3-embedding-0.6b`（1024 维，`127.0.0.1:18484`），对话模型是 `deepseek-v4.1-flash-1214`。换模型要整库重嵌，并在 [eval-history.md](../testing/eval-history.md) 另起一行写明模型名，不能和 2026-12-13 的 `text-embedding-v4` 那一行直接比。
- **不把 `workers` 改大来躲后台任务。** distill / evolve / 冷藏扫描不在 `memory_search` 的调用栈里。写入变频繁时加大 `AI_MEMORY_EVOLVE_INTERVAL`，说明在 [operations.md](../operations/operations.md)。
- **不做多租户、端到端加密、文档块版本链。** 见 [open-questions.md](../design/open-questions.md)。按项目删除已经落地，不要对正式环境库执行 `memory_delete_scope`。
