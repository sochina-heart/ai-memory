# 还没做的

已经上线的能力以代码和 [usage.md](../guides/usage.md) 为准。这里只留还没动、以及明确先不做的项。

## 先不做

- **不把 Granian `workers` 加到 1 以上。** BM25 索引、嵌入缓存和写锁会各存一份。
- **不拆检索进程、不新开端口**，除非当次会话里明确要求现在就拆。热检索大约 22ms 是 CPU，嵌入才是 160ms 这一档；现在的并发远低于单进程大约 45 qps 的上限。测量见 [performance.md](../design/performance.md)。
- **不换嵌入模型和端点。** 协议钉的是 `text-embedding-v4`。换成本地模型之后的数字不能和 [eval-history.md](../testing/eval-history.md) 里 2026-12-13 那一行比，要另起一行并写明模型名。
- **不把 `workers` 改大来躲后台任务。** distill / evolve / 冷藏扫描不在 `memory_search` 的调用栈里。写入变频繁时加大 `AI_MEMORY_EVOLVE_INTERVAL`，说明在 [operations.md](../operations/operations.md)。
- **不做多租户、端到端加密、文档块版本链。** 见 [open-questions.md](../design/open-questions.md)。按项目删除已经落地，不要对正式环境库执行 `memory_delete_scope`。

## 还没生成的用例

功能改动不写测试代码。需要覆盖的行为写进 `docs/testing/` 一份新清单，由其他会话生成 `tests/`。解释器 `.venv/bin/python`。已经进套件的行为不要再写一份清单。

- [缺口形状与审核「不进检索」](../testing/2026-12-13-pending-gap-shape-review-search.md)
- [失败路径日志](../testing/2026-12-13-pending-log-paths.md)
