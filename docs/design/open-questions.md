# 仍有效的结论（2027-01-01）

2026-11-30 至 2026-12-01 的六轮代码审计都已落地。当时的逐条证据带着行号，和现在的文件对不上，这里不再收录。行为以代码和 [usage.md](../guides/usage.md)、[operations.md](../operations/operations.md) 为准。

## 已关

- **N1，核心槽 / 日终 `summary` / distill 事实互不查重。** 代码已在 2026-12-12 落地，2026-12-13 上线；覆盖在 `tests/test_cross_layer_o2.py`（24 条）。`tests/test_cross_layer_dedupe.py` 仍是中断草稿，不要当成覆盖。定时任务「存量近重」默认每天扫描并写入候选，自动合并默认关；AI 预审见 `tests/test_dedupe_review.py` 与 `tests/test_dedupe_review_schedule.py`。2026-12-20 正式环境 85 对待审已按预审结果处理完（合并 78 对、驳回 7 对），待审清零。
- **G11-6，同主题的多条事实不压缩成一条。** 代码已在 2026-12-12 落地，2026-12-13 上线。同 scope + category 满 5 条才写主题卡，库还小，实际很少触发；覆盖在 `tests/test_topic_card.py`。主题卡队列任务 id（如 `topic_card:fact`）不再发给正式环境的 Qdrant `retrieve`；本地已修，覆盖在 `tests/test_review_gone_points.py` 与 `tests/test_topic_card.py`，尚未部署。
- **G3，没有可对外比较的长期记忆评测。** `docs/testing/eval-history.md` 的现网自造题标尺已积累多行基线：2026-12-12 `recall@5 0.790 / top1 0.205`，2026-12-13 `0.960 / 0.760`，2026-12-19（嵌入 `qwen3-embedding-0.6b`）`0.950 / 0.635`，2026-12-21 20:40（DashScope 重排已开）`0.945 / 0.805`，2026-12-24 18:08（修订失效 gold 后，分母 199）`0.965 / 0.844`，2026-12-26 11:16（修订 17 条 gold project，`gold_project_stale=0`）`0.935 / 0.829`；题面由记忆正文反推，只作前后对比。协议与脚本在 `scripts/eval-recall.py`，消融与弃答门槛取舍同文档。正式环境代理指标仍是 `GET /dashboard/feedback`。

## 明确不做

- **上下文窗口**（G2）。服务看不到客户端的 token 预算。滑动和挤出留在客户端。
- **多租户 / owner 隔离**（G4）。一把 token、global 加 project。第二个人用之前再谈。
- **会话记忆层**（G13）。MCP 没有会话边界。`session_id` 若要留，只作 `provenance.ref`，不建 scope、不参与检索。
- **写入时同步抽事实**（G6）。原文立刻落库，模型只在后台 distill / evolve。
- **端到端加密**。嵌入、检索和整理都要明文。远程备份是 AES-GCM；本地没有 `AI_MEMORY_BACKUP_KEY` 时仍是明文归档。
- **换掉 Neo4j**（G9）。图是可选附加，Qdrant 仍是正文的真相源。超时、熔断和「已配置 / 已连通」已经分开。2026-12-13 起投影（`7687`）已退役并删除，图只走 Graphiti（`7688`）；`neo4j` 档案仍在库里标 `retired`，回滚要用，不要删。
- **文档块不走版本链**。正文变化保留原来的 memory id，`source=document` 不蒸馏。删文档记忆时清掉图上因此变空的实体。不要改成 `supersedes` 版本链，也不要给派生 fact 标 `stale`。
- **类型检查、CI 里的活 Qdrant**。集成测试用 `AI_MEMORY_INTEGRATION=1` 手动跑。

## 已经落地、不要再按旧缺口排期

写入余弦近重（`AI_MEMORY_DEDUPE_COSINE`，默认 0.92；旧句被新句严格包含时改为 `supersedes`）、检索 MMR、实体 `key`、核心记忆三块、`valid_from`、`memory_feedback`、编号步骤整段存成 `workflow`、冷藏按未使用天数、机密五档加 `secret_ref`、`sensitivity=private`。对照见 [memory-approaches.md](memory-approaches.md)。
