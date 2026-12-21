# 常见的智能体记忆管理（2026）

这是 2026 年 11 月前后公开资料里反复出现的三种做法，用来对照本仓库，不是选型广告。材料来自 Mem0 文档、Letta / MemGPT 的分层说明，以及 Zep / Graphiti 的时间轴模型。

三家的共同点：库可以变大，检索时再决定拿什么出来。物理删除留给显式操作或合规保留期，不靠「太旧了就丢掉」。

## Mem0：写入时整理

每轮对话先抽出事实，再和已有记忆比较，然后新增、跳过，或在旧版流程里改写、删除。留下来的是短事实，不是对话原文，所以之后的检索便宜。

遗忘分成两档，都不靠扫全表删除：

- `expiration_date` 到期后，`search` 和列表不再返回。记录还在，按 id 仍能读到，清掉日期就恢复。日期按 UTC 的日历日计算，到期日当天仍然可见。
- Memory Decay 是可选的排序偏置，默认关闭。刚被搜到的记忆排名大约乘 1.5，很久没被用到的最低大约乘 0.3。它不会把候选滤成零。

## Letta / MemGPT：分层，挤掉的是上下文

记忆分三层：

| 层 | 放什么 | 谁来改 |
|---|---|---|
| 核心记忆 | 一小块永远在提示词里的文本，例如身份和用户偏好 | 模型用工具自己改写 |
| 回忆 | 对话原文，可搜索 | 队列满了就移出窗口，原文还在 |
| 档案 | 不需要常驻的长事实，向量检索 | 模型写入；删除多半是开发者接口 |

上下文快满时，队列把较老的消息赶出去，换成一段滚动摘要。被赶走的消息不再出现在当前提示词里，仍能按历史搜回来。空闲时还有一次后台整理，把近期对话收成教训，不占用当轮回复。

## Zep / Graphiti：矛盾用时间关掉，不抹掉

对话或记录先原样留下当出处，再抽成实体和关系。一条事实带两套时间：世界上何时为真，系统何时得知或推翻。

新事实和旧事实冲突时，旧边写上失效时间。问「现在怎样」时跳过已失效的；问「当时怎样」时旧事实还在。物理删除是企业版的保留策略，和相关性无关。

## 和本仓库的对应

| 常见做法 | 这里现在的行为 |
|---|---|
| 写入时用模型抽事实并合并 | 原文立刻入库。后台再抽短事实，已有事实会跳过，冲突的旧事实写 `invalid_at`。路径和命令不进这一步 |
| 到期隐藏 | `expiration_date`，当天 UTC 仍可见；`memory_get` 仍能读到 |
| 检索时按新旧升降权 | 搜索命中按最近使用乘 `0.3`–`1.5`（`AI_MEMORY_ACCESS_HALF_LIFE_DAYS`，默认 14 天），再乘质量因子（约 `0.85`–`1.25`）。brief 仍按类别 × 21 天半衰期 × 质量因子，只有被搜过的记忆才再乘访问衰减 |
| 软冷藏 | 未使用满 `AI_MEMORY_COLD_AFTER_DAYS`（默认 64 天）的非核心记忆标 `storage_tier=cold`，默认检索跳过；`include_cold=true` 或命中回热。天数与排序半衰期分开。仍留在同一 Qdrant 集合，不做第二层存储 |
| 版本链 | 显式取代写双向 `supersedes` / `superseded_by`。`memory_history` 展开整条链；`memory_get` 给 `version_prev` / `version_next` |
| Reflexion | 客户端是 Actor；`memory_reflect` 跑 Evaluator + Self-Reflection，教训 `source=__self_evo__`。`cited_ids` 增加 `cite_count`，并可更新 `data/rerank.json` |
| provenance | `provenance_writer/method/confidence/ref`，自动绑 `provenance_scope` |
| 可学习重排 | 固定因子 + 在线权重（access/quality/cite），无离线训练 |
| 常驻一小块核心记忆 | `memory_core_set` / `memory_core_get`。每个 scope 三块：`who`、`where`、`task`。合计上限 `AI_MEMORY_CORE_MAX_CHARS`（默认 2000），`who` 一半，另外两块各四分之一。不传 `slot` 仍写 `who`。替换和清空只动这一块，上一版留下，`memory_core_history` / `memory_core_restore` 回退。`memory_brief` 的 `core` 按 who、where、task 返回，不占排名名额 |
| 对话队列满了就摘要并移出窗口 | 不在这个服务里。服务看不到客户端的上下文窗口 |
| 空闲时整理 | 后台空闲时每 10 分钟补几条还没整理的原文。大约每 30 分钟再复查一批有效事实，矛盾的写失效时间，换措辞的不动。本地 0 点仍写日终 `summary`。另有软冷藏扫描 |
| 矛盾留下失效时间 | `supersedes` 写入双向链和 `invalid_at`。默认检索跳过。`as_of`（`YYYY-MM-DD` 或 ISO 时间）按当时是否仍有效来返回 |
| 图数据库 | 可选 Graphiti（Graphiti 之外的旧 Neo4j 投影已退役）：`Memory -[:SUPERSEDES]-> Memory` 等版本链与实体关系由 Graphiti 维护。未配置则关闭。图写失败不影响 Qdrant |

本仓库的 CRUD / 嵌入 / LLM 由 `app/store.py` 直连 Qdrant 与 OpenAI 兼容端点。记忆正文写在自己的 Qdrant 里，不上传云端。环境变量统一用 `AI_MEMORY_*` 前缀。

## 另外三家（2026 年 12 月的口径）

| 系统 | 记忆怎么组织 | 谁负责写入 | 和这里的差别 |
|---|---|---|---|
| LangMem | 语义 / 情景 / 程序三类，落在 LangGraph Store | 图里的 workflow 自己改写 | 只有用了 LangGraph 才划算。这里的程序记忆是一条 `workflow`：编号步骤整段保存，检索命中任一步都返回整段。跟仓库走的流程仍放在仓库文件里 |
| Cognee | 文档 → 实体关系 + 向量的可配置管线（ECL） | 管线批量摄入 | 面向文档库和跨文档推理。这里是交互式写入的流水记忆，没有摄入管线 |
| Memobase | 用户画像 | 后台归纳用户属性 | 记的是「人」。这里记项目和决策，scope 靠 git remote，和具体机器无关 |

## 边界

这几家的共同前提是「库会很大，检索时再挑」。分歧在写入和结构：

- **写入放不放模型**。Mem0 在写入路径上抽事实并合并；这里原文立刻落库，模型只在后台 distill / evolve 里跑。同 scope 余弦达到 `AI_MEMORY_DEDUPE_COSINE`（默认 0.92）时沿用旧 id。归一化后旧正文是新正文的真子集，则写入新记忆并 `supersedes` 旧的。换一种说法、又没有包住旧句，不另写一条。
- **图是不是查询面**。Zep / Graphiti、Cognee 把图当一等公民；这里的 Graphiti 是可选附加层（旧 Neo4j 投影已退役），`related` 是一跳的实体共享，不做多跳遍历。
- **管不管上下文窗口**。Letta 的核心价值是把上下文当 RAM 调度；这个服务看不到客户端的窗口，只提供 `brief` 和 `core`。
- **有没有公开基准**。Mem0 有 LOCOMO，Zep 有 LongMemEval。这里只有 `tests/eval_set.py` 里的固定小语料和只对内使用的现网召回标尺（`scripts/eval-recall.py`），质量主张只能对内比较，不对外比。

定位上这是单实例、少项目的个人记忆服务，不是多租户 SaaS 记忆层。多租户隔离、托管、SDK 生态不在范围内。
