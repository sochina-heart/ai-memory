# 部署、配置与排障

工具语义和项目标识见 [usage.md](../guides/usage.md)。英文版：[operations.en.md](operations.en.md)。本文以 NAS 正式环境为例：后端在 `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory`（systemd 服务 `ai-memory-mcp.service`，解释器 `.runtime/venv`），页面静态目录在 `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory-web`，由 8443 的 nginx 提供；API / MCP 仍走 8765。其他环境按实际路径和地址替换。

## 组件

| 项 | 说明 |
|---|---|
| 服务 | `ai-memory-mcp.service`（systemd，`Restart=always`，`enabled`） |
| 代码 | 正式环境 `/tmp/zfsv3/sata11/18574262289/data/document/ai-memory/app/`，运行目录为同级目录；下文 `<app-dir>` 指它 |
| Python | 3.14（推荐装在 `<app-dir>/.runtime/venv`，见 [pyproject.toml](../../pyproject.toml)） |
| LLM / Embedding | OpenAI 兼容端点；正式环境嵌入本机 `qwen3-embedding-0.6b`（1024 维，`http://127.0.0.1:18484/v1/embeddings`），对话模型 `deepseek-v4.1-flash-1214` |
| 向量库 | Qdrant，REST `6333` / gRPC `6334`，TLS；正式环境 `192.168.0.100:6333`，collection `ai-memory-v5` |
| 监听 | 默认 `127.0.0.1:8765`；正式环境对外由反代提供 HTTPS 8765（API / MCP），页面由独立 nginx 8443 提供 `ai-memory-web` |
| TLS | 服务端证书与私钥路径见 `AI_MEMORY_TLS_CERT` / `AI_MEMORY_TLS_KEY`；签发 CA 需同步给客户端做链校验，见 [Linux 集成](../guides/client-integration-linux.md) 与 [CLI 说明](../guides/cli.md) |
| 日志 | `<app-dir>/logs/service.out.log`、`logs/ai-memory-mcp.log`（按日轮转，gzip，默认保留 30 天） |

### Qdrant 访问地址

代码默认 `127.0.0.1:6333/6334`，适合 Qdrant 与记忆服务同机部署。远程 Qdrant 只改 IP / 主机名和端口，协议保持 HTTPS + CA。

```env
AI_MEMORY_QDRANT_HTTPS=true
AI_MEMORY_QDRANT_CA=/path/to/certs/qdrant-ca.pem
AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME=false
```

`AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME` 默认 `true`。设为 `false` 只校验这条 CA 签发的证书，不核对主机名：同 CA 下换成另一张名字的证书也会被接受。只在证书 SAN 对不上 `AI_MEMORY_QDRANT_HOST`、并且网络路径可信时关闭。关闭后进程启动和配置页连通性探测都会打 warning。

`6333/6334` 使用 TLS。正式环境 Qdrant 在 `192.168.0.100:6333`（HTTPS），当前集合 `ai-memory-v5`（1024 维）。混合检索在服务层做，不依赖 Qdrant 稀疏向量槽。向量宽度和 `AI_MEMORY_EMBED_DIMS` 不一致时拒绝启动，需换 `AI_MEMORY_COLLECTION` 并重灌。

启动时会读取 `AI_MEMORY_EMBED_MODEL`、`AI_MEMORY_EMBED_DIMS`，与 `data/embed.json` 记录的模型、维度比对。一致就直接监听；不一致或文件不存在且集合已有点时，先按正文重算向量，成功后把模型和维度写入 `.env` 与 `data/embed.json`。进度在 `data/reembed.json`，中断后再次启动从剩余点继续；嵌入按 32 条一批请求，落库逐点写。新向量长度和 `AI_MEMORY_EMBED_DIMS` 不一致会停下并报错。也可单独执行 `python -m app.ai_memory_mcp --reembed`。

### 图库（可选）

`app/graphiti_memory.py` 通过 `AI_MEMORY_GRAPHITI_URI` 写入独立图库；Graphiti 地址、用户和密码保存在 `data/secrets.sqlite` 的 `graphiti` profile（密文），启动时 overlay 为 `AI_MEMORY_GRAPHITI_URI` / `_USER` / `_PASSWORD` / `_DATABASE`。URI 留空则关闭图通道，Qdrant 读写不受影响。

旧的 Neo4j 投影通道已退役：`secret_store` 的 `neo4j` 种类 `retired=True`，`export_environ()` 不再导出 `AI_MEMORY_NEO4J_*`，`graph_store` 的投影策略恒假；档案和密文仍留在 `data/secrets.sqlite`，不要删除，回滚可能用到。图只走 Graphiti。

已经落库的原文仍可用同一套配置重建实体边（不改 Qdrant 正文）：

```text
python -m app.relink
python -m app.ai_memory_mcp --relink
python -m app.relink --dead-letter
```

`--dead-letter` 只重放 `data/graphiti-dead-letter*.jsonl` 里抽取重试用尽的条目。`relink` 的保护名单目前只列了旧集合名 `ai-memory-v4`，非本机 Neo4j 目标也默认拒绝写入；现网运行集合是 `ai-memory-v5`。补给正式环境旧原文需在受控环境显式放行目标后再运行同一条命令。

还在用绝对路径 scope 的记忆，用 `memory_migrate_project` 迁到 remote 或 slug，见 [usage.md](../guides/usage.md)。

## 本地 ONNX 模型（可选）

重排和注入检测都使用本地 `onnxruntime`，不联网下载权重，缺失或加载失败时自动回退（重排回原 RRF 顺序，注入不标记）。运行时和 `tokenizers` 已在 `pyproject.toml` 依赖里，和 AstrLink Guard 的模型目录分开。

| 用途 | 模型目录及文件 | 默认环境变量 |
|---|---|---|
| 融合后重排 | 本地 ONNX：`bge-reranker-v2-m3-int8/`（`model_int8.onnx`、`tokenizer.json`、`config.json`）；或远程档案：`provider=moark`（模力方舟 `/v1/rerank`）或 `provider=dashscope`（阿里云百炼 `qwen3.7-text-rerank` 的 `https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank`） | `AI_MEMORY_ONNX_RERANK=false`、`AI_MEMORY_RERANK_PROVIDER=onnx`（`onnx` / `moark` / `dashscope`）、`AI_MEMORY_ONNX_RERANK_DIR=<app-dir>/models/bge-reranker-v2-m3-int8`、`AI_MEMORY_RERANK_TIMEOUT_MS=3000`、`AI_MEMORY_RERANK_CACHE=false`（TTL 默认 `AI_MEMORY_RERANK_CACHE_TTL=60`、条数默认 `AI_MEMORY_RERANK_CACHE_MAX=128`）、`AI_MEMORY_RERANK_KEEPALIVE=false` |
| 注入检测（只标记） | `prompt-injection-guard-small/`：`model_quantized.onnx`（约 268 MB）、`tokenizer.json`、`config.json` | `AI_MEMORY_INJECTION_WRITE=false`、`AI_MEMORY_INJECTION_SEARCH=false`、`AI_MEMORY_INJECTION_DIR=<app-dir>/models/prompt-injection-guard-small` |

模型文件放在 `<app-dir>/models/`（或任意 `AI_MEMORY_*_DIR` 指向的目录）。从 U 盘拷贝分片时先拼回：

```bash
cat model_int8.onnx.part-aa model_int8.onnx.part-ab > model_int8.onnx
sha256sum -c MANIFEST.sha256
```

接入前先在目标机器跑离线验证，确认收益和 CPU 延迟后再打开开关：

```bash
.runtime/venv/bin/python scripts/eval-rerank.py \
  --questions data/eval-questions.json \
  --model-dir <app-dir>/models/bge-reranker-v2-m3-int8
.runtime/venv/bin/python scripts/eval-injection.py \
  --model-dir <app-dir>/models/prompt-injection-guard-small
```

重排报告落 `data/rerank/`，注入样例报告落 `data/injection/`；调整哪个目录或阈值在页面「系统设置 → 应用配置 → 运行时开关」的「本地模型」分组，保存后热生效；`AI_MEMORY_*` 环境变量仍可作启动兜底。注入检测记录在 `data/ai-memory.sqlite` 的 `injection_mark` 表，可通过 `GET /dashboard/injections` 按 memory id、阶段和风险等级查看。启动或配置热生效后会后台预热已开启模型；`memory_health.onnx` 给出开关、目录、就绪/加载/预热、调用与回退统计，`/metrics` 的 `ai_memory_onnx_requests_total`、`ai_memory_onnx_duration_seconds_*`、`ai_memory_injection_flagged_total` 给出运行指标。仪表盘「智能诊断 → 重排评测 / 注入评测」读取 `GET /dashboard/rerank-eval` 与 `GET/POST /dashboard/injection-eval`（`POST {"action":"run"}` 立即运行，`{"action":"save"}` 修改间隔），展示最新与历次报告；注入评测的页面按钮和定时任务共用同一份 `data/injection/` 报告。

查询改写离线评测与消融（默认关闭）用 `scripts/eval-rewrite.py`，报告落 `data/rewrite/`；页面「智能诊断 → 改写评测」和 `GET/POST /dashboard/rewrite-eval` 读取/触发同一条评测，定时任务页可配置开关、间隔、题数和策略（`AI_MEMORY_REWRITE_EVAL*`，默认关闭）；启用开关和策略也在「运行时开关」的「查询改写」分组。`memory_brief` 压缩在同一个配置页的「简报压缩」分组，默认关闭；质量评测用 `scripts/eval-brief-compress.py`，报告落 `data/brief-compress/`，`GET /dashboard/brief-compress-eval` 可读，`/metrics` 带 `ai_memory_brief_compress_*` 指标。技能草稿增强在「技能草稿」分组（`AI_MEMORY_SKILL_DRAFT_LLM` 默认关、超时、最少成功或检索次数、目录）；模型失败时回退原文草稿。定时生成在「定时任务 → 技能草稿」（`AI_MEMORY_SKILL_DRAFT` 默认关，间隔 `AI_MEMORY_SKILL_DRAFT_INTERVAL` 默认 86400 秒），维护 tick 检查 `skill_drafts.maybe_due()`，调用现有 `memory_skill_drafts`，只把带可执行步骤的 workflow 写成未确认 Markdown，不发布技能、不写回记忆库。本地小模型 provider 在「系统设置 → 应用配置 → 本地小模型」新增档案（`provider=onnx` 时目录放 `model_int8.onnx`、`tokenizer.json`、`config.json`；一二百 MB 的 int8 模型可直接由进程内 `onnxruntime` 解码，不需要 llama.cpp/Ollama；更大的模型改用 `provider=openai` 指向本地 OpenAI 兼容服务）。开关、比例、任务列表、超时、回退和最大 token 在「运行时开关 → 本地小模型」调整，保存后热生效；`memory_health.small_llm` 给出状态，`memory_health.llm` 给出统一后台 LLM 观测（按 task 的请求结果、耗时、token 与回退），`/metrics` 有 `ai_memory_small_llm_*` 与 `ai_memory_llm_*` 指标；评测回归门禁的指标、阈值和告警见下文指标章节。详细行为见 [usage.md](../guides/usage.md)。

## 缓存、队列和图

新环境默认用进程内 `memory`；正式环境当前缓存用 Garnet（prefix `ai-memory:embed` / `ai-memory:doc-embed`），整理与图队列用 NATS，也可在配置页切换。缓存上限 256 条。选了 Redis、Garnet 或 SQLite 时，命中先走本机 LRU；未命中才回填持久层。Redis / Garnet 写穿是异步的。缓存套接字超时 1 秒；整理队列的 Redis 超时仍是 30 秒，因为 BLPOP 最长等 20 秒。

| 用途 | 可选值 | 说明 |
|---|---|---|
| 查询向量缓存 | `memory`（默认）、`redis`、`garnet`、`sqlite` | 需要跨重启保留向量时改。持久层前面有本机 LRU。Garnet 必须带密码，安装见 [garnet 安装](garnet-install.md)。SQLite 用 `AI_MEMORY_SQLITE_PATH`，默认 `data/ai-memory.sqlite`，权限 `600` |
| 整理队列 | `memory`（默认）、`redis`、`nats`、`sqlite` | `nats` 是 JetStream 持久工作队列，取走即确认，重启不丢已入队 id，安装见 [NATS 安装](nats-install.md)。Redis 也可选，但单条 id 比 NATS 慢。SQLite 与缓存共用同一个文件 |

Garnet 和 Redis 走同一套命令。缓存不要放进 NATS。连不上所选服务时退回内存，已落库的 `memory_add` 不会失败。缓存读写超时或失败时，这次检索改走本机嵌入，不把搜索卡在远端套接字上。图使用 Graphiti；Qdrant 始终是正文和向量的来源。

## 配置

必填项与变量默认值见仓库根目录 [.env.example](../../.env.example)。

**正式环境的运行配置由 `data/secrets.sqlite` 里选中的档案导出**：`llm` / `embedding` / `qdrant` / `cache` / `queue` / `storage` / `app` / `runtime` 等 profile 覆盖之后，`.env` 只作本地开发兜底，正式环境可以为空。已退役的 `neo4j` 档案仅留在库中供回滚，不再导出。`secret_store.export_environ()` 能导出的键不必再写进 `.env`，写了也会被库里的选中行覆盖。

缓存和队列的备选档案（`memory` / `redis` / `sqlite`）可用 `scripts/seed_cache_queue_profiles.py` 补齐：幂等，只插入非默认行。缓存、队列和模型的选中行保存后立即生效：缓存直接切换；队列让新任务先进新队列，旧队列排空后再切消费端；模型只热切接口地址、密钥和 LLM 模型名，嵌入模型或维度变化仍需重启并重建向量。Qdrant、存储、备份等配置需要重启。

运行时开关（脱敏策略、审核队列、检索调参、定时任务、请求与日志等）可在页面「服务配置」修改，多数保存即生效；脱敏策略、备份间隔和跨域来源仍需重启。召回测评在「定时任务 → 召回测评」，默认关。定时开关、间隔和造题条数在「定时任务 → 召回测评」。打开后按间隔重跑 `data/eval-questions.json`，不重新造题；造题走 `scripts/eval-recall.py`，或 `POST /dashboard/eval-recall` 的 `generate`；用模型页勾选的「测评造题」，没勾就用默认语言模型。每次成功的造题和跑分另存题面 / 报告到 `data/questions/<编号>.json`、`data/reports/<编号>.json`，`GET /dashboard/eval-recall/questions` 和 `/runs` 可查历次归档，失败不归档。同一套题的历次分数可从 `/dashboard/eval-recall/runs` 读取。`memory_feedback` 的 `wrong` 若带上检索问句，问句经凭证检查后写入 `eval_feedback_case`，最多留 200 条；冻结题面不动。跑分成功或「负反馈回归」定时/立即执行后另写 `data/eval-feedback-report.json`，接口只给条数和分数。召回测评结果接口：`GET /dashboard/eval-recall` 返回最近 `report`、`history`、`feedback` 与 `running`/`phase`，`GET /dashboard/eval-recall/runs` 返回历次归档跑分摘要，`GET /dashboard/eval-recall/questions` 返回题面归档元数据，`POST /dashboard/eval-recall` 支持 `{"action":"run"}` / `generate` / `save`；逐题明细与题面正文不通过接口返回。`AI_MEMORY_BACKUP_AT` / `AI_MEMORY_BACKUP_INTERVAL` 改动后页面会提示需要重启备份线程。字段分组与校验以配置页为准。`GET /dashboard/config/env-map` 返回所有配置字段到 `AI_MEMORY_*` 环境变量的对照、当前来源与值（密钥类字段只给是否已配置），以及预留的兼容别名字段（`app/env_map.py` 的 `ENV_PREFIX` / `ALIAS_PREFIXES`，目前为空）。

周期性任务的间隔在配置值之外再叠加按优先级递增的错峰偏移（`app/schedule_plan.py`）：相邻任务的错峰步长取运行时开关 `AI_MEMORY_STAGGER_MINUTES`（默认 10 分钟，范围 0–1440，「定时任务」页顶部与运行时开关配置页均可改，保存后热生效），优先级高的任务先排，页面 `cadence` 标「错峰 +N 分钟」，`next_at`、到期判断和维护 tick 共用同一偏移，避免多个每日/每小时任务在同一时刻启动；同一分钟仍冲突时，`/dashboard/schedules` 按优先级将低优先级任务顺延一个错峰步长显示，日终总结和每日备份的固定钟点优先保留，不受错峰影响。`GET /dashboard/schedules` 额外返回 `stagger.value` / `stagger.field`，`POST /dashboard/schedules` 支持 `{"key":"stagger","values":{"stagger_minutes":10}}` 保存该步长。

「系统设置 → 定时任务」的「调整」弹窗分为设置与执行记录两页：设置页能改开关和参数，执行记录页按编号倒序列出该任务的历次运行。每次跑完（定时或手动，成功或失败）只写一份 `data/<任务英文名>/<自增编号>.json`，内容为 `{id, job, label, at, ok, text, stats}`；每个任务保留最新 2000 份，不再重复写 SQLite 的 `schedule_run`。`GET /dashboard/schedules/logs?key=<任务>&limit=100` 和 `GET /dashboard/schedules/log?key=<任务>&id=<编号>` 供页面读取。

「系统设置 → 定时任务」的「服务健康检查」定期调用 `memory_health`，执行频率用 `AI_MEMORY_HEALTH_CHECK_INTERVAL` 配置（默认 3600 秒，范围 60–31622400，热生效），进程启动后首轮先计时，也能在弹窗点「立即运行」。结果写入 `data/health_check/<编号>.json`（`stats` 保存完整 `memory_health` 载荷）；`GET /dashboard/health-check` 返回 `interval`、`latest` 和 `history`，`POST /dashboard/health-check`（`{"action":"run"}`）立即执行一次并返回同一结构外加本次 `ran` 结果；`missing` 配置或 `memory_health` 报错会记为失败。

「定时任务」的「负反馈回归」独立定时给 `eval_feedback_case` 里的题打分，频率用 `AI_MEMORY_EVAL_FEEDBACK_INTERVAL` 配置（默认 3600 秒，范围 60–31622400，热生效），进程启动后首轮先计时，弹窗可「立即运行」；召回测评成功跑完后仍会自动打一次。`GET /dashboard/eval-feedback` 返回 `interval`、`count`、`report`、`latest` 和 `history`，`POST /dashboard/eval-feedback`（`{"action":"run"}`）立即执行并返回同一结构外加本次 `ran` 结果；没有回归题时成功记为「回归题 0 条」，有题但打分失败记失败。

「智能诊断」（页面 `/diagnostics`）里的定时任务都默认关，时钟在维护 tick 里检查各自的 `maybe_due()`，手动走定时任务页的「立即运行」或对应 `POST` 接口：

- 「答案级评测」：`AI_MEMORY_EVAL_ANSWER` 默认 false，间隔 `AI_MEMORY_EVAL_ANSWER_INTERVAL`（默认 86400 秒，范围 3600–31622400），题数 `AI_MEMORY_EVAL_ANSWER_LIMIT`（默认 30，范围 1–100），前 K 条 `AI_MEMORY_EVAL_ANSWER_TOP_K`（默认 5，范围 1–10）。只读 `data/eval-questions.json`；报告落 `data/eval-answer/answer-*.json` 与 `latest.json`，不改召回标尺。`GET/POST /dashboard/eval-answer`。
- 「检索缺口聚类」：`AI_MEMORY_GAP_CLUSTER` 默认 false，间隔 `AI_MEMORY_GAP_CLUSTER_INTERVAL`（默认 86400 秒），回看 `AI_MEMORY_GAP_CLUSTER_DAYS`（默认 30 天），取样 `AI_MEMORY_GAP_CLUSTER_LIMIT`（默认 100，范围 10–500）。读 `retrieval_gap` 里已脱敏的查询，报告落 `data/gap-clusters/clusters-*.json` 与 `latest.json`，模型失败退回规则分组。`GET/POST /dashboard/gap-clusters`；`AI_MEMORY_GAP_CLUSTER_DRAFT`（默认关闭）打开后可经 `POST /dashboard/gap-clusters/draft` / `revoke`（或 `action=draft|revoke`）人工生成或撤回暂存候选草稿，草稿走 `memory_add` 写 `source=gap_cluster`、`staging=true` 并进入审核队列，采纳前不进默认检索/brief。
- 「冲突与失效建议」：`AI_MEMORY_CONFLICT_REVIEW` 默认 false，间隔 `AI_MEMORY_CONFLICT_REVIEW_INTERVAL`（默认 86400 秒），每轮最多 `AI_MEMORY_CONFLICT_REVIEW_LIMIT`（默认 20 对，范围 1–100）。候选对来自待审近重和同 scope 跨层文本相近对；报告落 `data/conflicts/conflict-*.json` 与 `latest.json`，并挂到记忆巡检报告的 `conflicts` 字段。`GET /dashboard/conflict-review?report=<归档文件名>` 可读历史报告；默认只有人工在 `POST /dashboard/conflict-review/decide` 确认 `supersede` / `stale` 才会把失效侧标成 `superseded_by` + `invalid_at`。批量确认走 `POST /dashboard/conflict-review/decide-batch`：`confirm` 不为 true 时只返回影响清单；失效侧仍是评测 gold，或题面无法核对时拒绝失效。打开 `AI_MEMORY_AUTO_APPLY_CONFLICT`（默认关）后，分数达到 `AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE`（默认 0.8）且失效侧不是核心槽 / 受保护 / 私密记忆时才会自动确认。打开 `AI_MEMORY_CONFLICT_ARCHIVE_LOW`（默认关）后，巡检开始和结束时把未决且低于对应门槛的建议、以及一侧已失效的建议记为忽略：近重余弦低于 `AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE`（默认 0.8），跨层词重叠低于 `AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE`（默认 0.5）；忽略不改记忆。已决记忆对和一侧已失效的对下一轮不再送审。核心槽和受保护记忆会被拒绝；`decision=revoked` 只撤回已确认生效的失效，恢复字段与缓存并记 `conflict_revoke` 审计；决定写 `data/conflicts/decisions.json` 并记 `memory_audit`。
- 「标签与类别建议」：`AI_MEMORY_TAG_SUGGEST` 默认 false，间隔 `AI_MEMORY_TAG_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_TAG_SUGGEST_LIMIT`（默认 30，范围 1–200）。时钟在维护 tick 里检查 `tag_suggest.maybe_due()`；扫描未打标签的可见记忆（跳过私密、失效、核心槽、日终摘要、文档块和已有标签），模型失败或解析失败记入当轮报告的 `failures` 且不标记已见，无变化记 `no_change` 并标记已见，同一签名不会重复调用模型。建议累计到 `data/tag-suggest/suggestions.json`，每轮报告落 `data/tag-suggest/tag-suggest-*.json` 与 `latest.json`，决定写 `data/tag-suggest/decisions.json`；完成写入 `data/tag_suggest/<编号>.json` 执行记录并打印 `tag suggest done ...`。`GET /dashboard/tag-suggest?report=<归档文件名>` 读结果，`POST /dashboard/tag-suggest`（`action=run` / `save`）；人工决定走 `POST /dashboard/tag-suggest/decide`（`accepted|dismissed|revoked`）：采纳在写锁内改 `tags` / `category` 并记 `tag_suggest_accepted` 审计，撤回恢复原值（原先没有的键会删除）并记 `tag_suggest_revoked`，忽略只记 `tag_suggest_dismissed`；记忆正文变化、已失效或标签分类已被改动时拒绝。
- 「实体对齐建议」：`AI_MEMORY_ENTITY_ALIGN` 默认 false，间隔 `AI_MEMORY_ENTITY_ALIGN_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_ENTITY_ALIGN_LIMIT`（默认 20 对，范围 1–100）。时钟在维护 tick 里检查 `entity_align.maybe_due()`；任务用一个只读 Cypher 读 Graphiti 的 `Entity` 名称与摘要（上限 500 个），名称规则筛出候选对后调用当前对话模型（task `entity_align`）判断；已有别名的名字和已有决定的建议对不再问模型，模型返回 `ignore` 记 `ignored` 并标记已见，失败或无法解析记 `failures` 且不标记已见。建议累计在 `data/entity-align/suggestions.json`，每轮报告落 `data/entity-align/entity-align-*.json` 与 `latest.json`，决定写 `data/entity-align/decisions.json`；完成写入 `data/entity_align/<编号>.json` 执行记录并打印 `entity align done ...`。图库未配置或不可用时整轮返回失败。`GET /dashboard/entity-align?report=<归档文件名>` 读结果，`POST /dashboard/entity-align`（`action=run|save`）；人工决定走 `POST /dashboard/entity-align/decide`：采纳只调 `entity_admin.save_alias` 写 `entity_alias`（别名已指向其他实体或已指向该规范名时拒绝），`alias` 与 `review` 都可确认；撤回恢复原别名（原来没有则删掉别名行），不改图、不合并实体、不删实体。总开关 `AI_MEMORY_ADVISORY_AUTO_APPLY` 只自动确认 `alias`；`AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW`（默认关）打开后，名称相似度达到门槛的 `review` 才会自动写别名；采纳 / 忽略 / 撤回都写入 SQLite `entity_audit` 表（`GET /dashboard/entities` 的 `audits` 返回最近 30 条）。
- 「隐私建议」：`AI_MEMORY_PII_SUGGEST` 默认 false，间隔 `AI_MEMORY_PII_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_PII_SUGGEST_LIMIT`（默认 30，范围 1–200）。时钟在维护 tick 里检查 `pii_suggest.maybe_due()`；正则扫描项目范围内未隐藏、非 private、非核心槽、非摘要/文档的记忆（`policy.pii_spans`：`email` / `phone` / `id_card`），命中后只向审核队列写一条 `tool=pii` 的待审行，报告落 `data/pii-suggest/`（只记 memory id 与各类命中次数，不落正文与命中值），完成写入 `data/pii_suggest/<编号>.json` 并打印 `pii suggest done ...`；同一签名见过、已有同 `pii` 行或已有其他来源待审行时跳过/计数。`GET /dashboard/pii-suggest?report=<归档文件名>` 读结果，`POST /dashboard/pii-suggest`（`action=run|save`）；人工决定走现有 `POST /dashboard/review-queue`（或批量接口）：采纳时在写锁内写 `sensitivity=private`、缺到期日补 90 天并记 `pii_private_accepted` 审计，非项目范围或已失效记忆被拒绝；驳回只改队列状态并记 `pii_private_rejected`。`review_queue.held_ids` 排除 `tool=pii`，待审不会把记忆移出检索。脱敏侧另有 `AI_MEMORY_PII_REDACT`（默认 false，热生效）：开启后 `policy.screen(..., pii=True)` 在凭证规则外追加 `PII_RULES`（`email` / `phone` / `id_card`），沿用 `[REDACTED:种类]` 与 `secret_ref` 约定；Guard 若带 `PII_MODEL_KINDS` 标签经 `detect_pii` 一并识别。
- 「事实一致性校验」：`AI_MEMORY_FACT_AUDIT` 默认 false，间隔 `AI_MEMORY_FACT_AUDIT_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_FACT_AUDIT_LIMIT`（默认 30，范围 1–200）。时钟在维护 tick 里检查 `fact_audit.maybe_due()`；扫描未隐藏、非 private 的 `source=distilled_fact` / `kind=fact` 记忆，按 `episode_id` 读来源原文核对（`consolidate.grounded_in` 子串一致直接 `grounded`，否则调对话模型，任务名 `fact_audit` 可加入 `AI_MEMORY_SMALL_LLM_TASKS` 分流到本地小模型），疑点（低于 0.5 或 `unsupported`）在写锁内写 payload `fact_audit=suspect` / `fact_audit_score` / `fact_audit_reason` / `fact_audit_at` 并向审核队列写一条 `tool=fact_audit` 待审行，不改正文、不隐藏、不删除；模型失败或解析失败记入当轮报告 `failures` 且不标记已见，下一轮重试。报告落 `data/fact-audit/`（`fact-audit-*.json` 与 `latest.json`），已见签名在 `state.json`；完成写入 `data/fact_audit/<编号>.json` 执行记录并打印 `fact audit done ...`。`GET /dashboard/fact-audit?report=<归档文件名>` 读结果，`POST /dashboard/fact-audit`（`action=run|save`）；人工决定走 `POST /dashboard/review-queue`：采纳清掉疑点标记并记一次 useful（`fact_audit_accepted`），驳回保留标记并记一次 wrong（`fact_audit_rejected`），审计工具为 `fact_audit`；`review_queue.held_ids` 排除 `tool=fact_audit`，待审不会把记忆移出检索。报告与 `state.json` 的读写/归档/线程生命周期复用 `app/advisory_task.py`。
- 「检索参数调优」：`AI_MEMORY_TUNING_SUGGEST` 默认 false，间隔 `AI_MEMORY_TUNING_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_TUNING_SUGGEST_LIMIT`（默认 8 组，范围 1–50）。时钟在维护 tick 里检查 `tuning_suggest.maybe_due()`；读取冻结题面 `data/eval-questions.json`（缺失时直接失败并提示「还没有题面，先造题」），复用 `scripts/eval-recall.py` 的 `_evaluate` / `_metrics` 做 hybrid 打分（`limit=5`），先跑当前参数的 baseline，再按单因子候选逐组跑并写 `data/tuning-suggest/tuning-suggest-*.json` 与 `latest.json`（含 `baseline` / `candidates` / `recommendation` / `reason` / `regressions` / `failures`）；状态文件只记最后完成时间。推荐规则：通过 `app.eval_regression.thresholds()` 门禁且 top1 严格更高（或 top1 持平且 recall@5 更高）；baseline 相对上一份报告 baseline 超阈值记入 `regressions` 并调用 `metrics.record_eval_regression("tuning_suggest", ...)` 告警。任务本身不改运行时参数；`POST /dashboard/tuning-suggest`（`action=apply`，`name` 为候选名）才把参数写入 `retrieval` profile（无选中 profile 时创建 `default`），经 `secret_store.overlay_process_environ()` + `rt.reload_operator_switches()` 热生效，记录写 `data/tuning-suggest/decisions.json`（保留最近 50 条历史与应用前参数），`action=revert` 恢复应用前的值；`GET /dashboard/tuning-suggest?report=<归档文件名>` 读结果，`POST` 另支持 `action=run|save`；完成写 `data/tuning_suggest/<编号>.json` 执行记录并打印 `tuning suggest done ...`。
- 「缺口主动提问」：`AI_MEMORY_GAP_QUESTIONS` 默认 false，间隔 `AI_MEMORY_GAP_QUESTIONS_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_GAP_QUESTIONS_LIMIT`（默认 10 个簇，范围 1–50）。时钟在维护 tick 里检查 `gap_questions.maybe_due()`；读取 `data/gap-clusters/latest.json`（缺失或无簇时失败并提示「还没有缺口聚类报告，先运行缺口聚类」），按簇大小取前 N 个簇逐簇调用对话模型（任务名 `gap_questions`，可加入 `AI_MEMORY_SMALL_LLM_TASKS` 分流到本地小模型）生成 1–3 个问题，问题与理由过 `policy.contains_secret` / `policy.contains_pii`；模型失败或解析失败回退规则模板并记入 `failures`。成功答案按簇签名缓存在 `data/gap-questions/cache.json`（最多 500 条），报告落 `data/gap-questions/gap-questions-*.json` 与 `latest.json`（`questions` / `failures` / `meta`），`snapshot()` 另给 `export` Markdown 清单；`GET /dashboard/gap-questions?report=<归档文件名>` 读结果，`POST /dashboard/gap-questions`（`action=run|save`）；不连接 Qdrant、不写记忆、不改检索链路；完成写 `data/gap_questions/<编号>.json` 执行记录并打印 `gap questions done ...`。报告、状态与线程生命周期复用 `app/advisory_task.py`。
- 「跨项目迁移建议」：`AI_MEMORY_CROSS_SCOPE` 默认 false，间隔 `AI_MEMORY_CROSS_SCOPE_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多 `AI_MEMORY_CROSS_SCOPE_LIMIT`（默认 20 条，范围 1–100）。时钟在维护 tick 里检查 `cross_scope.maybe_due()`；扫描 Qdrant 里项目 scope 的带标签可见记忆（跳过私密、隐藏、核心槽、摘要/文档、暂存、`source=cross_scope`；分类限 gotcha / decision / workflow / preference / lesson / fact），按共享标签 Jaccard 分数找跨项目来源-锚点对，调对话模型（任务名 `cross_scope`，可加入 `AI_MEMORY_SMALL_LLM_TASKS`）判断 `suggest` / `ignore`，理由过凭证与 PII 检查；`seen` 记签名，模型或解析失败记 `failures` 且不标记已见。建议累计写 `data/cross-scope/suggestions.json`，每轮报告写 `data/cross-scope/cross-scope-*.json` 与 `latest.json`，决定写 `decisions.json`，状态写 `state.json`；完成写 `data/cross_scope/<编号>.json` 并打印 `cross scope done ...`。`GET /dashboard/cross-scope?report=<归档文件名>` 读结果，`POST /dashboard/cross-scope`（`action=run|save`），人工决定走 `POST /dashboard/cross-scope/decide`：采纳校验来源未变后以 `staged=true`、`source=cross_scope`、`provenance_writer=dashboard` 写入目标项目并写 `tool=cross_scope` 待审行（审计 `cross_scope_accepted`），撤回在审核未确认前删除候选（审计 `cross_scope_revoked`），忽略只记 `cross_scope_dismissed`。`review_queue` 的 `tool=cross_scope` 行仍受审核门禁约束（候选本来就暂存）；审核页采纳 / 驳回走现有 `POST /dashboard/review-queue`（useful 清 staging / wrong）。报告与状态复用 `app/advisory_task.py`。
- 「查询改写评测」：`AI_MEMORY_REWRITE_EVAL` 默认 false，间隔 `AI_MEMORY_REWRITE_EVAL_INTERVAL`（默认 86400 秒，范围 3600–31622400），题数 `AI_MEMORY_REWRITE_EVAL_LIMIT`（默认 200，范围 1–200），策略 `AI_MEMORY_REWRITE_EVAL_MODES`。评测与产品触发条件一致，改写检索为空/失败/超时回退原查询；报告落 `data/rewrite/rewrite-*.json` 与 `latest.json`，`GET/POST /dashboard/rewrite-eval`。
- 「注入评测」：`AI_MEMORY_INJECTION_EVAL` 默认 false，间隔 `AI_MEMORY_INJECTION_EVAL_INTERVAL`（默认 86400 秒，范围 3600–31622400）；复用 `scripts/eval-injection.py`，报告落 `data/injection/`，不依赖注入写入/检索开关，也不写记忆；`GET/POST /dashboard/injection-eval`。
- 「AI 决策汇总」：`AI_MEMORY_AI_DECISION` 默认 false，间隔 `AI_MEMORY_AI_DECISION_INTERVAL`（默认 86400 秒，范围 3600–31622400），每轮最多自动处理 `AI_MEMORY_AI_DECISION_LIMIT`（默认 30，范围 1–200）条，置信度门槛 `AI_MEMORY_AI_DECISION_CONFIDENCE`（默认 0.8）。时钟在维护 tick 里检查 `ai_decision.maybe_due()`。任务读取审核分类、标签建议、实体对齐、跨项目迁移、近重预审和冲突建议的最新结果，报告落 `data/ai-decision/`。只有低影响且达门槛的项经各任务 `decide()` 或 `review_api.decide()` 自动处理；清 staging、失效、合并只进待复核清单。不打开各任务自己的自动应用开关。`GET/POST /dashboard/ai-decision`（`action=run|save`，`?report=<归档文件名>`）。审核分类的 LLM 复核开关是 `AI_MEMORY_TRIAGE_LLM_REVIEW`（默认关），打开后规则看不清的 `hold` / 低置信 `suggest` 才调模型，失败回退规则结论。
- 「技能草稿」：`AI_MEMORY_SKILL_DRAFT` 默认 false，间隔 `AI_MEMORY_SKILL_DRAFT_INTERVAL`（默认 86400 秒，范围 3600–31622400）。时钟在维护 tick 里检查 `skill_drafts.maybe_due()`；打开后无历史记录时首次 tick 即到期。任务调用现有 `memory_skill_drafts`，把失败次数为 0、成功次数或检索次数达到门槛、并且正文带有可执行步骤的 workflow 写成 `data/skill-drafts/` 下未确认 Markdown。一句约定、坑点和偏好不写草稿。同一项目里内容接近的候选合成一份。已有 `confirmed: true` 的文件不覆盖，不写回记忆库，也不发布成技能。完成写入 `data/skill_draft/<编号>.json` 执行记录。审核页「生成草稿」和 MCP `memory_skill_drafts` 仍可立即运行。

上列四项 AI 自动化能力（`AI_MEMORY_TRIAGE_LLM_REVIEW`、四类 `AUTO_APPLY_*`、`AI_MEMORY_AI_DECISION`）代码默认关闭，NAS 正式环境已于 2026-12-24 22:44 通过配置接口开启并热生效（`restart_required=false`），包含近重自动合并与冲突自动失效；回滚可在运行时开关 `default` 档案里把相应字段置回 `false` 或恢复 `data.bak-20261224-222814/secrets.sqlite`。

这些任务的执行记录分别写 `data/eval_answer/`、`data/gap_cluster/`、`data/conflict_review/`、`data/rewrite/`、`data/injection/`，与其它定时任务一样每任务保留最新 2000 份。`GET /dashboard/schedules` 的 `running` 在后台任务运行期间为真。召回、答案级、查询改写、简报压缩评测完成后自动调用回归门禁（`data/eval-guard/latest.json`、`data/eval-guard/baselines.json`），阈值与告警说明见下文指标章节。

## 请求记录与审核队列

`GET /dashboard/client-nodes` 只读列出客户端节点，数据来自 CLI 在已有 MCP 请求上附带的 `X-AI-Memory-Node` / `X-AI-Memory-CLI-Version` 头，存入 `data/ai-memory.sqlite` 的 `client_node` 表（每台机器一行，按机器 ID 覆盖最近上报）；非法或缺失的头上报直接丢弃，写库失败不影响 MCP 响应。支持 `node`、`outdated=all|yes|no`、`expired=all|yes|no` 筛选与 `page` / `page_size`（默认 10，最多 200）；`outdated` 依据服务端当前 `cli_bootstrap` 版本判断，读不到时返回 `null`；超过 7 天未上报 `expired=true` 但保留记录。该接口只允许管理员令牌，分权限只读/可写令牌拒绝。前端「运行监控 → 节点管理」（`/nodes`）只读展示，不显示令牌、证书或客户端配置。

前端在 `web/`（Vite + React）。开发时在 `web/` 执行 `npm run dev`，Vite 把 `/activity`、`/dashboard` 代理到后端；构建产物落 `web/dist`，本地 / 容器由后端同端口托管。正式环境不把页面放进 8765：由 `scripts/deploy-frontend.sh` 先构建并备份远端旧版，再只上传静态文件到 8443 nginx 的 `ai-memory-web`；目标主机、端口、目录可用 `DEPLOY_HOST` / `DEPLOY_PORT` / `WEB_ROOT` 覆盖，本机系统 ssh_config 权限异常时设 `SSH_CONFIG=/dev/null` 传给 ssh/scp 的 `-F`。样式集中在 `web/src/styles.css`，默认 7 套主题变量在 `web/themes/<id>.css`、清单在 `web/themes/index.json`，按需加载并通过 `html[data-theme]` 切换，选择保存在浏览器 `localStorage` 的 `ai-memory.theme`（自定义主题见 `web/themes/README.md`，部署脚本会上传 `web/themes` 下的 CSS 与 `index.json` 并备份远端 `themes/`）；按钮、输入框、自绘下拉与筛选条统一尺寸节奏，标签、徽章、禁用态与次要文字也使用主题变量，不在组件里写死浅色。页面文案精简，字段说明放到输入框占位符，合并标签页共用「标签条 + 14px 间距」节奏，部署后按远端 `index.html` 引用的资产哈希核对产物。接口是 `GET /activity/api?day=YYYY-MM-DD`，配置了 `AI_MEMORY_ACCESS_TOKEN` 时需带同一个 Bearer；浏览器从其他来源打开时，该来源必须写在 `AI_MEMORY_ACTIVITY_ORIGINS`。记录从开启之后的新调用开始，不回放旧日志，不保存记忆正文、查询和轨迹。凭证被替换时该行带 `redacted: true`、`redactions` 计数，当天 `summary.redacted` 是次数合计。

`GET /dashboard/feedback` 按 scope 汇总 `memory_feedback` 的 `cite_count`（`useful`）和 `reject_count`（`wrong`），只返回计数，不返回正文和 id；扫描失败返回 503 `feedback scan failed`。

`GET /dashboard/search-gaps` 读取 `data/ai-memory.sqlite` 的 `retrieval_gap`：成功的 `memory_search` 返回空、或该模式最高分低于阈值时写一行（semantic 看 `AI_MEMORY_GAP_COSINE_MIN`；hybrid / keyword 看 `AI_MEMORY_GAP_RRF_MIN`，未设时只记空结果）。字段含查询、scope、时间、`kind`（`empty` / `low_score`）、`mode`、`top_score`；查询先脱敏，整段被拒时留空并标 `redacted`。整段被拒行带形状 `query_state`（`stored` / `redacted` / `rejected`）、`query_len`、`query_flags`（`cjk` / `url` / `path` / `code` / `digits`），不含原文。可选过滤 `tool`、`kind`、`mode`、`project`、`scope_id`、`state`。旧参数 `user_id` 仍可用，结果与 `scope_id` 相同。

`review_item` 与 `review_archive` 也在同一个库里。distill、evolve、日终摘要、absorb 按「审核范围」决定是否入队（`AI_MEMORY_REVIEW_SCOPE`，默认 `low_trust`）；行里不存正文。`GET /dashboard/review-queue` 按 `updated_at` 倒序，支持 `tool`、`status`、`project`、`scope_id` 过滤（旧参数 `user_id` 仍可用）；`POST /dashboard/review-queue` 提交 `memory_id` 与 `decision`（`accept` 调 `memory_feedback(useful)`，`reject` 调 `memory_feedback(wrong)`）。待审超过 `AI_MEMORY_REVIEW_TTL_HOURS`（默认 24）自动移入 `review_archive`，可用 `GET /dashboard/review-archive`、`POST /dashboard/review-archive/restore`、`POST /dashboard/review-archive/forget` 管理。`AI_MEMORY_REVIEW_GATE` 打开时 `pending` 和 `rejected` 不参与默认检索。

记忆治理脚本默认只读。`scripts/eval-recall.py affected|remap|validate|rollback` 同步题面 gold：`remap` 默认 dry-run，`--apply` 先写带时间戳备份再原子替换，问句和弃答集不动。`scripts/scope-govern.py` 默认盘点 `workdir` / `demo` / `soft`，写入正式库必须同时给 `--apply --confirm --map-file`。`scripts/conflict-batch.py` 默认只列出冲突建议，写入同样要 `--apply --confirm`。审核批量可用 `ai-memory review approve/reject --dry-run` 先看影响清单。这些脚本只改记忆元数据或题面文件，不删除磁盘或任何目录。2027-01-01 机器 ID 存量替换只改了 Qdrant payload 的 `source`：先建集合快照 `ai-memory-v5-1681968102773400-2026-12-31-16-16-43-6.snapshot`，再把剩余 `ws-win32-wrathfist` 换成新 Windows ID；回滚用该快照，不删目录。

存量近重不进 `review_item`。审核页「可合并」先 `POST /dashboard/dedupe-candidates` 且 `action=scan`，只写 `data/dedupe/` 报告；确认后再 `action=store` 写入 `dedupe_candidate`。合并把落选的一条标失效，不删点。`action=pre_review` 启动后台 AI 预审，调用当前对话模型逐对给出 `merge` / `dismiss` / `review` 建议并写 `data/dedupe/pre-review-*.json`、`pre-review-latest.json` 和 `data/dedupe-review-state.json`；`GET /dashboard/dedupe-candidates` 的 `pre_review` 字段返回最近结果、定时开关/间隔以及 `history` 运行记录（来自 `schedule_state` 的 `dedupe_review`）。预审默认不改记忆、不改候选行状态，页面只展示建议。打开 `AI_MEMORY_AUTO_APPLY_DEDUPE`（默认关）后，`merge` 且余弦达到门槛、两侧都不是核心槽 / 受保护 / 私密记忆时才会自动合并。模型调用失败或无法解析时该对退回 `review`。命令行是 `python scripts/dedupe_backfill.py`，默认 dry-run。对正式库跑扫描或合并前要单独确认。

「定时任务 → 存量近重」默认开，频率用 `AI_MEMORY_DEDUPE_SCAN_INTERVAL`（默认 86400 秒，范围 3600–31622400，热生效），进程启动后首轮先计时，弹窗可「立即运行」。立即运行在后台扫描，`POST /dashboard/schedules/run` 马上返回「扫描已开始」，扫完后写入 `data/dedupe_scan/<编号>.json`；`GET /dashboard/schedules` 里该任务的 `running` 在扫描期间为真。每一轮扫完整库、写报告并写入候选。`AI_MEMORY_DEDUPE_AUTO_MERGE` 默认关；打开后只自动合并两侧都不是核心槽或受保护记忆的 `contains` 对，普通近重仍要人处理。

「定时任务 → 近重 AI 预审」默认关，频率用 `AI_MEMORY_DEDUPE_REVIEW_INTERVAL`（默认 86400 秒，范围 3600–31622400，热生效）。时钟与 `dedupe_scan` 一样在维护 tick 里检查 `dedupe_review.maybe_due()`；打开后无历史记录时首次 tick 即到期，之后按间隔检查，有待审候选才启动。运行状态在 `GET /dashboard/schedules` 的 `running`，完成或失败都写入 `data/dedupe_review/<编号>.json` 并打印 `dedupe pre-review done ...` 或失败日志。

`memory_import_transcripts` 读取本机 Claude Code / Codex transcript，原始对话不入库，抽出的事实走 `memory_absorb`（`kind=fact`，`provenance_writer=import`，来源 `import:transcript`），默认属低信誉并进 staging。`dry_run=true` 仍调抽取模型但不写入；每个文件先读尾部 512 KiB，再保留最后 20000 字；短于 120 字跳过；一次最多 100 个文件；只允许读取 `AI_MEMORY_TRANSCRIPT_ROOTS` 分隔的根目录（默认用户 HOME）之内的路径，越界或符号链接逃逸会被拒绝；返回与日志不含对话正文。
`memory_import_git` 默认关闭（`AI_MEMORY_GIT_IMPORT`，运行时开关「记忆与检索」可热切换）；开启后接收客户端给的 commit JSON（对象或数组，`message` 必填，`diff` / `diff_summary`、`sha` 可选），每条渲染为 `commit: <sha>` + `diff summary:`（截前后 4000 字）+ `commit message:`（截前后 2000 字），diff 放在 message 前面以避开 absorb 的末尾 20000 字截断；渲染后短于 120 字跳过。渲染文本走 `app.import_support.absorb_import`（`memory_absorb`，`source=import:git`，`provenance_writer=import`，与转录导入共用同一低信誉契约），抽出的事实进 staging 并进审核队列（工具 `absorb`），审核采纳 / 驳回走现有 `POST /dashboard/review-queue`（useful / wrong 与状态变更）。`dry_run=true` 仍调抽取模型但不落库，只返回条数；服务端不拉取仓库；单条失败跳过，一次最多 50 条（超出置 `truncated=true`）。工具注册在 MCP：`memory_import_git(commits, project=None, dry_run=False)`；返回与日志不含提交正文。
「知识全景」`memory_digest(project=None, include_global=True, limit=80, refresh=False)`（MCP 工具，默认关闭 `AI_MEMORY_DIGEST`）：开启后读取 scope 记忆（`memory_list` 分页，`limit` 截到 10–200，跳过 staged / private）和可选 Graphiti 实体（复用 `entity_align._fetch_entities()`，图库不可用时降级为空并记 `graph.note`），喂给对话模型（任务名 `digest`，可加入 `AI_MEMORY_SMALL_LLM_TASKS` 分流本地小模型）输出 summary / decisions / pitfalls / environment / entities；条目必须带过滤后的合法 `memory_ids`，结果过凭证与 PII 检查；缓存键含项目、开关、limit 与 `rt.cache_epoch()`（每次 `_invalidate_brief_cache` 自增），另受 `AI_MEMORY_DIGEST_TTL`（默认 300 秒，0 关闭过期）限制，最多 64 条；关闭、Qdrant 不可用、读取失败、记忆不足 2 条、模型失败或解析失败时回退 `memory_brief` 并带 `fallback=true` / `digest_reason`。不写记忆、不改默认 brief 与检索。配置在运行时开关「记忆与检索 → 知识全景（memory_digest）」，保存后热生效。

## 服务日志里有什么

每次工具调用一行 info：`<tool> ok=True count=N elapsed_ms=X`；失败时行尾多 `error=<短码>`，例如 `memory store is busy, retry shortly`。错误串由服务端生成，不含正文，超长截到 200 字。成功的 `memory_search` 再写一行 `memory_search <mode> timing embed_ms=… query_ms=… payload_ms=… stamp_ms=… rerank_ms=… inject_ms=… rewrite_ms=…`。`query_ms` 是向量 `points/query`，这次响应里已经带 payload。`payload_ms` 只计 BM25 或实体命中另一次 retrieve。`stamp_ms` 是命中后的访问回写。`rerank_ms`、`inject_ms`、`rewrite_ms` 在对应能力关闭时是 0.0。成功的 `memory_add` 再写一行 `memory_add timing exact_ms=… embed_ms=… lock_ms=… near_ms=… upsert_ms=…`。`exact_ms` 是精确查重 scroll，锁外和锁内都算进去。`near_ms` 是近重 query。`upsert_ms` 是 `wait=true` 的写入。这些数不进工具返回值。

- `write lock slow scope=<函数名> waited=<秒>`：有人排队等待写锁，阈值 `AI_MEMORY_WRITE_LOCK_WARN_S`；拿不到锁输出 `write lock timeout`。
- `auth rejected code=401|403|429 ip=<ip> path=<path> reason=missing_bearer|bad_token|previous_token_expired|rate_limited|ip_denied|ip_not_allowed suppressed=<n>`：同一秒内只写一行，`suppressed` 是被折叠的条数。
- `AI_MEMORY_LOG_LEVEL=DEBUG` 才输出兜底异常栈：`ftp quit failed`、`ftp cwd / failed`、`core block unavailable`、`nats close failed`。这些失败不影响主流程，平时不要开。

## 文档解析入库

`data/secrets.sqlite` 的 `parser` profile 决定 Markdown 切块方式：

| 字段 | 值 |
|---|---|
| `strategy` | `heading`（默认，按标题）、`fixed`（定长）、`code-aware`（避开代码块） |
| `doc_dir` | 已存在的绝对路径，须为服务用户可读；符号链接越界的文件会跳过 |

没配 `doc_dir` 只影响文档入库，不影响服务启动；`bootstrap()` 会注册内置策略并选中 `heading`。配置页保存后立即调用 `_reload_parser()`，目录无效则保留旧配置。也可运行 `scripts/seed_doc_parser_profile.py <绝对目录>` 写入选中档案（幂等，目录必须存在）。

Markdown 解析依赖 `markdown-it-py`、`mdit-py-plugins`、`mdurl`，已进 `uv.lock`；切块打包由同进程扩展 `ai_memory_document` 完成，需按 README 编进虚拟环境。写入的记忆带 `document_path` 来源，切块按 `路径#标题#序号` 生成 `provenance_ref`；历史从 `GET /dashboard/doc-ingests` 查，单条为 `GET /dashboard/doc-ingests/{id}`，沿用 `AI_MEMORY_ACCESS_TOKEN`。

## 本地开发

需要 Rust 工具链编三个同进程扩展：分词和 BM25 在 `ai_memory_retrieval`，文档切块在 `ai_memory_document`，旧密钥库的 SM3 / SM4 在 `ai_memory_gm`（见 [README](../../README.md)）。

```bash
uv python install 3.14.10
uv sync
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

单元测试不连 Qdrant、不调 LLM。集成测试打专用集合（代码默认 `ai-memory-v4-test`，必须 `*_test` 后缀），不动正式集合；向量用确定性假嵌入，不消耗额度。正式集合 `ai-memory-v5` 是 1024 维（`qwen3-embedding-0.6b`），对齐现网时显式改测试集合名和维度。默认 `pytest` 忽略 `tests/integration/`，显式打开：

```bash
# 需能连上 .env 里的 Qdrant，且 CA 路径有效
AI_MEMORY_INTEGRATION=1 uv run pytest -q tests/integration
# 对齐现网 1024 维：AI_MEMORY_INTEGRATION_COLLECTION=ai-memory-v5-test  AI_MEMORY_INTEGRATION_DIMS=1024
```

相关运维开关（默认值见 `.env.example`）：`AI_MEMORY_RATE_LIMIT*` 入口令牌桶；`AI_MEMORY_PURGE*` 物理删除已被取代或过期过久的点；`AI_MEMORY_COLD_SCROLL_PAGES` 限制每轮冷藏扫描页数；`AI_MEMORY_BRIEF_CACHE_TTL` 给 `memory_brief` 做短缓存。

## 部署与回滚

正式环境解释器使用 `<app-dir>/.runtime/venv`（Python 3.14）。systemd drop-in 示例：

```ini
# /etc/systemd/system/ai-memory-mcp.service.d/runtime314.conf
[Service]
WorkingDirectory=<app-dir>
ExecStart=
ExecStart=<app-dir>/.runtime/venv/bin/python -m app.ai_memory_mcp
```

运行时必须是 3.14：`pyproject.toml` 限定 `>=3.14,<3.15`，代码里用到了 3.11+ 的 `datetime.UTC`。但代码要保持 3.13 可解析（`[tool.ruff] target-version = "py313"`）：hook 由系统 3.13 解释器执行，且 `ruff format` 在 py314 下会把异常捕获改写成 3.14 专属的无括号 PEP 758 形式。

### 日常部署

正式环境 `.env` 通常为空（重嵌时可能写回 `AI_MEMORY_EMBED_MODEL` / `AI_MEMORY_EMBED_DIMS` 两行），其余配置由 `data/secrets.sqlite` 的选中 profile 导出。部署动作不强制跑测试，以服务状态、健康接口和日志为准；`scripts/deploy-backend.sh` 默认跳过测试，只有显式 `--with-test` 才跑本地 pytest；默认只备份 `app`/`cli`，只有显式 `--with-data-backup` 才备份数据与 `.env`。前后端两个部署脚本都支持可选 `SSH_CONFIG`，传给 ssh/scp 的 `-F`；本机系统 ssh_config 权限异常时设 `SSH_CONFIG=/dev/null` 绕过。

上传范围带运行需要的 `app/`，以及供客户端自更新读取的 `cli/ai-memory.py`（脚本有变更时再带 `scripts/`），另存 `.env`、`data/secrets.sqlite` / `data/secrets.key`。NAS 不安装、不执行这份 CLI。**不要上传 `docs/` 和 `tests/`**，也不要带 `.pytest_cache/`、`.ruff_cache/`、`__pycache__/`、`*.pyc`、`.venv/` 等开发产物。手动 rsync 同步 `app/` 和 `cli/ai-memory.py`，需要时再同步 `scripts/`，不要整目录拷贝。

1. 记录当前状态：`systemctl is-active ai-memory-mcp`；健康检查里 `embed_cache`、`distill_queue` 应为期望实现。
2. 备份到应用目录内的新目录：
   ```bash
   APP=<app-dir>
   BAK="$APP/.deploy-bak-$(date +%Y%m%d%H%M%S)"
   mkdir -p "$BAK"
   cp -a "$APP/.env" "$APP/app" "$APP/data/secrets.sqlite" "$APP/data/secrets.key" "$BAK/"
   [ -f "$APP/cli/ai-memory.py" ] && mkdir -p "$BAK/cli" && cp -a "$APP/cli/ai-memory.py" "$BAK/cli/"
   ```
3. 依赖变化先准备 wheel：本地 `python -m pip download --no-deps -d <目录> <包>==<版本>`，传到正式环境后用 `.runtime/venv/bin/python -m pip install --no-index --find-links <目录> <包列表>`。例：文档解析需要 `markdown-it-py`、`mdit-py-plugins`、`mdurl`。离线环境不要在正式环境上在线 `uv sync`。三个同进程扩展 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm` 在虚拟环境里，不随 `app/` 同步；首次部署或扩展变更时，要在目标机用 Python 3.14 按 README 的 `maturin develop --release` 命令重新编进 `.runtime/venv`。
4. 同步代码：用 `rsync -av app/ <target>:$APP/app/`，并同步 `cli/ai-memory.py` 到 `$APP/cli/ai-memory.py`；脚本有变更再同步 `scripts/`。逐个写文件后用 `sha256sum` 核对。`scripts/deploy-backend.sh` 会备份、上传、重启并验证，部署目标等参数通过环境变量提供；涉及数据、配置或迁移时加 `--with-data-backup`。
5. 迁移空跑再正式：`.runtime/venv/bin/python -m app.migrate_secrets --dry-run`，输出「密钥已经在库里」即可；`.env` 里出现新密钥时去掉 `--dry-run`。
6. 需要补齐缓存 / 队列备选时运行 `python scripts/seed_cache_queue_profiles.py`（幂等，只插入非默认行）；预设文档目录用 `python scripts/seed_doc_parser_profile.py <绝对目录>`。
7. 重启并确认：`sudo systemctl restart ai-memory-mcp`，`systemctl is-active ai-memory-mcp`，再跑一次 `memory_health` 和 `/dashboard/` 路由（401 表示鉴权生效）。
8. 回滚：把 `$BAK/app` 覆盖回 `$APP/app` 并重启；若本次部署改过 CLI，把备份的 `cli/ai-memory.py` 一并覆盖回去。配置库有改动时一并恢复 `secrets.sqlite` / `secrets.key`。脚本部署的回滚点是 `app.bak-<时间戳>` / `cli.bak-<时间戳>/ai-memory.py`；仅在 `--with-data-backup` 时另有 `data.bak-<时间戳>`。客户端按版本号判断，服务端回滚后不会自动降级。

健康检查（自签证书加 `-k`；设置了 token 就带上）：

```bash
AUTH=()
[[ -n "${AI_MEMORY_ACCESS_TOKEN:-}" ]] && AUTH=(-H "Authorization: Bearer $AI_MEMORY_ACCESS_TOKEN")
curl -sk -X POST https://<memory-host>:8765/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  "${AUTH[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"memory_health","arguments":{}}}'
```

解释器回滚：删掉 `runtime314.conf` 这个 drop-in，`systemctl daemon-reload` 后重启。

## 离线安装

离线包包含 Python 3.14、uv 和 wheel；`./install.sh <目标目录>` 会把旧 `app/` 备份成 `app.bak-*`，不动 `.env` 和旧 `venv/`。`app.bak-*` 只含 `app/`，`.env` 和 `data/` 要在部署前按第 2 步另存。运行时落在 `<目标目录>/.runtime/`。wheel 必须是 cp314 + manylinux，最高标签不超过 `manylinux_2_34`。

## 数据与备份

- 四类备份默认每天本地时刻 **04:00** 统一执行：记忆正文、Qdrant 集合快照、状态与配置、Graphiti 图库。页面「运行时开关 → 定时任务」可用 `AI_MEMORY_BACKUP_MEMORY` / `AI_MEMORY_BACKUP_QDRANT` / `AI_MEMORY_BACKUP_STATE` / `AI_MEMORY_BACKUP_GRAPHITI` 开关各类型；`AI_MEMORY_BACKUP_AT` 与 `AI_MEMORY_BACKUP_KEEP` 在应用配置里修改，保存后需重启备份线程。默认保留最近 **5** 份。
- 统一调度把每类结果写进 `data/backup-suite-state.json`。某一类失败时只重试失败类型，同一调度周期内已成功的类型不重复生成；备份历史按 `memory` / `qdrant` / `state` / `graphiti` 分类显示。
- 所有非正文备份共用 `app/backup_artifacts.py` 的 `ArtifactStore`：按类型命名、原子写本地文件、SHA-256 旁路文件、断点上传、来源状态、远端与本地保留都走同一实现；以后新增备份类型只需注册新的 `ArtifactSpec` 与 runner。
- 对象存储与数据同机时的处理：Graphiti 对象存储在 `10.147.17.150`，与 Graphiti 数据同机；04:00 拉取任务会先把加密归档写到运行环境本地的 `data/backups/graphiti/`（保留最近 5 份），再上传对象存储，因此图库主机整体丢失后仍可从运行环境本地副本恢复。恢复时 `ArtifactStore.download` 优先使用本地归档。若运行环境与图库主机同时丢失，则没有剩余副本；其他备份的数据与对象存储不在同一主机。
- 记忆正文归档仍是 `ai-memory-<UTC时间>.tar.gz`，含 `memories.json` 和可选旧 `history.db` / `graph.json`。`memory_restore` 按正文重算向量；正文相同的点不动，缺的和改过的写回。
- Qdrant 快照经 Qdrant HTTP API 创建（长超时），流式下载后 gzip 压缩，再加密上传；成功后只删除本次创建且已跟踪的服务端快照，手动快照不动。上传失败时保留本地密文与来源状态，下次复用本地产物，不重复创建 1.1 GB 快照。
- 状态归档对 `data/ai-memory.sqlite` 和 `data/secrets.sqlite` 做 SQLite 在线一致性快照，并包含 `data/secrets.key`、`.env`、`certs/`、`data/eval-questions.json`、`data/embed.json`、`data/reembed.json` 与存在的 Graphiti 队列/死信文件；`data/exports`、活动日志、报告和 `logs/` 不纳入。缺少的可选文件写进 manifest，不让整包失败。
- Graphiti 上传由 04:00 任务通过只读 SSH 拉取图库主机最新 `neo4j.dump` 与 `MANIFEST`，打包后用流式分块 AES-GCM 加密并分片上传。SSH 主机、端口、用户、私钥路径、远端备份目录和恢复目录在 Graphiti 配置档案里：`AI_MEMORY_GRAPHITI_BACKUP_HOST` / `_PORT` / `_USER` / `_KEY` / `_ROOT`，以及 `AI_MEMORY_GRAPHITI_RESTORE_ROOT` / `_HOME`；未填主机时取 `AI_MEMORY_GRAPHITI_URI` 的主机名，默认端口 2222、用户 root、私钥 `~/.ssh/id_ed25519`。
- 对象存储支持主 + 独立从副本：页面选中的档案是唯一主目标；其他档案打开「从副本」后作为额外目标，数量通过增减从副本档案调整。主从配置会导出为主目标的 `AI_MEMORY_BACKUP_*` 和内部 `AI_MEMORY_BACKUP_REPLICAS_JSON`；四类备份每次同时上传主、从目标并各自保留最近 5 份，任一已配置目标失败都会让备份失败并保留本地副本，但会先尝试完其余目标。列表取主从并集，下载按主、从顺序回退。
- 默认对象存储沿用「服务配置 → 对象存储」选中的档案：`AI_MEMORY_BACKUP_TARGET` 可为 FTP、S3 兼容 OSS 或 WebDAV，`oss` 与 `s3` 相同，`webdev` 与 `webdav` 相同；留空只留本地。远端必须设置 `AI_MEMORY_BACKUP_KEY`。每份产物旁路上传 `<name>.sha256`，新机器恢复时先校验再解密。
- `AI_MEMORY_BACKUP_TLS` 默认 `true`：S3 / WebDAV 用 https，FTP 用显式 TLS。大于 `AI_MEMORY_BACKUP_CHUNK_BYTES`（默认 8 MiB）的产物分片上传：S3 multipart、FTP `REST`、WebDAV `Content-Range`；进度在 `{name}.upload.json` 并带 `sha256`。大文件加密使用 `MEM0ART1` 分块 AEAD 格式，每块绑定序号与结束标记，截断、乱序或换文件都会失败。
- 手动入口：MCP / 维护页提供 `memory_backup`、`memory_backup_qdrant`、`memory_backup_state`、`memory_backup_graphiti` 与只读 `memory_backup_gate`。维护页「数据维护」可直接触发三类新备份。
- 恢复入口：`memory_backup_restore(kind, name, confirm)` 支持 `memory` / `qdrant` / `state` / `graphiti` 单一恢复；`memory_backup_restore_all(confirm)` 按「状态与配置 → Qdrant（无快照时回退正文）→ Graphiti」统一恢复。`confirm=false` 只返回影响清单。统一恢复先下载、校验并解密全部产物，再开始写入；任一层失败立即停止并保留已完成层的回滚点。
- Qdrant、状态与统一恢复要求先停止 `ai-memory-mcp.service`，并在执行进程设置 `AI_MEMORY_BACKUP_RESTORE_SERVICE_STOPPED=1`；状态恢复会先把当前目标文件复制到 `data/backups/restore-rollback/<时间戳>/`，不删除现场。Graphiti 恢复只把 dump 装到隔离的 `/opt/neo4j-graphiti-restore` 并校验，线上 `/opt/neo4j-graphiti` 不被覆盖，切换服务仍由人工确认。
- 迁移门禁：`scripts/scope-govern.py`（apply / confirm rollback）、`scripts/conflict-batch.py`、`scripts/dedupe_backfill.py`（write / merge / dismiss）、`scripts/triage_review_queue.py --apply`、`scripts/purge_test_data.py --apply` 在写入前调用 `app/backup_gate.py`。门禁要求四类备份都有成功记录、本地产物与匹配的 SHA-256，完成时间不早于最近一次 `memory_audit`，且不超过 24 小时；不满足时拒绝执行。可用 `python -m app.backup_gate --history-db data/ai-memory.sqlite --backup-dir data/backups` 只读检查。
- 换集合或换模型前用 `memory_export`。文件名只能落在 `data/exports/` 下，绝对路径和 `..` 会被拒绝；gzip 压缩后和展开后都不得超过 32 MiB。`memory_import` 先按 32 条一批重算向量，再在写锁里 upsert；锁忙返回 busy。
- S3 用 SigV4，默认 path-style；FTP / WebDAV 字段沿用原配置。FTPS 始终校验服务器证书与主机名，自签证书用 `AI_MEMORY_BACKUP_CA_FILE` 指定 CA。
- 只支持 `AI_MEMORY_VECTOR_STORE=qdrant`，核心记忆版本回退也依赖 Qdrant。旧版遗留的 `data/history.db` 可以删，服务已不读写。

### Graphiti 图库备份与恢复

Qdrant 正文仍是真相源。线上 Graphiti 在 `bolt://10.147.17.150:7688`，数据目录 `/opt/neo4j-graphiti/data`。Community 版 `neo4j-admin database dump` 不能对正在挂载的库执行，所以 [`scripts/backup-graphiti.sh`](../../scripts/backup-graphiti.sh) 在图库主机上把数据目录复制到工作目录。热拷贝会留下活动事务日志，脚本先在工作目录用 Bolt `27688` 拉起副本并干净停掉，再校验和 dump。备份和演练期间不停止 `neo4j-graphiti.service`，线上 `7688` 保持可连。

```bash
# 在图库主机上以 root 执行。脚本本身不装 timer，也不删 2026-12-06 / 12-13 的旧包。
./scripts/backup-graphiti.sh backup
./scripts/backup-graphiti.sh latest
NEO4J_PASSWORD=... ./scripts/backup-graphiti.sh drill
GRAPHITI_RESTORE_HOME=/opt/neo4j-graphiti-restore ./scripts/backup-graphiti.sh restore /opt/graphiti-restore/<时间戳>/neo4j.dump
```

归档落在 `/opt/graphiti-backups/<时间戳>/neo4j.dump`，默认保留 5 份、目录上限 8 GiB。演练把 dump 装到 `/opt/neo4j-graphiti-drill`，Bolt `17688` / HTTP `17475`；恢复把 dump 装到独立的 `/opt/neo4j-graphiti-restore`，Bolt `37688` / HTTP `37475`，校验后停掉。两者都拷贝线上 `system` 库以便用同一账号核对节点和关系计数。禁止把任何旧包或新 dump 直接恢复到正在服务的 `/opt/neo4j-graphiti`。图库主机上脚本在 `/opt/backup-graphiti.sh`，`graphiti-backup.timer` 每天 03:20 生成本地 dump；04:00 上传任务负责归档到默认对象存储。

## 指标与告警

`GET /metrics` 返回 Prometheus 文本（`text/plain; version=0.0.4`）。鉴权和 `/dashboard` 相同：设了 `AI_MEMORY_ACCESS_TOKEN` 就要带 `Authorization: Bearer`。计数在进程内，重启从 0 开始。

| 序列 | 含义 |
|---|---|
| `ai_memory_search_duration_seconds` | `memory_search` 耗时直方图（秒） |
| `ai_memory_search_requests_total{result}` | `ok` / `abstain`（`no_relevant_match`）/ `error` |
| `ai_memory_queue_depth{queue}` | `distill`、`review`（待审）、`graphiti`。读不到该队列时这一条省略 |
| `ai_memory_backup_failures_total` | 这次进程里没有成功的备份次数 |
| `ai_memory_graph_circuit_open{graph}` | `graphiti` 或已退役的 `projection` 为 1 时，连续失败窗口开着 |
| `ai_memory_llm_requests_total{task,outcome}` | 后台主模型调用次数，`outcome` 为 `ok` / `empty` / `error` / `timeout` |
| `ai_memory_llm_duration_seconds_sum/count{task}` | 后台主模型调用耗时 |
| `ai_memory_llm_tokens_total{task,kind}` | 模型返回 usage 时的 token 计数（`prompt` / `completion` / `total`） |
| `ai_memory_llm_fallbacks_total{task,reason}` | 后台调用回退事件（如小模型回退主模型） |
| `ai_memory_eval_regressions_total{eval}` | 评测回归门禁检出的回归次数 |

Graphiti 的 HTTP（图谱页、实体维护）连续 3 次连不上或 5xx 后，30 秒内直接返回 `graph_circuit_open`，不再请求。检索路径上的失败只把同一指标置 1，调用仍会发出。投影库本来就会在窗口内跳过调用。401 和查询错误不计失败。

告警在「系统设置 → 应用配置」的告警一行里改，保存后立即生效。地址留空就停止发送。载荷是 JSON，`type` 为 `alert`，没有记忆正文。签名密钥非空时带 `X-AI-Memory-Signature: sha256=<HMAC-SHA256>`。后台单线程，超时 5 秒，5xx/408/429 最多 3 次。同一告警名默认 900 秒内不重复。阈值留空用原来的默认：慢检索 5000 毫秒、拒答样本 20、拒答比例 0.5、队列深度 100、冷却 900 秒。进程里对应 `AI_MEMORY_ALERT_WEBHOOK_URL`、`AI_MEMORY_ALERT_WEBHOOK_SECRET`、`AI_MEMORY_ALERT_SEARCH_MS`、`AI_MEMORY_ALERT_ABSTAIN_MIN`、`AI_MEMORY_ALERT_ABSTAIN_RATIO`、`AI_MEMORY_ALERT_QUEUE_DEPTH`、`AI_MEMORY_ALERT_COOLDOWN_S`。评测回归阈值进程里对应 `AI_MEMORY_EVAL_GUARD_SCORE_DROP`（默认 0.05）、`AI_MEMORY_EVAL_GUARD_LATENCY_RATIO`（默认 1.5）、`AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS`（默认 100）、`AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA`（默认 0.10）；可比基线可放在 `data/eval-guard/baselines.json`（按 `eval_recall` / `eval_answer` / `rewrite_eval` / `brief_eval` 键存放报告），有上一份报告时优先与上一份对照；召回、答案级、查询改写会先比对双方报告 `meta` 中的 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank`、`rerank_provider`，任一侧缺失或不同则记 `compared=false` / `skip_reason=config_missing|config_mismatch`（`compatible=false`）并跳过告警，结果写入记忆巡检报告的 `eval_guard`。

| 告警 | 默认条件 |
|---|---|
| `search_slow` | 单次检索 ≥ `AI_MEMORY_ALERT_SEARCH_MS`（5000） |
| `abstain_rate` | 最近最多 50 次成功检索里，拒答比例 ≥ `AI_MEMORY_ALERT_ABSTAIN_RATIO`（0.5），且样本 ≥ `AI_MEMORY_ALERT_ABSTAIN_MIN`（20） |
| `queue_backlog` | 任一队列深度 ≥ `AI_MEMORY_ALERT_QUEUE_DEPTH`（100） |
| `backup_failure` | 一次备份没有成功 |
| `graph_circuit` | 熔断从关闭变为打开 |
| `eval_regression` | 召回、答案级、查询改写或简报压缩评测与上一份/基线相比分数下降、延迟或弃答误返回超阈值 |

本机 Prometheus 用 Docker，时序数据放在当前用户的 `doc/prometheus`（不要放进仓库）：

```bash
mkdir -p "$HOME/doc/prometheus"
# prometheus.yml 里 scrape http://host.docker.internal:8765/metrics
# 设了 token 时，把 bearer 写进 $HOME/doc/prometheus/token（权限 600），不要提交
docker run -d --name ai-memory-prometheus \
  --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:9090:9090 \
  -v "$HOME/doc/prometheus:/etc/prometheus:ro" \
  -v "$HOME/doc/prometheus/data:/prometheus" \
  prom/prometheus:v2.55.1 \
  --config.file=/etc/prometheus/prometheus.yml \
  --storage.tsdb.path=/prometheus
```

配置文件和 token 在挂载的同一目录时，把 `prometheus.yml` 放在目录根，数据放在 `data/`。容器里的进程是 uid 65534，数据目录要给它写：`sudo chown -R 65534:65534 "$HOME/doc/prometheus/data"`。页面是 `http://127.0.0.1:9090`。

## 分支与发布

功能在 `dev` 上提交并推 `origin/dev`。`master` 只收已经要发布的提交。发布 tag 只打在 `master` 上，不打在 `dev` 上。这套脚本不部署、不重启服务。

发布：

1. `dev` 工作区干净，并且已经推到 `origin/dev`。
2. `git checkout master && git merge --ff-only dev`。不能快进就停，先看清两边分叉，不要强推。
3. `python scripts/release.py prepare patch`（或 `minor` / `major`）。它把 `pyproject.toml` 的版本加一，把上一个 `v*` tag 以来的提交写进 `CHANGELOG.md`，并在本地提交 `chore: 发布 vX.Y.Z`。
4. `GITEE_TOKEN=... python scripts/release.py publish`。它打附注 tag、推 `origin master` 和这个 tag，再在 Gitee 建 Release。token 只从环境变量读，不写进仓库。

`master` 上的修补：在 `master` 提交并按上面发补丁，然后 `git checkout dev && git merge --ff-only master`，把发布提交带回 `dev`。`publish` 失败在创建 Release 时，tag 可能已经在远端，补 token 后执行 `python scripts/release.py publish --release-only`。`changelog` 和 `prepare --dry-run` 只打印，不改文件。

## 安全

- 日志记工具名、状态、条数和耗时，不记记忆正文或密钥。
- 非 loopback 监听必须有 `AI_MEMORY_ACCESS_TOKEN`，否则拒绝启动；校验用 `hmac.compare_digest`，鉴权在体积限制外层，未授权先 401。
- IP 黑白名单在「系统设置 → 应用配置」里，和 Host、Origin 白名单同一行。保存后立即生效，非法地址或网段会拒绝保存。黑名单优先。只看 TCP 对端地址，反代场景在反代上做来源限制。白名单非空时，本机回环地址（127.0.0.1、::1）仍然放行，方便在这台机器上改回名单；把回环写进黑名单则会挡住本机。进程里对应 `AI_MEMORY_IP_ALLOWLIST` / `AI_MEMORY_IP_DENYLIST`。
- 审计外送在同一页的「审计外送」。地址留空就停止。载荷与本地 JSONL 同形、不含正文；签名密钥非空时带 `X-AI-Memory-Signature: sha256=<HMAC-SHA256>`。后台单线程有界队列（256），超时 5 秒，5xx/408/429 最多试 3 次，其他 4xx 不重试。`AI_MEMORY_ACTIVITY=false` 只关本地 JSONL，webhook 仍发。进程里对应 `AI_MEMORY_AUDIT_WEBHOOK_URL` / `AI_MEMORY_AUDIT_WEBHOOK_SECRET`。反代 Basic Auth 与 TLS 配置见 [docker.md](../guides/docker.md)。
- 更换访问令牌时，旧令牌在「旧令牌宽限小时」（默认 24，1–168）内继续可用。宽限截止时间显示在同一行，由保存时写入。进程里对应 `AI_MEMORY_PREVIOUS_TOKEN` / `AI_MEMORY_PREVIOUS_TOKEN_UNTIL`。
- MCP Host / Origin 白名单：未设 `AI_MEMORY_ALLOWED_HOSTS` 时默认只有 `HOST`、`HOST:PORT` 与本机 hostname，不含外部映射地址；对外入口须显式配置 `AI_MEMORY_ALLOWED_HOSTS`。未设 `AI_MEMORY_ALLOWED_ORIGINS` 时按 hosts 生成 `http://…` 与 `https://…`。
- 请求体默认上限 64 KiB，超限 413；伪造 `Content-Length` 也拦得住。
- 环境变量里的 `AI_MEMORY_ACCESS_TOKEN` 仍是这台实例的管理员令牌，能读、改、删。另外可以签发只读或可写令牌，范围是全部、某一个项目，或仅 global；可设过期时间。轮换会发一把新令牌，旧令牌在宽限期内继续可用，默认 24 小时，`grace_hours` 取 1–168。撤销立即失效。明文只在创建和轮换的响应里出现一次，库里只存哈希。这不是多租户。项目令牌不会读到 global，也不能备份、改配置或签发令牌。`/metrics` 和 `/activity/api` 只给管理员，以及范围为 all 的令牌；节点管理页与 `/dashboard/client-nodes` 只给管理员令牌，范围为 all 的分权限令牌也拒绝。
- 不把密钥、token、密码、私钥写进记忆：URL 里的 `user:pass@host`、`eyJ` 开头的 JWT，以及「密码 / 口令 / 密钥 / 秘钥 / 私钥」后紧跟分隔符的值会被拒绝。
- `memory_export` / `memory_import` 只接受 `data/exports/` 下的相对文件名；归档和导出 gzip 有体积上限，避免压缩炸弹。
- CI 的 Semgrep 步骤读取仓库内 `.semgrep/rules.yml`，静态检查 `file://`/非 http(s) 的 `urlopen`（SSRF）、动态拼接 SQL 和弱哈希；只做门禁，不改运行时行为。已有的合法例外用行前 `# nosemgrep` 注解并写明原因（弱哈希规则使用 `# nosemgrep: ai-memory-weak-hash`），新增调用应显式校验 scheme 或使用参数化查询。

## AstrLink Guard 隐私检测服务

独立的 HTTP 服务，跑 AstrLink Guard INT8 模型做敏感信息识别 / 脱敏，纯 CPU 本地推理。与 `ai-memory-mcp` 无关，端口、token、venv 都独立。

| 项 | 说明 |
|---|---|
| 服务 | `astrlink-guard.service`（systemd，`Restart=always`，`enabled`） |
| 目录 | `<app-dir>/astrlink-guard/` |
| 代码 | `guard_service.py`；venv 在 `.venv/`（Python 3.14，onnxruntime、tokenizers、numpy） |
| 模型 | `model-int8/`（QuantumNous/astrlink-guard v0.1.3，INT8，约 36 MiB external data + 324 KiB graph） |
| 监听 | 默认 `127.0.0.1:8390`，由 `GUARD_HOST` / `GUARD_PORT` 覆盖；只在内网提供 |
| 鉴权 | `.env` 里 `GUARD_ACCESS_TOKEN`（chmod 600），`Authorization: Bearer`；`/health` 不鉴权 |
| 日志 | 同目录 `guard.log`（stdout/stderr append） |

接口（JSON）：

- `GET /health`：返回模型名、默认阈值、标签列表。
- `POST /v1/detect`：`{"text":"…","min_score":0.8}` → `{"spans":[{"label","text","start","end","score"}],"count","elapsed_ms"}`，`start`/`end` 是 Unicode 字符偏移。
- `POST /v1/redact`：同上 → `{"text":"脱敏后文本","map":{"‹EMAIL_1›":"原值"},"spans":[…]}`，占位符形如 `‹PERSON_1›`、`‹SECRET_1›`。
- `POST /v1/restore`：`{"text":"脱敏后文本","map":{…}}` → `{"text":"还原后文本"}`。

```bash
BASE=http://<guard-host>:8390
TOKEN=<GUARD_ACCESS_TOKEN>
curl -sS "$BASE/health"
curl -sS -X POST "$BASE/v1/detect" \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"text":"请联系示例用户，邮箱 user@example.com"}'
```

推理按官方 quick start：512 token 窗口、128 token 重叠、BIO 解码 + 偏移一致性、默认最低分 0.8，长文本跨窗口去重合并。10 类实体：`private_person`、`private_address`、`email`、`phone`、`account`、`payment_card`、`ip_address`、`url`、`common_secret`、`private_date`。`min_score` 调高可减少误报；低于 0.8 明显增加假阳性。

- **启动预热**：监听前用三段合成样本（短中文、英文含密钥、长文本触发滑窗）跑完整推理路径，约 1 秒，把首请求从约 230 ms 降到 6–10 ms。预热失败只记 warning，不阻断启动；`GET /health` 的 `warmed` / `warmup_ms` 可确认。关闭预热设 `GUARD_WARMUP=false`（不推荐）。
- **CPU 线程**：`GUARD_INTRA_THREADS`（默认 2）、`GUARD_INTER_THREADS`（默认 1），并设 `session.intra_op.allow_spinning=0`。ONNX 会话用 `ORT_ENABLE_ALL`，推理用进程内锁串行。
- **请求上限**：`GUARD_MAX_BODY`（默认 2 MiB）、`GUARD_MAX_TEXT`（默认 10 万字符），长文本按 128 token 重叠滑窗。

```bash
sudo systemctl status astrlink-guard
sudo systemctl restart astrlink-guard
tail -f <app-dir>/astrlink-guard/guard.log
```

模型文件来自 `QuantumNous/astrlink-guard`（`int8/`），下载时校验 `CHECKSUMS.json`。依赖装在服务自己的 venv，不要用系统 Python。
