# 嵌入车道

2026-12-18。代码已落在 `app/embed_lane.py`，前台嵌入走 `OpenAICompatEmbedder`，Graphiti 的分批嵌入单独占后台车道。distill、absorb、日终总结和文档入库线程标成后台，Graphiti 和 distill 循环在取下一条任务前让路。2026-12-19 已部署到 NAS 现网，嵌入车道在跑，采样窗口前台 `wait_ms` 为 0。用例已落在 [tests/test_embed_lane.py](../../tests/test_embed_lane.py)。目标是写入和后台抽取同时发生时，前台不再和后台抢同一台嵌入服务。

热检索、HNSW、Granian `workers` 不在这次里。换嵌入模型、先返回编号再后台嵌，也不在这次里。

## 测到的数

2026-12-18 11:13（CST）从当天 2026-12-17 23:04 起的 NAS 进程日志采样。集合 `ai-memory-v5`，约 2540 条，`indexed_vectors_count` 为 0。嵌入是本机 `qwen3-embedding-0.6b`（1024 维），地址 `http://127.0.0.1:18484/v1/embeddings`。语言模型仍是远端。

| 调用 | 样本 | 结果 |
|---|---|---|
| `memory_add` | 43 | p50 637 ms，p90 877 ms，最大 1096 ms，最快 270 ms |
| 同上，按小时 | — | 08:00 的 p50 约 515 ms，11:00 约 792 ms |
| `memory_absorb` 入队 | 10 | p50 197 ms |
| `memory_absorb` 后台抽取 | 10 | p50 13.5 s，最大 19.2 s |
| Graphiti `add_episode` | 与慢写入相邻的一笔 | 7.2 s |
| `memory_core_get` | 389 | p50 9.8 ms |
| `memory_brief` | 1 | 300.5 ms，单次，不能当分布 |

最慢的几笔写入旁边有 Graphiti 的 `add_episode`。搜索路径已经不再等 Graphiti；absorb 也是入队后就返回。请求变慢的是嵌入服务被两边同时打。

## 为什么会抢

新文本的 `memory_add` 要等嵌入算完、Qdrant 写入完成才返回。完全相同的文本在嵌入之前就返回，不再打模型。

Graphiti 抽实体时用的是同一个 `EMBED_BASE_URL`，客户端在 `app/graphiti_memory.py` 的 `_ChunkedEmbedder`，不经过 `app/ai_memory_write.py` 的 `_embed_new_items`。它和前台写入会同时打 `18484`。本机这一个小模型同时接两笔时，每一笔都变慢。

`memory_absorb` 的大模型调用在远端，不占这台嵌入服务。抽出的事实再写入时，才会回来打 `18484`。distill、reflect 的写入也一样。

Graphiti 消费循环在 `_graphiti_loop`，一次一条。absorb 由 `_distill_loop` 里的 `drain_absorb_job` 一次一条。两条循环不共用一把嵌入锁，所以仍会和前台重叠。Graphiti 的嵌入 HTTP 跑在它自己的事件循环线程上，不能靠消费线程上的标记。

## 不改的约定

- 返回的编号必须已经能搜到原文。嵌入和 Qdrant 写入留在 `memory_add` 返回之前。
- 不换嵌入模型，不改维度，不整库重嵌。
- 不把 Granian `workers` 加到 1 以上。
- 不为现在这批点（2026-12-19 约 2727 条）去建 HNSW，也不把热检索再改写成 Rust。2026-12-19 现网采样命中查询向量缓存后的 hybrid / semantic 约 288 / 293 ms，先看 `timing` 分段。
- 车道只包住打到嵌入服务的那一下 HTTP。Graphiti 和 absorb 的大模型调用在远端，一次几秒到十几秒，不能拿着车道。否则一笔 7 秒的实体抽取会把写入全部堵住。

## 车道

进程内一条嵌入车道，同一时刻只允许一个调用打到 `18484`。

- **前台**：搜索、`memory_add`、`memory_update`、核心槽写入。有人在等就插到后台前面。
- **后台**：Graphiti 的向量，以及 distill、absorb、reflect 触发的写入。前台有人排队时，不开始下一次嵌入调用。

前台最多只等当前这一笔向量算完，不等整段抽取。正在飞的一笔 HTTP 不中途打断。

落点：

1. 新模块负责车道。记下每次是前台还是后台、等了多久、嵌入服务本身花了多久。
2. 前台入口接上：`app/ai_memory_write.py` 里写入前的嵌入、更新和核心槽；`app/store.py` 和 `app/ai_memory_runtime.py` 里的搜索嵌入。请求线程默认前台。
3. `app/graphiti_memory.py` 的分批嵌入直接占后台车道。单条 `create` 也占车道，跟调用方：请求线程是前台，消费线程标过后台之后同一次调用是后台。两条都在 Graphiti 自己的事件循环上，不靠消费线程的上下文变量自己传过去。同一循环上重叠的嵌入先排成一队，再进进程车道。
4. `_distill_loop` 和 `_graphiti_loop` 开头标明后台，使它们内部再调用 `memory_add` 也走后台。
5. 两条循环在取下一条任务之前看一眼：前台有人在等嵌入，就先睡再取。正在跑的那条让它跑完。Graphiti 已经一条一条抽，absorb 已经一次一条，这里只是两段之间让路。

## 顺序

1. 加上车道和日志。
2. 接上前台入口。
3. Graphiti 分批嵌入改走后台。
4. distill、absorb、reflect 标成后台，循环里让路。
5. 本地先对行为：前台嵌入进行时，后台嵌不会同时打出去；前台一到，下一条后台嵌入会等。不写 `tests/`，用例另记待测清单。
6. 2026-12-19 已上 NAS 现网；采样窗口前台 `wait_ms` 为 0，当天 `memory_add` p50 约 770 ms、前台嵌入约 57 ms。Graphiti 队列里的抽取仍会做完，只是让开有人写的那几秒。

验收看 `logs/service.out.log` 里新的车道日志，加上同一窗口的 `memory_add` `elapsed_ms`。不要拿单次 `memory_brief` 或混合工具的 p50 来比。

## 以后另开

换更小或更快的嵌入模型才能把大约 600 ms 的底再降下来。维度一变就要整库重嵌，并在 `docs/testing/eval-history.md` 另起一行写明模型名。

先返回编号、后台再嵌，返回时原文还搜不到，破坏现在的写入约定。
