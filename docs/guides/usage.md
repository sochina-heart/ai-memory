# 工具、项目标识、写入与检索

返回客户端的字段、作用域规则和排序都在这里。部署、环境变量和排障见 [operations.md](../operations/operations.md)。英文版：[usage.en.md](usage.en.md)。

## 客户端约定

一次非平凡任务按这个顺序用，避免中途乱写、重复教训：

```text
memory_brief（开场）
  → 干活；缺上下文再 memory_search
  → 用户给出可复用的偏好 / 决策 / 命令 / 坑 → memory_add
  → 仅当任务失败或结果意外时，收尾再 memory_reflect
```

| 该用 | 不该用 |
|---|---|
| 日常沉淀用 `memory_add`（原样写入） | 成功路径不要为了「记一下」就 `reflect` |
| 新决定盖旧决定时 `add(..., supersedes=旧 id)` | 任务中途反复 `reflect` |
| 失败/意外收尾时 `reflect(trajectory, outcome, cited_ids=…)` | 把同一句话既 `add` 又 `reflect` 各写一遍 |
| 开场 `brief`；用户不该重复说的事实先 `search` | 把临时草稿、密钥、一次性调试输出写进记忆 |

`memory_reflect` 会跑 Evaluator + Self-Reflection，写入 `kind=lesson` / `source=__self_evo__`。它比 `add` 贵，也更容易和后台整理叠出近似记忆，所以默认少用。日终 `summary` 由服务在本地 0 点自动写；只有用户点名时才手动 `memory_summarize`。

## 工具

| 工具 | 用途 |
|---|---|
| `memory_brief` | 开始任务时读近期高价值记忆（类别权重 × 时间半衰期 × 质量因子）。`core` 单独返回，不占名额，也不占 `max_tokens`。`as_of` 回看当时仍有效的记忆。冷藏不影响这里——brief 是常驻可见面，`include_cold` 只为兼容保留、传了也忽略。`include_global=false` 只看当前项目。`max_tokens` 默认 1000，硬上限 1200，只裁 `memories` 的正文 |
| `memory_digest` | 按需生成 scope 级知识全景（summary / decisions / pitfalls / environment / entities），条目全部带可回查的 `memory_ids`，响应另带 `sources`；从当前 scope 记忆和可选 Graphiti 实体生成（`limit` 默认 80，范围 10–200；`refresh=true` 跳过缓存）。默认关闭（`AI_MEMORY_DIGEST=false`），关闭、模型失败、解析失败或记忆不足 2 条时回退现有 `memory_brief` 并带 `fallback=true` / `digest_reason`；缓存按 `rt.cache_epoch()` 失效，任何记忆变更后自动失效；不写记忆、不影响默认 brief 与检索 |
| `memory_search` | 搜索。`mode` = hybrid / semantic / keyword。可按 `category` 过滤，也可按 `tags` 过滤（要求每条都被命中）。命中会按最近使用和质量升降权，并记下 `last_accessed_at`、回热。`as_of` 回看当时仍有效的记忆。默认跳过冷藏和 `private`；`include_cold=true`、`include_private=true` 才可见。`include_global=false` 只看当前项目。Graphiti 上同一次 hybrid 只做一次边搜索（`num_results=8`）。最多 8 个不在稠密检索和 BM25 里的 id 送进 RRF（`sources` 含 `entity`）；没进结果页的 id 放进 `related`。图未启用或读失败时这一路为空，没有别的 `note` 才写 `graph_unavailable`。`max_tokens` 与 brief 相同。交互调用时 `limit` 不要超过 10（上限仍是 20）。返回页的最高原始余弦低于 `AI_MEMORY_ABSTAIN_COSINE_MIN`（默认 0.55）时返回空页并带 `note: no_relevant_match`。返回空、或语义最高余弦低于 `AI_MEMORY_GAP_COSINE_MIN`（默认 0.35）时，把查询记进 `retrieval_gap`，不写进活动日志。向量检索不可用（`dense_unavailable`）且没有命中时不记。查询先走凭证脱敏。`GET /dashboard/search-gaps` 按时间倒序列出这些记录 |
| `memory_add` | 原样写入偏好、决策、命令、坑（无 LLM 改写；事实抽取靠后台 distill）。可设 `expiration_date`，用 `supersedes` 取代一条旧记忆（双向版本链）。`valid_from` 是这条事实在世界上生效的时间；被取代的那条保留到这个时刻，不传则从写入时失效。`sensitivity=private` 必须带项目：不进 brief，搜索和列表默认不返回（`include_private=true` 才返回），distill、日终总结和 reflect 不读它的正文。没写到期日时默认 90 天后过期。正文里有凭证被脱敏时，同一次调用带 `secret_ref`（例如 `1Password: prod-db`）会在末尾写成 `→ 真实值：<位置>`；不带就返回 `pointer_required=true`，payload 标 `pointer_missing`。可选 `tags` 打标签（最多 12 个、每个 ≤32 字符，统一存小写） |
| `memory_list` | 列记忆，可按 project / category / tags / keyword 过滤。`keyword` 按正文做大小写不敏感的子串匹配，在分页前过滤，响应回显去空白后的 `keyword`。`all_projects=true` 一次列出全部项目、组和 global（按 `include_global` 决定是否含 global），忽略 `project` / `group`。`as_of` 回看当时仍有效的记忆。默认跳过冷藏；`include_cold=true` 可见。`include_global=false` 只看当前项目 |
| `memory_get` | 按 id 取一条，过期、已被取代和冷藏的也返回，并带 `active`；有版本链时给 `version_prev` / `version_next`。也接受 UUID 短前缀（如正文交叉引用里的 `06a18bae`）：唯一命中才解析成完整 id 返回，命中多条报 `ambiguous` 并附 `candidates`，无命中报 `memory not found`，不会把非法 id 发给 Qdrant |
| `memory_history` | 沿 `supersedes` / `superseded_by` 展开版本链（最旧→最新），含已失效条目 |
| `memory_reflect` | 仅失败或意外时收尾调用。Evaluator + Self-Reflection，写入 `__self_evo__` 教训；可传 `cited_ids` 做引用计数。日常沉淀用 `memory_add`，不要每任务都 reflect |
| `memory_feedback` | 标记一条记忆是 `wrong` 还是 `useful`。`wrong` 增加 `reject_count`，之后排序下降；`useful` 增加 `cite_count`。记忆仍保留，不删除、不隐藏。项目范围和检索一样，能标到本项目和 global。检索之后标 `wrong` 时带上当时的 `query`，这条问句会另存成回归题；不带 `query` 仍记下反馈，不拿记忆正文编题 |
| `memory_update` | 改正文、类别、到期日或标签。类别可以单独改。`tags` 整体替换，传空列表清空。改了仍会蒸馏的经历正文时，清掉整理标记并重新入队。正文里已经带着 `[REDACTED:…]` 时，传 `secret_ref` 可以把指针补上，用来修旧条目。重写正文后若不再需要指针，会删掉旧的 `pointer_missing`；只改类别、标签、保护或到期日不会动这个标记。旧脏标记等到该条下次改正文时才清，不做一次性全库清理 |
| `memory_delete` | 删一条记忆 |
| `memory_delete_scope` | 删除一个项目下的全部记忆，包括核心槽。空项目会解析成 global，这个工具拒绝删除 global。不清理嵌入缓存和备份归档 |
| `memory_migrate_project` | 一次性把旧的路径 scope 迁到 git remote、SVN 地址或稳定名字上 |
| `memory_skill_drafts` | 把失败次数为 0、成功次数或检索次数达到 `AI_MEMORY_SKILL_DRAFT_MIN`（默认 3，可在「运行时开关 → 技能草稿」改）、并且正文带有可执行步骤的 workflow 写成 `data/skill-drafts/` 下的 Markdown。一句约定、坑点和偏好即使标成 workflow 也不写草稿。同一项目里、两两向量余弦都不低于 0.75 的候选合成一份；跨项目不合并。没有向量时仍一条记忆一份草稿。文件带 `confirmed: false` 和来源记忆 id，多条时另写 `source_ids`。已有 `confirmed: true` 的文件不覆盖，这些来源也不再写进新草稿。重新生成会去掉未确认的旧文件。不写回记忆库，也不发布成技能。打开 `AI_MEMORY_SKILL_DRAFT_LLM`（默认关）后由对话模型补充目标、前置条件、步骤、验证和常见坑，失败或超时回退原文草稿，模型输出中的 `confirmed` / `source_id` / `source_ids` 头部会被剔除。定时任务「技能草稿」默认关（`AI_MEMORY_SKILL_DRAFT`），间隔 `AI_MEMORY_SKILL_DRAFT_INTERVAL`（默认 86400 秒）；打开后维护 tick 调用同一条生成路径，审核页「生成草稿」和 MCP 仍可立即运行。审核页「技能草稿」用 `GET /dashboard/skill-drafts` 列出已写出的草稿，点「查看」读 `GET /dashboard/skill-drafts/<id>` 看正文 |
| `memory_summarize` | 总结某一天新增或更新的记忆，并写成 `category=summary`。默认昨天 |
| `memory_core_get` | 读当前 scope 的核心记忆。不传 `project` 读全局那一块 |
| `memory_core_set` | 写入或清空一块核心记忆。`slot` 为 `who`（默认）、`where` 或 `task`。空字符串只清空这一块。旧正文留下，可回退。默认类别 `preference` |
| `memory_core_history` | 列出这个 scope 的核心记忆版本，含已被替换和清空的 |
| `memory_core_restore` | 把某一版核心记忆重新设为当前。现在生效的那版会标上失效时间 |
| `memory_backup` | 把记忆正文（`memories.json`）打成归档；投影启用时额外带 `graph.json`（2026-12-13 起投影退役，实际不再有）；若仍有旧 `history.db` 会顺带打进包，服务已不再读写它。滚动不占写锁，中途新写入的点可能缺席这一份。配了 FTP、S3 或 WebDAV 时按片上传，中断可以续传 |
| `memory_restore` | 一键回退到一份归档，记忆（以及包里若有的 `graph.json`）一起回放。本地没有文件时从远端分片下载，未完成的下载可以续传 |
| `memory_export` | 把当前集合导成文件（id + payload，不含向量），只写 `data/exports/` 下的文件名。换集合或换模型前留一份 |
| `memory_export_markdown` | 把一个读范围（项目、绑定的组、显式 `group`、以及 `include_global` 时的全局）写成按类别分组的 Markdown，附出处和失效时间。凭证正文写成 `[REDACTED]`。不替代 `memory_export` |
| `memory_group_bind` / `memory_group_unbind` / `memory_group_list` | 把项目绑到一个组 slug。检索会带上项目、这个组，以及 `include_global` 时的全局。只传 `group`、不传 `project` 的写入落在组范围。项目写入仍落在项目上 |
| `memory_health_report` | 巡检建议：冷记忆、已过期、没有 project 的全局记忆、像凭证但没有 `secret_ref`、没有 episode 的蒸馏事实。只列 id，不改写。`counts` 仍按全点扫描，`cold` / `expired` 继续留在这里。`active_counts` 只统计默认 `memory_list` 可见的点；被排除但仍命中建议规则的点进 `history_counts`。`items` 仍从全点扫描取，每类最多 40 条。`refresh=false` 读上一份。间隔在定时任务页的「记忆巡检」里改，默认 86400 秒，范围 3600–31622400。进程启动后先等一个间隔。`GET /dashboard/health-report` 返回同一份报告。页面「记忆 → 记忆健康」读的是另一份计数接口，不展示这组分列 |
| `memory_backup_verify` | 核对本地归档旁边的 `.sha256`，并打开 `memories.json`。不恢复 |
| `memory_backup_drill` | 把归档和当前集合比出缺的 id 和正文不同的 id。不写回 |
| `memory_backup_qdrant` / `memory_backup_state` / `memory_backup_graphiti` | 立即生成对应类型归档并上传默认对象存储。默认每天 04:00 与 `memory_backup` 一起统一调度，保留最近 5 份；对象存储可配主目标与独立「从副本」，任一目标失败会让本次备份失败并保留本地副本 |
| `memory_backup_gate` | 只读检查四类备份是否都有成功记录、本地产物与匹配的 SHA-256，且完成时间不超过 24 小时、不早于最近一次 `memory_audit` |
| `memory_backup_restore` / `memory_backup_restore_all` | 单一或统一恢复。`memory_backup_restore(kind, name, confirm)` 恢复 `memory` / `qdrant` / `state` / `graphiti` 之一；`memory_backup_restore_all(confirm)` 依次恢复状态与配置 → Qdrant（无快照时回退正文）→ Graphiti。`confirm=false` 只返回影响清单；Qdrant、状态与统一恢复需先停服务 |
| `memory_audit_list` | 按 memory id 看修改记录：时间、机器、客户端（`mcp` 或 `dashboard`）、工具、动作。不存正文 |
| `memory_import` | 把 `data/exports/` 里的 `memory_export` 文件导回当前集合。先批量重算向量，再在写锁里 upsert；锁忙返回 busy。集合不存在会自动建。gzip 压缩后或展开后超过 32 MiB 会拒绝 |
| `memory_health` | 健康检查，含混合索引状态、`rrf_k`（权重和拒答门槛没有单独字段）、`neo4j` 是否启用（投影退役后恒为 false，属正常）、`graphiti_queue`、备份目标与上次成功时间。定时任务页的「服务健康检查」按 `AI_MEMORY_HEALTH_CHECK_INTERVAL`（默认 3600 秒，范围 60–31622400）周期执行，也能点「立即运行」；进程启动后首轮先计时；`GET /dashboard/health-check` 读最近一次结果和历史，`POST /dashboard/health-check` 带 `{"action":"run"}` 立即执行并返回结果 |
| `memory_cli_bootstrap` | 读取已部署的 `cli/ai-memory.py`，返回 `version` 与 `sha256`。默认不返回正文；`include_body=true` 才返回脚本。只给客户端 CLI 自更新用。分权令牌不能调用。文件缺失、空文件或版本号非法时返回 `ok=false` |
| `memory_import_transcripts` | 把本机上的 Claude Code / Codex transcript（`.jsonl`，也接受 `.json` / `.txt`，或一个目录）读成对话文本，交给 `memory_absorb` 抽 `kind=fact`。原始对话不入库。`provenance_writer` 是 `import`，这一次写入按低信誉进 staging。`dry_run=true` 只返回将要写的条数，不调用 `memory_add`。单文件沿用 absorb 的末尾 20000 字。一个文件失败不影响其余。一次最多 100 个文件 |
| `memory_import_git` | 接收客户端给的 commit 列表 JSON（对象或数组，每项含 `message`，可选 `diff` / `diff_summary`、`sha`），渲染后交给 `memory_absorb` 抽 `kind=fact`；`provenance_writer=import`，按低信誉进 staging 和审核队列。服务端不拉取仓库。`dry_run=true` 只返回将要写的条数，不落库。单条失败不影响其余，一次最多 50 条。默认关闭，需打开 `AI_MEMORY_GIT_IMPORT`（运行时开关「记忆与检索」） |
| `memory_absorb` | 从一段刚结束的会话文本里抽 3–6 条可复用事实，直接以 `kind=fact` 写入，原始对话不落库。和后台 distill 的区别是不需要先存 episode。`provenance_writer` 默认 `hook`（内置低信誉，进 staging）；历史导入传 `import`，只在这一次调用里并进低信誉名单。`dry_run=true` 只返回条数。短于 120 字直接跳过 |
| `memory_ingest_documents` | 按选中的 `parser` 档案扫描 `doc_dir`，把 `source=document` 的记忆对齐到文件现状。`project` 语法同 `memory_add`，不传就是 global。扫描记录只列路径、key 和动作（新增/更新/删除），不含分块正文。**当前没有 `parser` 档案，`doc_dir` 未配，调用会扫不到东西**（见 operations.md） |

每个工具都返回 `elapsed_ms`。改过工具签名后要完全退出再打开客户端，让它重新拉工具列表。

`GET /dashboard/memory-health` 只返回计数：从未访问（`last_accessed_at` 为空）、暂存及 `staging_reason`（没有 reason 的算 `confidence`；已经冷藏的暂存不计入）、已过期仍在库里的点、图上对不上现存记忆 id 的 episode（图没开时 `orphans.enabled` 为 false）、带 `superseded_by` 或 `workflow_review` 的点。不含正文。扫描失败是 503。`workflow_review` 超过保留天数后，后台只删标记和时间戳，正文和失败计数不动。

`include_global=false` 时必须传 `project` 或 `group`，否则返回错误，不会悄悄退回 global。

## 项目标识

`project` 现在按三种写法解析，写进 Qdrant 的仍是 `project:` + SHA-256 前 16 位：

| 写法 | 例子 | 实际 key |
|---|---|---|
| git remote | `git@github.com:Org/Repo.git`、`https://github.com/Org/Repo`、`ssh://git@github.com/Org/Repo.git`、`github.com/Org/Repo` | `github.com/org/repo`（主机和小写路径，去掉 `.git`） |
| SVN 地址 | `svn://172.31.19.20:8088/lcjsj/diag-pub`、`svn+ssh://user@host/repo` | `172.31.19.20:8088/lcjsj/diag-pub`（主机和小写路径，保留端口） |
| 稳定名字 | `AI-Memory` | `ai-memory` |
| 路径 | `D:\Repo\app`、`/srv/repo` | 归一化后的路径；盘符路径折叠成小写，POSIX 路径保留大小写 |

不传 `project` 进 `global`。带点的 `host/org/repo` 会当成 remote；中间没有点的 `org/repo` 仍是路径。含空格的字符串会报错。hook 推导项目时依次尝试 git remote、SVN 工作副本的 `.svn/wc.db` 仓库根地址（`svn://` / `svn+ssh://`），取不到才回退目录名 slug。

同一 remote 的四种写法哈希相同，所以 Windows、WSL、另一台机器可以共享项目记忆。盘符路径（`C:/work/repo`）整体折叠成小写，因为 Windows 卷不区分大小写：`C:/Work/Repo` 和 `c:/work/repo` 是同一个目录，不折叠会让一个项目裂成两个作用域（生产库曾出现同一项目分居两处）。POSIX 路径保留大小写，`/srv/Repo` 和 `/srv/repo` 仍是两个项目。两种情况下原始写法都留作 legacy key，大小写不同的旧 scope 仍会在读路径里被一起查到。

新记忆用 remote 或 slug。路径只为了兼容已经写进去的数据。仓库搬家或换机器之后，调用一次：

```text
memory_migrate_project(
  source="D:/old/absolute/repo",
  target="github.com/org/repo"
)
```

迁移改 payload 里的 `scope_id` / `project`，不重新嵌入。旧点若还只有 `user_id`，读路径仍按该值当作作用域。目标 scope 里已有相同正文的，源条目会被删掉并计为 `folded`，避免迁完变成两条。路径源会把当前 scope 和旧的小写 scope 一起迁走。`migrated_from` 记原来的作用域键。这是显式操作，不要在普通任务里调用。

## 写入

- **始终原样写入。** `memory_add` 不再提供 `infer` 参数；正文直接入库，事实抽取交给后台 distill。抽出的事实必须是原文里的完整句子（连续整段，不少于 12 字；带相对日期的短句除外），半句对得上不算。模型删了或改了几个字时，只在能对上原文里唯一的一句时改回那句再入库，对上多句或对不上就丢掉。`source=user-decision` 的原文、`kind=fact` 的写入，以及类别是 workflow 的原文，都不蒸馏。短原文里已经写出的句子不再另存一条。替换、提升和链接名也必须能在原文里对上，对不上的丢掉。每条事实记在它重叠的那条经历上，不一律记到这一批的第一条。
- 存储与 CRUD 走自托管 Qdrant（`app/store.py`）。
- `split=true`（默认）把 `- / *` 开头的列表（2~24 条）拆成多条，不走 LLM。编号步骤（`1.` / `1)` / `1、`，2~24 步，最多再加一行引导）整段保存；类别仍是默认的 `fact` 或 `auto` 且没有推断出别的类别时，记成 `workflow`。`category=workflow` 连项目符号列表也整段保存。超过 24 条整体存。检索命中其中一步时，返回的是这一整段。
- `dedupe=true`（默认）按 `norm_hash` 和 md5 `hash` 查重。路径项目会同时查当前 scope 和旧的小写 scope。过期或已被取代的条目不算重复，同一句话可以再写回来。
- 查重条件放在嵌套 filter 里，避免新版 Qdrant 把顶层 `should` 当成可选条件后把整段 scope 都判成重复。
- `ids` 同时包含新插入的 id 和命中去重的已有 id，可以直接交给 `memory_update` / `memory_delete`。已有 id 的详情在 `deduped`。
- `category="auto"` 用关键词推断 gotcha / decision / preference / command / fact。编号步骤在类别仍是 `fact` 时改记为 `workflow`。已经指定 decision、gotcha、preference 或 command 的，类别不变，但编号步骤仍然整段保存。
- `expiration_date` 用 `YYYY-MM-DD`。当天（UTC）仍然可见，次日从 search / brief / list 消失。`memory_get` 仍能读到。`memory_update(..., clear_expiration=true)` 去掉到期日。
- 写操作串行，读不加锁。写锁 120 秒超时返回 busy。后台 distill / evolve / summary / 核心补写，以及 `memory_reflect`、`memory_import`、`memory_restore`，先算 embedding（导入、恢复、重嵌、蒸馏和演化按 32 条一批），再持锁写 Qdrant。旧 Neo4j 投影已退役，Graphiti 的图任务异步处理，不占本次写锁。嵌入接口的 `Retry-After` 最多睡 8 秒。
- `memory_update` 改经历正文（仍是可蒸馏的原文，不是事实、教训或命令）时清掉 `distilled_on` 并重新入队。只改类别或到期日不会。重写正文且新正文不再带脱敏占位、也不再需要 `secret_ref` 时，删除 payload 里的 `pointer_missing`；`store.update` 会跳过 `None`，所以清标记走删除键。只改类别、标签、保护或到期日时保留原标记。
- 会拒绝的机密包括：8 位以上的 token / 密码样式、URL 里的 `user:pass@host`、`eyJ` 开头的 JWT，以及「密码 / 口令 / 密钥 / 秘钥 / 私钥」后面紧跟分隔符的值。`token: refresh flow`、`密钥轮换流程` 这类没有凭证值的描述不会误报。

## 取代

新的决定盖过旧的时：

```text
memory_add(
  text="Qdrant 走局域网 127.0.0.1，不再走外部代理",
  project="github.com/org/repo",
  category="decision",
  supersedes="<旧记忆 id>"
)
```

旧条目的 payload 写入 `superseded_by` 和 `invalid_at`（UTC）；新条目写入 `supersedes`。search、brief、list 和 BM25 索引都不再把旧条目算进来。`memory_get` 仍返回它，`active` 为 false，并带 `version_prev` / `version_next`。`memory_history(memory_id)` 沿双向链展开整条版本（最旧→最新）。要求恰好一条原文记忆：拆成多条时会拒绝，避免不知道该把哪一条标成后继。目标 id 不存在，或不在这次写入的范围（含该项目的旧路径 id），则整次写入取消。

`as_of` 接受 `YYYY-MM-DD`（该 UTC 日结束）或 ISO 时间。传了之后，失效时间晚于该时刻的旧记忆会重新出现在 search、brief、list 和关键词结果里。更早创建的记忆不会出现。

搜索返回后会把 `last_accessed_at`、`access_count` 写回 Qdrant，并把 `storage_tier` 设回 `hot`。这次回写是尽力而为（`wait=False`），失败不影响本次搜索结果。下一次排序用访问衰减 × 质量因子 × 引用因子，并可按 `data/rerank.json` 里的可学习权重做指数缩放。`memory_brief` 只在已经有 `last_accessed_at` 时再乘访问衰减，避免和 21 天半衰期叠两次。brief 本身不写访问时间戳。

`memory_add` 可带 provenance：`provenance_writer` / `provenance_method` / `provenance_confidence` / `provenance_ref`，并自动写入 `provenance_scope`（当前 global 或 project）。`provenance_writer` 分三档。内置低信誉是 `hook` 和 `untrusted`，写入带 `staging` 和 `staging_reason=low_trust`，brief 和默认检索看不见，直到更高信誉的来源原句再写一次，或 `memory_feedback(useful)`。命令、文档、核心槽、日终摘要不进这档。不传 writer 时按 `AI_MEMORY_TRUST_DEFAULT`（默认 `normal`），不因为没写来源就进 staging。置信度不足 0.6 的蒸馏事实仍走原来的 staging，这条再写不会把它放出来。历史导入的 writer 是 `import`，不在内置低信誉名单里；`memory_absorb` 只在这次写入时把它并进去，调用结束就恢复。启动时把 `import` 写进 `AI_MEMORY_TRUST_LOW` 效果相同。

distill、evolve、日终摘要、absorb 新写入的点按「审核范围」决定要不要在 `review_item` 里记一行待审（默认 `low_trust`，只收被 `staging` 拦下的和低信誉写入者的产物，下一段细说），不另存正文。核心槽、文档块、命令不进这张表。每行带 `enters_search`：日终摘要为 `false`，因为摘要层不进默认检索，采纳它只加一次 `useful`、不会让它出现在 `memory_search` 里（`category=summary` 除外）；其余来源为 `true`。审核页按这个字段标「不进检索」。Qdrant 里的写入规则不变。`GET /dashboard/review-queue` 只返回 id 和状态。`POST` 的 `decision=accept` 走一次 `useful`（清 `staging`，置信度至少 0.6）。`decision=reject` 走一次 `wrong`，不删点，不写 `invalid_at`。同一决定再提交一次不会重复计数。来源另有「隐私建议」（`tool=pii`）：定时任务「隐私建议」用正则扫描项目范围内未隐藏、非 private、非核心槽、非摘要/文档的记忆，命中邮箱 / 手机号 / 证件号后只往审核队列写一条 `pii` 待审行（不自动改记忆）；审核页采纳时在写锁内把该记忆标为 `sensitivity=private`（没有到期日时补默认 90 天）并记 `pii_private_accepted` 审计，没有项目范围或已失效的记忆被拒绝；驳回只关掉该行并记 `pii_private_rejected`；`pii` 待审行不受审核门禁影响，不会让记忆退出检索。写入/查询脱敏默认只覆盖凭证；打开「运行时开关 → 记忆与检索 → PII 脱敏」（`AI_MEMORY_PII_REDACT`，默认关，保存后热生效）后，邮箱 / 手机号 / 证件号也按同一套 `[REDACTED:种类]` 与 `secret_ref` 约定脱敏；Guard 本地模型带 PII 标签时也会一并识别。审核门禁在应用配置的运行时开关里，对应 `AI_MEMORY_REVIEW_GATE`，代码默认关，可在配置页的运行时开关中打开。页面保存后立即生效。打开之后，`pending` 和 `rejected` 退出 search、brief、list 和 BM25；`memory_get` 仍能读到。同一页的分桶学习重排、信任档和查询缺口阈值也是保存后立即生效。

`memory_review_list` 列出审核行并附上最多 160 字的摘录。`memory_review_decide` 采纳或拒绝一条或一批：采纳走 `useful` 并清 staging，拒绝走 `wrong`，不删点。`dry_run=true` 只返回将处理的条目和目标状态，不改审核行。单次上限 200。CLI 的 `ai-memory review approve/reject --dry-run` 和审核页批量操作都先出影响清单，确认后才写入。`ai-memory archive` 和 PreCompact hook 调 `memory_absorb`（`provenance_writer=hook`）。服务端不读取客户端的 token 预算。

伪项目 scope 治理用 `scripts/scope-govern.py`：默认盘点 `workdir` / `demo` / `soft`，`workbuddy` 只列入清单不自动归类。private、staged、核心槽和 group 只报告不迁移。写入正式库必须同时给 `--apply --confirm --map-file`，目标只能是 `global`、`archive` 或某个真实 `project`。可迁移条目若仍是评测 gold，先 remap 题面。回滚按 manifest 恢复 scope。写入和吸收路径本期不拒绝伪项目 slug。这些脚本只改记忆库元数据或题面文件，不删除磁盘或任何目录。

存量近重在审核页的「可合并」。写入时已经按 `AI_MEMORY_DEDUPE_COSINE`（默认 0.92）拦过同 scope 近邻；这一页处理的是当时没对上的旧点，包括核心槽、日终摘要和蒸馏事实之间的近似句。`扫描存量` 只读向量、在 `data/dedupe/` 写报告，不改记忆，也不进候选表。看过报告后再 `写入候选表`。合并把没选中的那条标上 `invalid_at`，不删点。核心槽和受保护记忆不能被合并掉；建议保留会优先留这两类。驳回只关掉这一对。`AI 预审` 由当前对话模型对每条待处理候选给出「建议合并 / 建议忽略 / 需人工确认」和理由，结果只写入 `data/dedupe/pre-review-*.json` 和 `pre-review-latest.json` 并在页面展示。默认仍要人确认；打开 `AI_MEMORY_AUTO_APPLY_DEDUPE`（默认关）后，预审给出 `merge`、余弦达到 `AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE`（默认 0.92）、且两侧都不是核心槽 / 受保护 / 私密记忆时，才经 `dedupe_review.decide()` 自动合并。核心槽和受保护记忆不会被建议失效。审核页的「预审记录」和「定时任务 → 近重 AI 预审」都保留最近运行记录。同一套动作也可以跑 `python scripts/dedupe_backfill.py`：默认 dry-run 扫完整库（上限 20000 条），`--write` 才写入候选，`--merge` / `--dismiss` 仍要人指定。对正式库执行前要单独确认。

「定时任务 → 存量近重」默认开，间隔 `AI_MEMORY_DEDUPE_SCAN_INTERVAL`（默认 86400 秒，范围 3600–31622400）。进程启动后首轮先计时，弹窗可「立即运行」。立即运行在后台扫描，请求马上返回「扫描已开始」，扫完后写入一份执行日志；扫描期间状态列显示「扫描中」。每一轮扫完整库、写 `data/dedupe/` 报告，并把新对写入 `dedupe_candidate`；已合并或已驳回的对不会重新打开。默认不自动合并。打开 `AI_MEMORY_DEDUPE_AUTO_MERGE` 后，只隐藏同时满足这些条件的待审对：关系是 `contains`，建议保留明确，两侧都还可见，且两侧都不是核心槽或受保护记忆。普通近重、牵涉核心槽或受保护记忆的对继续留在「可合并」。

「定时任务 → 近重 AI 预审」默认关，打开后按 `AI_MEMORY_DEDUPE_REVIEW_INTERVAL`（默认 86400 秒，范围 3600–31622400）在后台调用对话模型预审待审候选；有待审对才调用模型，没有时记录「无待审候选」。弹窗可「立即运行」，频率和开关也可在定时任务页修改；最近三次运行记录在定时任务弹窗里，审核页「预审记录」显示运行摘要、模型、耗时和报告路径。预审默认只写建议；近重预审自动合并开关默认关。

「定时任务 → 标签与类别建议」默认关，打开后按 `AI_MEMORY_TAG_SUGGEST_INTERVAL`（默认 86400 秒，范围 3600–31622400）在后台为未打标签的记忆生成标签建议和分类纠正，每轮最多 `AI_MEMORY_TAG_SUGGEST_LIMIT`（默认 30，范围 1–200）条；只写建议，不改记忆。弹窗可「立即运行」，结果在「智能诊断 → 标签建议」查看和处理。

「定时任务 → 事实一致性校验」默认关，打开后按 `AI_MEMORY_FACT_AUDIT_INTERVAL`（默认 86400 秒，范围 3600–31622400）逐条核对 `source=distilled_fact` 的活跃事实与来源原文，每轮最多 `AI_MEMORY_FACT_AUDIT_LIMIT`（默认 30，范围 1–200）条；疑点只标 `fact_audit=suspect` 并进审核队列，不改正文、不删除。结果在「智能诊断 → 事实校验」查看。

「定时任务 → 检索参数调优」默认关（每轮可用 `AI_MEMORY_TUNING_SUGGEST` / `AI_MEMORY_TUNING_SUGGEST_INTERVAL`（默认 86400 秒）/ `AI_MEMORY_TUNING_SUGGEST_LIMIT`（默认 8，范围 1–50）配置），在冻结召回题面上离线扫描检索参数，只出建议，确认后在「智能诊断 → 参数调优」应用。

「定时任务 → 缺口主动提问」默认关（`AI_MEMORY_GAP_QUESTIONS` / `AI_MEMORY_GAP_QUESTIONS_INTERVAL`（默认 86400 秒）/ `AI_MEMORY_GAP_QUESTIONS_LIMIT`（默认 10 个簇，范围 1–50）），把最新缺口聚类结果翻译成可直接问用户的问题清单，只读导出，不写记忆；回答继续走 `memory_add`。结果在「智能诊断 → 缺口提问」查看。

「定时任务 → 跨项目迁移建议」默认关（`AI_MEMORY_CROSS_SCOPE` / `AI_MEMORY_CROSS_SCOPE_INTERVAL`（默认 86400 秒）/ `AI_MEMORY_CROSS_SCOPE_LIMIT`（默认 20 条，范围 1–100）），按共享标签找跨项目相似经验并让模型判断是否值得迁移，只出建议；采纳后把来源经验以 staging 候选写入目标项目并进审核队列。结果在「智能诊断 → 跨项目迁移」查看和处理。打开 `AI_MEMORY_AUTO_APPLY_CROSS_SCOPE`（默认关）后，分数达到 `AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE`（默认 0.6）的建议会自动采纳，仍走 staging，不直接进检索。

「定时任务 → 实体对齐建议」默认关，打开后按 `AI_MEMORY_ENTITY_ALIGN_INTERVAL`（默认 86400 秒，范围 3600–31622400）读取 Graphiti 实体名并按名称相似度筛出候选对，再由对话模型判断是否同义 / 缩写 / 别名，每轮最多 `AI_MEMORY_ENTITY_ALIGN_LIMIT`（默认 20 对，范围 1–100）；只出建议，不改图、不合并实体。在图谱页「AI 对齐建议」里采纳 / 忽略 / 撤回。总开关 `AI_MEMORY_ADVISORY_AUTO_APPLY` 打开时只自动确认 `alias`；`review` 类建议要另开 `AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW`（默认关），且名称相似度达到 `AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE`（默认 0.8）才会自动写别名。

「定时任务 → 自动分类」打开 `AI_MEMORY_TRIAGE_LLM_REVIEW`（默认关）后，规则先分桶，再把 `hold` 与未达 `AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE` 的非安全工具 `suggest` 批量交给对话模型（任务名 `triage`，可分流到本地小模型）。模型给出 `bucket` / `confidence` / `reason`，写进 triage 报告的现有 `confidence` 字段，并记下 `confidence_source=llm`、规则原桶和 prompt 版本。置信度达门槛才自动调 `review_api.decide()`；核心槽、受保护、私密记忆不自动接受或驳回。每轮最多 `AI_MEMORY_TRIAGE_LLM_LIMIT`（默认 20）条，每批 `AI_MEMORY_TRIAGE_LLM_BATCH`（默认 8），超时 `AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS`（默认 15000）。模型失败、超时或解析失败时保留规则结论，不中断整轮。开关关闭时行为与原来一致。这些开关在「定时任务 → 自动分类」和「运行时开关 → 审核队列」修改，保存后热生效。

冲突建议的 `supersede` / `stale` 默认仍要人确认。打开 `AI_MEMORY_AUTO_APPLY_CONFLICT`（默认关）后，分数达到 `AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE`（默认 0.8）、且失效侧不是核心槽 / 受保护 / 私密记忆时，才经 `conflict_review.decide()` 自动失效。

打开 `AI_MEMORY_CONFLICT_ARCHIVE_LOW`（默认关）后，冲突巡检开始时和结束时，会把未决且低于对应门槛的建议，以及一侧已经失效的建议，记为忽略。近重对用余弦，门槛是 `AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE`（默认 0.8）；跨层对用词重叠，门槛是 `AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE`（默认 0.5）。忽略只写 `decisions.json` 和 `conflict_dismissed` 审计，不隐藏、不合并、不改正文。已接受或已忽略的记忆对，以及一侧已失效的对，下一轮不再送去模型。开关和两道门槛在「定时任务 → 冲突与失效建议」和「运行时开关 → 审核队列」修改，保存后热生效。

「定时任务 → AI 决策汇总」默认关（`AI_MEMORY_AI_DECISION` / `AI_MEMORY_AI_DECISION_INTERVAL` 默认 86400 秒 / `AI_MEMORY_AI_DECISION_LIMIT` 默认 30 / `AI_MEMORY_AI_DECISION_CONFIDENCE` 默认 0.8）。它读取审核分类、标签建议、实体对齐、跨项目迁移、近重预审和冲突建议的最新结果，合成一份待复核清单。只有低影响且置信度达门槛的项会经各任务自己的 `decide()` 或 `review_api.decide()` 自动处理：分类驳回、标签、实体别名、跨项目 staging。清 staging、失效和合并属于高影响，只进清单，不静默执行。它不打开各任务自己的自动应用开关。报告落 `data/ai-decision/`，页面「智能诊断 → AI 决策汇总」只读展示，接口 `GET/POST /dashboard/ai-decision`。

上述四项能力（`AI_MEMORY_TRIAGE_LLM_REVIEW`、四类 `AUTO_APPLY_*`、`AI_MEMORY_AI_DECISION`）在代码里默认关闭；NAS 正式环境已于 2026-12-24 22:44 通过运行时开关全部开启并热生效，含自动合并与自动失效，护栏仍按上述条件执行。

定时任务按优先级错峰：各间隔任务在配置间隔外叠加错峰偏移（`app/schedule_plan.py`），相邻任务间隔取运行时开关 `AI_MEMORY_STAGGER_MINUTES`（默认 10 分钟，可在「系统设置 → 定时任务」顶部改，保存热生效），定时任务页的 `cadence` 标「错峰 +N 分钟」，`next_at` 在分钟级冲突时按优先级以同样步长顺延低优先级任务；日终总结和每日备份仍按固定钟点。

队列收谁由「审核范围」决定，对应 `AI_MEMORY_REVIEW_SCOPE`，默认 `low_trust`：只有写入时被 `staging` 拦下的产物，以及写入者在低信誉名单里的产物才排队等人工，其余产物写入后直接进检索。想看全量排队就改成 `all`，行为和 2026-12-13 之前一样。日终摘要两种口径都排队，因为它本来就不进默认检索。待审超过「审核过期小时」（`AI_MEMORY_REVIEW_TTL_HOURS`，默认 24，填 `0` 关掉）会被后台扫进归档表，审核页的「已归档」标签页能看到它们：恢复把这条放回待审并重新计时，删除只删归档记录。过期归档不等于采纳——行离开队列后门禁不再拦它，但低信任写入的 `staging` 还在，检索里依旧看不见。

同一 scope、同一 category 的未隐藏蒸馏事实达到 5 条后，会多写一张主题卡：`source=topic_card`，`kind=fact`，正文是一句结论，`evidence_ids` 指向原文（最多 20 条，新的在前）。原文不删，不写 `supersedes`，也不写 `invalid_at`。卡片不是 `daily_summary`，所以默认检索能返回它；search、brief、list 和 `memory_get` 都带 `evidence_ids`。brief 不会把它折进同类别的事实。文档块、核心槽、命令、已隐藏、staging、private 的点不计入那 5 条。结论为 `NONE`、不止一句、或筛密没通过时不写卡。证据 id 集合没变时不再调模型。这张卡不进审核队列，也不写进图。`memory_search` 和 `memory_add` 的返回路径不调这个模型。库还小时实际很少触发。

任务**失败或意外、且收尾时**再调用 `memory_reflect(trajectory, outcome, cited_ids=...)`；成功路径用 `memory_add` 记事实即可，不要每任务结束都 reflect，也不要中途连打。服务侧跑 Evaluator（`EVAL …`）和 Self-Reflection（`LESSON …`），教训以 `source=__self_evo__`、`kind=lesson` 入库。嵌入在写锁外完成，图任务异步执行，不占写锁；旧 Neo4j 投影已退役，不再写 `CITES` 边。教训不进 distill 补扫，也不进 evolve 复查（evolve 只看 `kind=fact`）。`cited_ids` 按读侧 scopes 校验（含 global / legacy；无关 project 进 `rejected_cited_ids`），通过的记忆 `cite_count` 加一，并轻微更新重排权重。

长期没被用到的非核心记忆，距上次使用满 `AI_MEMORY_COLD_AFTER_DAYS`（默认 64 天）后，后台会标成 `storage_tier=cold`。这个天数和搜索排序的访问半衰期是两个开关。默认 search / list / BM25 跳过它们；`include_cold=true` 仍可读到，命中后回热。`memory_brief` 始终可见 cold（`include_cold` 忽略）。`memory_get` / `memory_history` 不受冷藏影响。关掉用 `AI_MEMORY_COLD=false`。

## 评测集

`tests/eval_set.py` 固定一小撮记忆 id 和 query→期望 id（另有 reflect 金标）。`tests/test_eval_set.py` 跑 BM25 / search / reflect，改重排或反思解析时先看这组是否红。

## 检索

五步管道：scope 过滤 → 候选（dense / BM25 / 实体）→ 有效性（过期、取代、默认跳过冷藏）→ RRF 融合 → 访问衰减 × 质量因子 × 事实/原文偏置。

- **语义通道**：query 只嵌入一次。相同文本的向量缓存默认 86400 秒、最多 256 条（`AI_MEMORY_EMBED_CACHE_TTL`，`0` 等于不命中）。默认在进程内存里；正式环境可在 `data/secrets.sqlite` 的 `cache` profile 里选中 `garnet`，`AI_MEMORY_EMBED_CACHE_BACKEND=redis` 时改存 Redis，`sqlite` 时改存本机 SQLite 文件，重启还在。选了 Redis、Garnet 或 SQLite 时，进程里仍留一份同样上限的本机 LRU：命中不走网络和磁盘，未命中才向持久层回填。Redis / Garnet 写入先落本机，再异步写穿。缓存套接字超时 1 秒，卡住时这次检索改走本机嵌入。Garnet 的地址必须带密码。作用域过滤一次查完 global 和项目（路径项目含旧 scope）；过滤同时认 `scope_id` 和旧字段 `user_id`。嵌入或向量查询失败时这一路为空，响应带 `note: dense_unavailable`，关键词通道仍可用。
- **关键词通道**：同进程扩展 `ai_memory_retrieval` 里的 BM25，按 scope 懒加载，内存里最多 32 个 scope。CJK 相邻双字，ASCII 标识符整串保留并按 `.-/:` 再切。倒排表留在扩展里。写入、回热、冷藏用 `with_upsert` / `with_remove` 增量更新，相同 tokens 返回同一对象，不整 scope 重分词。未知归属的更新不会清掉其他 scope 已建好的索引。
- 融合：加权 RRF（k=10）。hybrid 在 dense 和 BM25 之后加实体路：查询 token 加上这两路的前若干 id 当种子，图上最多 2 跳，候选最多 8 个记忆 id，分数是 `weight / (k + rank + 1)`，三路都命中就相加，`sources` 多一个 `entity`。权重默认 dense 1.0、BM25 0.4、实体 0.1（`AI_MEMORY_RRF_W_DENSE` / `AI_MEMORY_RRF_W_BM25` / `AI_MEMORY_RRF_W_ENTITY`），BM25 降到 0 等于关掉关键词通道。k 是平滑常数，不是取条数；池深看 `AI_MEMORY_HYBRID_POOL`（200）和 `AI_MEMORY_HYBRID_MAX_POOL`（256）。种子 id 不占这 8 个名额。过期、被取代、冷藏、私密和 staging 的点即使用图返回了也不进结果。图未启用或这次读取失败时第三路为空，已有 dense/BM25 结果不变；响应还没有别的 `note` 时写 `graph_unavailable`。图正常但没有邻居时不写这个 `note`，也不覆盖 `dense_unavailable`、`bm25_no_match`、`category_no_match`。没有 token 也没有种子时不打图。semantic / keyword 不走这一路。带 `category` 时，先按类别丢掉候选再排名，避免别的类别占掉名额。
- 过期（`expiration_date`）、已取代（`superseded_by` / `invalid_at`）和冷藏（`storage_tier=cold`）的点默认不进 BM25，也不出现在 search / brief / list。传了 `as_of` 时，关键词索引用当时仍有效的点临时建一份，不改常驻索引。
- 拒答：返回的那一页里最高**原始**余弦（重排覆盖 `score` 之前快照）低于 `AI_MEMORY_ABSTAIN_COSINE_MIN`（默认 0.55）时，整页返回空，`note: no_relevant_match`，不再附带 `related`。命中归一化后的原词时豁免；dense 不可用不算相关性证据。`0` 关闭。阈值按旧嵌入 `text-embedding-v4` 校准；现网嵌入已换 `qwen3-embedding-0.6b`（1024 维），换模型必须重测。
- BM25 无命中时回退纯语义，返回 `note: bm25_no_match`。类别过滤后为空则是 `category_no_match`。
- 混合检索在服务里做，不依赖 Qdrant 的稀疏向量槽。

- **本地 ONNX 重排**：默认关闭。打开 `AI_MEMORY_ONNX_RERANK=true` 后，在「运行时开关 → 本地模型」的「重排提供方」选择 `onnx`（本地 `model_int8.onnx`）或 `moark` / `dashscope`（远程 `/rerank` 接口；远程档案在「模型与存储 → 重排」配置，`dashscope` 使用阿里云百炼 `qwen3.7-text-rerank` 的 `.../api/v1/services/rerank/text-rerank/text-rerank` 接口）。hybrid 在 RRF 融合、去重之后取前 `AI_MEMORY_ONNX_RERANK_TOP_N`（默认 20）条交给重排模型；重排成功后只调整这前 N 条的顺序，未进入重排的候选仍按原顺序留给 MMR 池选多样性，再截断到 `limit`（因此 `TOP_N` 小于 `limit` 时返回条数仍能补足）。semantic / keyword 不走重排。RRF 权重、MMR、弃答门槛保持原样。模型缺失、加载失败、超时（本地 `AI_MEMORY_ONNX_RERANK_TIMEOUT_MS` 默认 1500ms；远程 `AI_MEMORY_RERANK_TIMEOUT_MS` 默认 3000ms）或上一轮还在推理时回退原 RRF 顺序。远程请求自动按每批最多 24 条候选分片。默认关闭的重排缓存打开 `AI_MEMORY_RERANK_CACHE=true` 后，对相同查询、相同候选 id/正文及顺序、相同 `top_n` 和模型的重排结果做有界 TTL 缓存（`AI_MEMORY_RERANK_CACHE_TTL` 默认 60 秒、`AI_MEMORY_RERANK_CACHE_MAX` 默认 128 条）；失败结果不缓存，关闭开关立即回到原路径。远程重排默认每次新建 `urllib` 连接；打开 `AI_MEMORY_RERANK_KEEPALIVE=true` 后改用带连接池的持久 HTTP 客户端复用连接，关闭或移除后恢复原传输路径。`timing` 日志增加 `rerank_ms`（默认关闭时是 0.0）。离线评测用 `scripts/eval-rerank.py`，报告写到 `data/rerank/`，不写召回标尺。
- **本地注入标记（只标记）**：默认关闭，与 AstrLink Guard 的凭证脱敏分开。`AI_MEMORY_INJECTION_WRITE=true` 在 `memory_add` / `memory_update` 时检测，命中给 payload 标 `injection_risk`（`medium` / `high`）、`injection_score`、`injection_model`，不改写、不拒绝；`AI_MEMORY_INJECTION_SEARCH=true` 在返回前检测命中的记忆，给命中项加同样的字段。两个开关都可单独打开，阈值 `AI_MEMORY_INJECTION_THRESHOLD`（默认 0.5）/ `AI_MEMORY_INJECTION_HIGH`（默认 0.9），超时或失败不标记。不影响结果条数、顺序和弃答，正常文档讨论提示注入也不会被拦截。检测记录按 `(memory_id, stage)` 落在 SQLite `injection_mark` 表，可用 `GET /dashboard/injections?memory_id=...&stage=write|search&risk=medium|high` 回看；`memory_get` / `memory_search` 能直接看到写入时留下的风险字段。需要人工复核时，显式调用 `POST /dashboard/injections/review`（`{"memory_id":"..."}`）把该条送进审核队列（来源 `injection`）；默认不会自动送审，也不会把记忆移出检索。样例集评测用 `scripts/eval-injection.py`，报告写到 `data/injection/`；同一份报告也由定时任务「注入评测」（`AI_MEMORY_INJECTION_EVAL`，默认关，`AI_MEMORY_INJECTION_EVAL_INTERVAL` 默认 86400 秒）和「智能诊断 → 注入评测」的「运行注入评测」触发，接口 `GET/POST /dashboard/injection-eval`（`POST {"action":"run"}` 立即运行，`{"action":"save"}` 改间隔）。评测不依赖写入/检索注入开关，不写记忆；模型缺失或加载失败只记失败，不打断服务。
- **ONNX 预热、健康与指标**：启用后的模型在服务启动和配置页保存热生效后后台预热（各跑一次极小输入），首请求不再承担加载耗时。`memory_health` 增加 `onnx`（`rerank` / `injection` 各自的开关、目录、就绪、已加载、模型名、预热结果、调用统计与超时/失败/回退次数）；`/metrics` 增加 `ai_memory_onnx_requests_total`、`ai_memory_onnx_duration_seconds_sum/count`、`ai_memory_injection_flagged_total`；简报压缩另加 `ai_memory_brief_compress_requests_total`、`ai_memory_brief_compress_duration_seconds_sum/count`、`ai_memory_brief_compress_cache_total`、`ai_memory_brief_compressed_items_total`。仪表盘「智能诊断」包含「重排评测」「注入评测」页，读 `GET /dashboard/rerank-eval` 与 `GET/POST /dashboard/injection-eval`（后者也可点击「运行注入评测」立即执行），展示当前模型状态、最近报告摘要、逐题/样例明细和历次报告，两边读写同一份 `data/injection/` 报告。
- **查询改写（默认关闭）**：`AI_MEMORY_QUERY_REWRITE=true` 时，`memory_search` 只在首次结果为空、`note=no_relevant_match`、或按现有 `AI_MEMORY_GAP_COSINE_MIN` / `AI_MEMORY_GAP_RRF_MIN` 判定为检索缺口/低分时触发。查询先走凭证脱敏再送对话模型；`AI_MEMORY_QUERY_REWRITE_MODE` 支持 `rewrite`（改写一条）、`hyde`（假设性记忆片段）、`multi`（原查询加多条变体合并，条数由 `AI_MEMORY_QUERY_REWRITE_COUNT` 控制）。超时（`AI_MEMORY_QUERY_REWRITE_TIMEOUT_MS`，默认 5000ms）、模型失败或结果为空时回退原查询。响应新增 `rewrite` 字段（`mode`、`applied`、`elapsed_ms`、`queries`），`timing` 日志增加 `rewrite_ms`；默认关闭路径完全不经过改写。离线评测与消融用 `scripts/eval-rewrite.py --questions <题面> --modes rewrite,hyde,multi`，报告写到 `data/rewrite/`，同时记录 recall@5/top1、延迟和库外弃答题的误返回率。评测与产品路径一致：只有首次空页、`note=no_relevant_match` 或现有缺口阈值命中时才改写，改写检索为空或失败时回退原查询；报告 `meta` 记录评测当时的 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank` 和 `rerank_provider`；定时任务默认跑全部 200 题（并跑完弃答题）。
- **`memory_brief` 压缩（默认关闭）**：`AI_MEMORY_BRIEF_COMPRESS=true` 且 `memories` 文本超过本次 `max_tokens` 预算时才调用对话模型把每条记忆压成更短文本；`core` 槽原样保留、不参与压缩和预算。结果按模型、来源文本摘要和预算缓存（`AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL`，默认 3600 秒，0 关闭）；超时（`AI_MEMORY_BRIEF_COMPRESS_TIMEOUT_MS`，默认 3000ms）、解析失败或没有变短时回退原来的规则截断。压缩过的条目带 `compressed: true` 和 `compressed_from_chars`，响应带 `compressed: true`；默认关闭时行为与之前一致。质量评测用 `scripts/eval-brief-compress.py`（或 `GET /dashboard/brief-compress-eval`）查看字数比、关键标识保留率、核心槽是否不变和回退情况，报告落 `data/brief-compress/`。

`memory_brief` 用类别权重 × 时间半衰期（默认 21 天）× 质量因子。decision / gotcha 高于 fact。已被取代的决定不会再和后继一起出现。`core` 数组是钉住的核心记忆，不占 `limit`。日终摘要不进 `memories`。与某个核心槽同一 `canonical_key` 的记忆也不进 `memories`，id 记在该槽的 `folded_ids`。同一 category、两侧都有已存向量且余弦不低于 0.94 的两条，只留 `rank_score` 更高的一条。折叠只改这次返回，不写 Qdrant，也不另调嵌入。`memory_search` 的排名不含核心槽和日终摘要；显式 `category=summary` 时摘要仍返回。`memory_list` 仍列出这两层。

`memory_search` 和 `memory_brief` 接受 `max_tokens`。不传是 1000。小于 1、大于 1200，或不是整数，返回错误，范围写在错误里（仪表盘对应 400）。这只限制工具返回的正文，不限制调用方自己的上下文窗口。估算和评测里的 `injection_tokens` 一样：已返回正文的字符数相加再整除 4，空正文算 0。按已经排好的顺序逐条累加，下一条会超预算就停。已经放进结果的那一条保留，哪怕它自己就超过预算。`truncated` 为 true 或 false；没放下的条数在 `omitted`（放得下就是 0）。`count` 是实际返回条数。search 的 `total` 是截断前、并且已经套过 `limit` 的命中数。brief 的 `total` 仍是折叠后的整份排序池，给管理页翻页用，不因这次截断变小。brief 的 `core` 不进这笔账，仍只受 `AI_MEMORY_CORE_MAX_CHARS` 约束。

每条 search 命中都有 `id`、`score`、`source`、`created_at`、`confidence`、`reason`。有 `valid_from` 才带这个字段，没有就省略。`confidence` 等于 `provenance_confidence`，没有就是 null。`reason` 只取下面的枚举，不生成解释句：

| `reason` | 何时 |
|---|---|
| `keyword_exact` | 查询归一化后与正文归一化后相同。这一条优先于下面的通路 |
| `hybrid_rrf` | `sources` 同时有 dense 和 bm25 |
| `dense` | 只有 dense（含纯语义） |
| `keyword` | 只有 bm25 |
| `core_pinned` | brief 的 `core` 槽位 |

brief 的普通 `memories` 不是按检索通路选出来的，枚举里没有对应项，所以不写 `reason`。`core` 写 `core_pinned`。交互式调用时 `limit` 不要超过 10；search 的硬上限仍是 20，brief 仍是 30。`docs/design/performance.md` 里 limit 12 以内耗时基本持平，20 会到约 62ms。

召回测评是「定时任务 → 召回测评」这一项，默认定时关闭。定时开关、间隔和造题条数在弹窗里改。打开后只重跑已经落在 `data/eval-questions.json` 的题面，算 recall@5 和 top1，不调对话模型。打分前按与 `memory_search` 相同的可见性检查 gold：已合并的跟随仍可见的保留侧；gold 已隐藏且没有可跟随的保留侧时记入报告，不计入 recall@5 / top1 分母。检索使用该 gold 当前的 project。`scripts/eval-recall.py inspect` 只读出对照；`repair` 默认只预览，加 `--apply` 才改题面里的 gold id 和 project，问句不动。`affected` 列出 gold 落在给定 id 上的题；`remap` 按映射改 gold，默认 dry-run，`--apply` 先写带时间戳的备份再原子替换；目标缺失、不可见或映射有歧义时失败退出。`validate` 校验 JSON、键集合、UUID 和 gold 可见性；`rollback` 只从备份恢复题面文件。问句和弃答集保持不动。造题走 `scripts/eval-recall.py`，或 `POST /dashboard/eval-recall` 带 `{"action":"generate"}`；用模型页勾选的「测评造题」，没勾就用默认语言模型。题面由记忆正文反推，只留在服务器的 `data/`，不进仓库。没有题面时定时跑会记一笔「还没有题面」，然后等到下一个间隔。每次成功的造题和跑分另存一份题面 / 报告到 `data/questions/<编号>.json`、`data/reports/<编号>.json`，`GET /dashboard/eval-recall/questions` 和 `/runs` 能查历次编号、时间和文件；失败的不归档。同一套题跑过两次以后，`/runs` 里能按套题对比历次 recall@5 和 top1；换题之后从新的一套重新计。检索页把一条命中标成不对时，会带上当前问句，另存成回归题。这些题不写进冻结题面，跑分结果单独保存，接口不返回问句正文。负反馈回归也可在「定时任务 → 负反馈回归」按 `AI_MEMORY_EVAL_FEEDBACK_INTERVAL`（默认 3600 秒，进程启动后首轮先计时）独立定时或立即运行；`GET /dashboard/eval-feedback` 读结果，`POST /dashboard/eval-feedback` 带 `{"action":"run"}` 立即执行。召回测评报告同时记下运行时的 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank` 和 `rerank_provider`，答案级评测报告在 `meta` 中记同样四个字段，便于和不同检索开关的结果分开比较。召回测评的 `GET /dashboard/eval-recall` 返回最近报告与运行记录，`GET /dashboard/eval-recall/runs` 返回历次归档摘要，`GET /dashboard/eval-recall/questions` 返回题面归档元数据。记忆列表和演化时间线里标不对时没有问句，不编回归题。

## 智能诊断

仪表盘「智能诊断」（`/diagnostics`）有十五页：答案评测、诊断明细、缺口聚类、缺口提问、冲突建议、跨项目迁移、AI 决策汇总、标签建议、事实校验、参数调优、注入标记、重排评测、注入评测、改写评测、简报压缩。除人工确认/撤回、标签建议采纳、缺口聚类草稿，以及代码默认关闭、NAS 正式环境已开启的自动应用 / AI 决策汇总外都不改记忆；各评测页只读或只在后台/手动触发，不改默认检索链路；「注入标记」页只读展示可选的本地 ONNX 检测记录；「AI 决策汇总」只读展示统一清单。

- **答案评测**：读 `data/eval-questions.json` 的前 N 题，每题先走同一套 hybrid 检索，取前 K 条作为材料让对话模型作答，再让裁判模型对照来源记忆打 `correct` / `partial` / `wrong` / `missing`。报告写到 `data/eval-answer/answer-*.json` 和 `latest.json`，含作答、判定、理由、引用 id、检索排名和诊断项；`recall@5` / `top1` 的召回标尺不变。诊断项会把检索未命中的来源 id、答错的来源 id、低置信命中和记忆巡检（cold / expired / orphan_fact 等）标出来。开关、间隔、题数和前 K 条在「定时任务 → 答案级评测」改，默认 `AI_MEMORY_EVAL_ANSWER=false`。
- **缺口聚类**：读取 `retrieval_gap` 里最近 `AI_MEMORY_GAP_CLUSTER_DAYS` 天、最多 `AI_MEMORY_GAP_CLUSTER_LIMIT` 条已脱敏查询，让对话模型按主题聚类，给出代表查询、来源缺口编号和建议补充的记忆方向。报告写到 `data/gap-clusters/clusters-*.json` 和 `latest.json`，可重复运行；模型失败时退回按归一化查询分组的规则结果，并标 `fallback`。默认只读，不写记忆。打开 `AI_MEMORY_GAP_CLUSTER_DRAFT`（默认关闭）后，页面每个主题簇可人工点「生成草稿」，把该簇建议作为 `source=gap_cluster` 的暂存候选记忆写入并送进审核队列（来源 `gap_cluster`），人工在审核队列采纳后才进入检索；不会自动生成或自动入库。草稿可点「撤回」删除暂存点并留下 `gap_cluster_draft` / `gap_cluster_revoke` 审计记录。
- **标签建议**：后台任务扫描未打标签的可见记忆（跳过私密、已失效、核心槽、日终摘要、文档块和已有标签的条目），调用当前对话模型给出 1–5 个短标签建议和分类纠正（只在当前分类明显不对时建议改，标签统一小写、最多 32 字符、每轮每条约 6 个）；有效建议累计写入 `data/tag-suggest/suggestions.json`，每轮报告另存 `data/tag-suggest/tag-suggest-*.json` 与 `latest.json`，决定记 `data/tag-suggest/decisions.json`。页面可采纳 / 忽略 / 撤回：采纳在写锁内更新该记忆的 `tags` / `category`（并重挂图谱分类、失效 brief 缓存），撤回恢复原值（原键不存在时删除键），都写 `memory_audit`（动作 `tag_suggest_accepted` / `tag_suggest_dismissed` / `tag_suggest_revoked`，工具 `tag_suggest`）；记忆正文变化、已失效或标签分类已被改动时拒绝。模型失败只记失败列表，不标记已见，下一轮重试；无变化（含分类未变、无标签）记 `no_change` 并跳过该签名。接口 `GET /dashboard/tag-suggest`（`?report=<归档文件名>` 看历史报告）、`POST /dashboard/tag-suggest`（`action=run` 或 `save`）、`POST /dashboard/tag-suggest/decide`（`{"suggestion_id":"...","decision":"accepted|dismissed|revoked"}`）。
- **冲突建议**：候选对来自「可合并」的待审近重，以及同 scope 内核心槽 / 日终摘要 / 蒸馏事实之间文本相近的跨层对。页面可按动作过滤、勾选后先 dry-run 再确认批量处理。对话模型给出 `duplicate` / `conflict` / `stale` / `supersede` / `ignore` / `review` 和理由；`supersede` / `stale` 会附建议保留的表述。报告写到 `data/conflicts/conflict-*.json` 和 `latest.json`，结论默认只作建议；打开 `AI_MEMORY_AUTO_APPLY_CONFLICT` 后，高置信且失效侧不是核心槽 / 受保护 / 私密记忆的 `supersede` / `stale` 才会自动确认。打开 `AI_MEMORY_CONFLICT_ARCHIVE_LOW` 后，近重余弦低于 0.8、跨层词重叠低于 0.5，或一侧已失效的未决建议会在巡检时自动忽略。页面统计里的「归档」是当轮自动忽略的条数。核心槽和受保护记忆不会被建议失效。页面可切换到历次归档报告并对其中的建议做决定（`decide` 会查找最新及归档报告），「确认」对 `supersede` / `stale` 才把失效侧标成 `superseded_by` + `invalid_at`（拿写锁、写 `memory_audit`），其余动作只记录确认 / 忽略；对已确认生效的失效可「撤回失效」（`decision=revoked`），恢复失效侧原有字段（原先没有的失效标记会删除）和保留侧原有 `supersedes`，把失效侧放回 BM25 缓存并记 `conflict_revoke` 审计。周期巡检结果也挂到记忆巡检报告的 `conflicts` 字段。
- **AI 决策汇总**：读取各诊断任务最新结果，按统一置信度列出待复核项。低影响且达 `AI_MEMORY_AI_DECISION_CONFIDENCE` 的项可自动处理；清 staging、失效、合并只留在清单里。页面只读，立即汇总走 `POST /dashboard/ai-decision`（`action=run`），历史报告用 `?report=<归档文件名>`。

三个任务的读写接口：`GET/POST /dashboard/eval-answer`、`GET/POST /dashboard/gap-clusters`、`GET/POST /dashboard/conflict-review`；冲突建议的人工决定走 `POST /dashboard/conflict-review/decide`，请求体 `{"suggestion_id":"...","decision":"accepted|dismissed|revoked"}`；批量走 `POST /dashboard/conflict-review/decide-batch`，请求体 `{"suggestion_ids":["..."],"decision":"accepted|dismissed","confirm":false}`，`confirm` 不为 true 时只返回影响清单。失效侧仍是评测 gold，或题面文件损坏无法核对时，拒绝把该侧标失效。部分失败时返回逐条结果，已成功项不重做。（`GET /dashboard/conflict-review?report=<归档文件名>` 可读历史报告）；缺口草稿走 `POST /dashboard/gap-clusters/draft`（`{"cluster_index":0}`）和 `POST /dashboard/gap-clusters/revoke`（`{"memory_id":"..."}`），也可用 `POST /dashboard/gap-clusters` 的 `action=draft|revoke`。召回、答案级、查询改写、简报压缩评测完成后会自动与上一份报告（或 `data/eval-guard/baselines.json` 中的基线）对比：召回、答案级、查询改写会比较双方报告的 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank`、`rerank_provider`，任一侧缺失或开关不一致时跳过比较（`compared=false`、`skip_reason=config_missing|config_mismatch`）且不告警；阈值由 `AI_MEMORY_EVAL_GUARD_SCORE_DROP`、`AI_MEMORY_EVAL_GUARD_LATENCY_RATIO`、`AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS`、`AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA` 控制；回落或延迟/弃答误返回超阈值时写入记忆巡检报告的 `eval_guard` 并触发 `eval_regression` 告警。定时任务页可改开关、间隔和每轮上限，并查看 `data/eval_answer/`、`data/gap_cluster/`、`data/conflict_review/` 里的执行记录。用例在 `tests/test_eval_answer.py`、`tests/test_gap_clusters.py`、`tests/test_gap_cluster_drafts.py`、`tests/test_conflict_review.py`、`tests/test_eval_regression.py`、`tests/test_rewrite_eval.py`、`tests/test_injection_eval.py`；统一 LLM 观测、安全扫描与重排候选池分别在 `tests/test_llm_observe.py`、`tests/test_semgrep_rules.py`、`tests/test_rerank_mmr_pool.py`。

- **事实校验**：后台任务扫描未隐藏、非 private 的 `source=distilled_fact` / `kind=fact` 记忆（跳过核心槽、摘要、文档等非事实层），按 payload `episode_id` 读取来源原文核对：先做规范化子串匹配（`consolidate.grounded_in`），一致记 `grounded`（1.0）；不一致或缺来源时调用当前对话模型（可按现有分流走本地小模型，任务名 `fact_audit`）输出 `supported` / `partial` / `unsupported` 与 0–1 分数；低于 0.5 分或 `unsupported` 判为疑点。疑点在写锁内给该记忆 payload 写 `fact_audit=suspect`、`fact_audit_score`、`fact_audit_reason`、`fact_audit_at`，并向审核队列写一条 `tool=fact_audit` 的待审行；不改正文、不隐藏、不删除，疑点后来核对通过时清掉这些字段。报告落 `data/fact-audit/fact-audit-*.json` 与 `latest.json`，已见签名存 `state.json`；模型失败或解析失败只记入 `failures` 且不标记已见，下一轮重试。审核页来源「事实校验」：采纳在写锁内清除疑点标记并记一次 `useful`（`fact_audit_accepted` 审计），驳回保留标记并记一次 `wrong`（`fact_audit_rejected` 审计），工具都为 `fact_audit`；`fact_audit` 待审行不受审核门禁影响，不会让记忆退出检索。接口 `GET /dashboard/fact-audit`（`?report=<归档文件名>` 看历史报告）、`POST /dashboard/fact-audit`（`action=run` 或 `save`）。
- **跨项目迁移**：后台任务扫描项目 scope、未隐藏、非 private、非核心槽、非摘要/文档、未暂存、非 `source=cross_scope`、分类在 gotcha / decision / workflow / preference / lesson / fact 且带标签的记忆；对每个来源记忆与其他项目里共享标签的锚点计算 Jaccard 分数（至少 0.34，取最高分锚点，同分取较新记忆 id 小者），候选按分数降序取前 `AI_MEMORY_CROSS_SCOPE_LIMIT` 条以内，调用当前对话模型（任务名 `cross_scope`，可分流小模型）给出 `suggest` / `ignore` 与理由，理由过凭证与 PII 检查；同签名已见不再调模型，模型失败记入 `failures` 且不标记已见。建议累计写入 `data/cross-scope/suggestions.json`，每轮报告落 `data/cross-scope/cross-scope-*.json` 与 `latest.json`，决定记 `decisions.json`，签名状态存 `state.json`。页面可采纳 / 忽略 / 撤回：采纳先校验来源记忆仍存在、未隐藏、非 private 且正文未变化，再以 `source=cross_scope`、`provenance_writer=dashboard`、`staged=true` 写入目标项目并写一条 `tool=cross_scope` 待审行，记 `cross_scope_accepted` 审计（工具 `cross_scope`）；撤回仅在该候选还未被审核确认时删除它并记 `cross_scope_revoked`；忽略只记 `cross_scope_dismissed`。来源记忆和检索链路都不被修改。接口 `GET /dashboard/cross-scope`（`?report=<归档文件名>`）、`POST /dashboard/cross-scope`（`action=run` 或 `save`）、`POST /dashboard/cross-scope/decide`（`{"suggestion_id":"...","decision":"accepted|dismissed|revoked"}`）；审核页来源新增「跨项目迁移」（`tool=cross_scope`），采纳走一次 `useful`（清 staging）、驳回走一次 `wrong`。
- **缺口提问**：后台任务读取最新缺口聚类报告 `data/gap-clusters/latest.json`，按簇大小取前 N 个簇（`AI_MEMORY_GAP_QUESTIONS_LIMIT` 默认 10）调用当前对话模型（任务名 `gap_questions`，可分流到本地小模型）生成 1–3 个可直接问用户的短问题，附簇主题、代表查询、补充建议和原始缺口行 id；问题文本与理由会过凭证正则和 PII 正则，命中即丢弃；模型失败或解析失败时回退规则模板并记入 `failures`。成功生成的簇按签名缓存到 `data/gap-questions/cache.json`，同一批缺口重复运行得到相同问题；报告落 `data/gap-questions/gap-questions-*.json` 与 `latest.json`。页面只读展示，可复制导出的 Markdown 清单给 agent 使用（`export` 字段）；不新建写入通道、不自动写记忆，用户回答走 `memory_add`。接口 `GET /dashboard/gap-questions`（`?report=<归档文件名>` 看历史报告）、`POST /dashboard/gap-questions`（`action=run` 或 `save`）。
- **参数调优**：后台任务读取冻结题面 `data/eval-questions.json`，以当前运行时参数为基线，围绕 `rrf_k` / `rrf_w_dense` / `rrf_w_bm25` / `rrf_w_entity` / `mmr_lambda` / `abstain_cosine_min` 做单因子扫描（候选值按与当前值距离交错排列，最多 `AI_MEMORY_TUNING_SUGGEST_LIMIT` 组，默认 8），逐组走 `scripts/eval-recall.py` 的 hybrid 打分路径计算 recall@5、top1、p50/p99 和弃答指标；推荐项必须通过回归门禁（recall@5 降幅不超过 `AI_MEMORY_EVAL_GUARD_SCORE_DROP`，p99 不超时延阈值，弃答失败增幅不超阈值）且 top1 严格优于基线（top1 持平则要求 recall@5 更高）。报告落 `data/tuning-suggest/tuning-suggest-*.json` 与 `latest.json`（含 meta / baseline / candidates / recommendation / reason / regressions / failures）；基线相对上次报告的基线超门禁阈值时记入 `regressions` 并按回归告警；无题面或题面为空时直接失败提示「还没有题面，先造题」。不自动改任何参数：页面上对推荐项点「应用」才调用 `POST /dashboard/tuning-suggest`（`action=apply`，带 `name`）把所选参数写入检索调参 profile（kind `retrieval`）并经既有热生效路径重载运行时开关；应用记录（含应用前参数）写 `data/tuning-suggest/decisions.json`，`action=revert` 可回滚到应用前的值。接口 `GET /dashboard/tuning-suggest`（`?report=<归档文件名>` 看历史报告）、`POST /dashboard/tuning-suggest`（`action=run` / `save` / `apply` / `revert`）。
- **注入标记**：「智能诊断 → 注入标记」读 `GET /dashboard/injections`，可按 `memory_id`、`stage`、`risk` 筛选；「送审」走 `POST /dashboard/injections/review`，把该条加入审核队列（来源 `injection`）。页面上能看到写入 / 检索两个开关、阈值和每条记忆的最新风险分数。
- **本地小模型 provider（默认关闭）**：在「系统设置 → 应用配置 → 本地小模型」新建档案，`provider` 可选 `openai`（任意本地 OpenAI 兼容端点，例如较大的模型走 llama.cpp / Ollama / vLLM）或 `onnx`（进程内 ONNX 因果模型 + KV cache 解码，适合一二百 MB 的 int8 模型；示例：onnx-community 的 SmolLM2-135M-Instruct-ONNX 的 `model_int8.onnx` 约 129MB，不需要单独的 llama.cpp/Ollama 服务；该小模型效果有限，中文任务建议先实测或换更大模型）。「运行时开关 → 本地小模型」控制总开关、分流比例 `AI_MEMORY_SMALL_LLM_RATIO`、适用任务 `AI_MEMORY_SMALL_LLM_TASKS`（默认 `summary,distill,evolve,topic_card,absorb,relink,reflect`，也可加 `query_rewrite` / `brief_compress` / `skill_draft`）、超时、失败回退（默认开）和最大输出 token。路由按任务与输入摘要的确定性哈希落在比例内才走小模型；失败、超时、空输出或未配置档案时按配置回退主模型，开关关闭时完全不经过该路径。`memory_health` 增加 `small_llm` 状态与 `llm` 统一调用观测（按 task 统计请求/结果、耗时、可用时的 token 和回退）；`/metrics` 增加 `ai_memory_small_llm_requests_total{task,outcome}`、`ai_memory_small_llm_fallbacks_total{task}`、`ai_memory_llm_requests_total{task,outcome}`、`ai_memory_llm_duration_seconds_sum/count{task}`、`ai_memory_llm_tokens_total{task,kind}` 与 `ai_memory_llm_fallbacks_total{task,reason}`。不替换现网嵌入，也不把检索微调直接替换现网模型。
- **改写评测 / 简报压缩**：「智能诊断」的「改写评测」读 `GET/POST /dashboard/rewrite-eval`，展示 baseline 与 `rewrite` / `hyde` / `multi` 的 recall@5、top1、延迟、回退和库外弃答题误返回，可立即运行，也可在「定时任务 → 查询改写评测」配置开关、间隔、题数和策略（默认关闭，题数默认 200）；报告落 `data/rewrite/`。「简报压缩」读 `GET /dashboard/brief-compress-eval` 展示压缩比、关键标识保留率、核心槽是否变化、回退和逐条明细（脚本 `scripts/eval-brief-compress.py`，报告落 `data/brief-compress/`）。模型开关和参数在「系统设置 → 应用配置 → 运行时开关」的「本地模型」「查询改写」「简报压缩」「技能草稿」分组修改，保存后热生效并触发已开启 ONNX 模型的预热。定时生成草稿的开关和间隔在「定时任务 → 技能草稿」，默认关闭。

`GET /metrics` 用 Prometheus 文本给出检索耗时、拒答次数、队列深度、备份失败、图库熔断、评测回归、后台 LLM 调用与 token 观测。设了访问令牌就要带 Bearer。告警 webhook 在「系统设置 → 应用配置」里改，抓取方式见 [operations.md](../operations/operations.md)。

管理员令牌之外，可以签发本实例的分权限令牌。在「系统设置 → 应用配置」里，「分权限令牌」和「访问令牌」一样列在表中，点「查看」打开窗口后签发、轮换和撤销。`role` 是只读或可写，`scope` 是全部、某个项目或仅全局；某个项目时要填项目。到期时间可留空，留空则不过期。明文形如 `aim.<id>.<secret>`，只显示一次。列表不返回明文。轮换会签发新令牌，旧令牌在宽限结束前仍可用。撤销马上作废。只读令牌不能写、不能删、不能审核。项目令牌只能碰那个项目，检索不再带上 global。global 令牌不能写进项目。备份、配置、导入导出和签发令牌仍要管理员令牌。MCP 仍可用 `memory_token_create`、`memory_token_list`、`memory_token_rotate`、`memory_token_revoke`。

仪表盘「检索与图谱」里的「试调」走同一条 `POST /dashboard/search`，并带 `explain: true`。留空的旋钮用线上值；填了的 `rrf_k`、`rrf_w_dense`、`rrf_w_bm25`、`rrf_w_entity`、`mmr_lambda`、`abstain_cosine_min` 只覆盖这一次，不写回配置。响应里的 `explain.weights` 是这次生效的数，`explain.abstain.reason` 为 `no_relevant_match` 时本页被清空。每条命中的 `explain` 给出向量、关键词、实体三路贡献，以及访问、质量、引用因子。`explain.mmr_dropped` 是 MMR 没放进本页的 id。普通「检索」和「简报」不带这些旋钮。

`GET /dashboard/timeline` 按项目列出版本链，旧版本和已失效的行留在链上，私密记忆不出现。`as_of` 只改变每一版在那天是否 `active`，不改变链的成员。`entity` 是正文子串，大小写不敏感，链上任一版匹配就保留整条链。一次最多扫描 2000 条，超出时 `truncated` 为 true。仪表盘「演化时间线」用滑块写这个 `as_of`。

图谱页可以维护实体别名、合并两个 Graphiti 实体、删除无主实体。别名存在共用的 SQLite 里，不改写后续写入的正文。合并在一次事务里把 `RELATES_TO` 和 `MENTIONS` 挪到保留的实体上，再删除源实体，并把涉及到的 `fact` 记进 `entity_merge`。无主实体是没有这两种关系的 `Entity`。已退役的投影图不参与。页面还显示「AI 对齐建议」：后台任务用名称相似度筛出候选对后由当前对话模型判断是否同义 / 缩写 / 别名，建议累计写在 `data/entity-align/`（`suggestions.json`、`latest.json`、归档报告和 `decisions.json`）；采纳只写 `entity_alias`，不改图、不删实体，可撤回恢复原别名。采纳 / 忽略 / 撤回都记进 SQLite 的 `entity_audit`，页面「最近对齐操作」和 `GET /dashboard/entities` 的 `audits` 字段可见；接口 `GET/POST /dashboard/entity-align`（`action=run|save`，`?report=<归档文件名>` 看历史报告）与 `POST /dashboard/entity-align/decide`（`{"suggestion_id":"...","decision":"accepted|dismissed|revoked"}`）。

## 核心记忆

每个 scope 三块：`who` 是身份，`where` 是环境，`task` 是当前任务。合计不超过 `AI_MEMORY_CORE_MAX_CHARS`（默认 2000），身份占一半，环境和任务各四分之一。某一块超限只拒绝这一块，不会让模型改写另外两块。不传 `slot` 时写入 `who`，旧数据也算 `who`。`memory_core_get` 的 `core` 仍是 `who`，`slots` 里有三块和各自的 `limits`。再写同一块会新插入一条，另一块不动，并把这一块的上一版标上 `invalid_at` 和 `superseded_by`。正文还在，`memory_get` 和 `memory_core_history` 都能读到；但后台清理（`AI_MEMORY_PURGE*`）会在失效满 `AI_MEMORY_PURGE_AFTER_DAYS`（默认 90 天）后物理删除，超过这个窗口的版本和 `as_of` 回看就找不回来了。空字符串同样只是标失效，不删点。`memory_core_restore(memory_id)` 把选中的那版重新设为当前，现在生效的那版改成失效。`as_of` 因此也能看到当时的核心记忆。后台把事实补进核心记忆时走同一条路径，补错了可以回到补之前的那一版。进写锁时再对一下当前文本；和算向量时看到的不一样，就在锁外按新文本重算后再写。落库前若又被改过，这次补写放弃，不会盖掉你刚 pin 的那块。对话窗口满了之后怎么摘要，仍由客户端自己做，这个服务看不到那条消息流。

## 图库（Graphiti；旧 Neo4j 投影已退役）

Qdrant 继续存正文、向量和检索。**Neo4j 投影库已于 2026-12-12 退役**：`graph_store` 的投影策略 `selected()` 恒假，写入不再投影 scope、取代边、`RELATES` 和 `CITES`，`secret_store` 的 `neo4j` 种类也不再导出 `AI_MEMORY_NEO4J_*`。图只走 `AI_MEMORY_GRAPHITI_URI` 指向的 Graphiti。`memory_search` 仍会读实体关系和引用边。同一次 hybrid 只做一次边搜索（`num_results=8`）：最多 8 个不在稠密检索和 BM25 里的 id 送进 RRF，没进结果页的 id 放进 `related`。结果是空页时不附 `related`。`memory_graph` 不复用这次搜索，种子仍是 brief。图读失败不影响 Qdrant 结果。连不上图数据库时 Qdrant 写入照常成功，`memory_health` 的 `neo4j` 表示 Graphiti 的驱动和 URI 是否就绪，不表示刚才那次连接成功。密码存在 `data/secrets.sqlite` 的 `graphiti` profile 里（密文），启动时 overlay 到 `AI_MEMORY_GRAPHITI_PASSWORD`。图库地址由 `graphiti` profile 提供，例如 `bolt://<graph-host>:7688`（按对端要求选择 TLS）；本地默认 `bolt://127.0.0.1:7688`。URI 留空则不连、也不写任何实体边。实体 `RELATES` 不会在启动时自动重抽。已经落库的原文，包括打过 `distilled_on` 的，仍可用同一套选中配置跑 `python -m app.relink`（或 `python -m app.ai_memory_mcp --relink`）再抽实体边，不改 Qdrant。`relink` 的保护名单目前只列了旧集合名 `ai-memory-v4`，非本机 Neo4j 目标也默认拒绝写入；现网运行集合是 `ai-memory-v5`，补给正式环境旧原文需显式放行目标后才写入。

配了 `AI_MEMORY_GRAPHITI_URI` 就由 Graphiti 写实体边，投影驱动不再打开，即使和旧的投影地址是同一个 Bolt。检索拿到的 id 是 episode 的 `name`，也就是 Qdrant 里的记忆 id。`neo4j` 配置种类已标 `retired`，启动时不再导出 `AI_MEMORY_NEO4J_*`；旧投影实例已移除。

## 日终总结

服务在**本地时间 0 点**为刚结束的那一天写总结。每个有新增或更新的 scope 各一条，类别是 `summary`，记在原来的 scope 里。同一天再跑会覆盖当天那条，不会越积越多。当天没有变化就不写。送进模型的当天记忆标成数据，不当成要执行的指令。模型若回复 `NONE`，或结果像密钥，也不落库。

进程在 0 点之后才启动时，不会补写漏掉的那次。需要的话手动调用：

```text
memory_summarize()                         # 昨天，所有有变化的 scope
memory_summarize(day="2026-11-28")         # 指定本地日期
memory_summarize(project="github.com/org/repo", include_global=false)
```

关掉自动任务：`AI_MEMORY_DAILY_SUMMARY=false`。工具本身仍然可用。日志只记日期、条数和跳过原因，不记总结正文。

## 节点管理（客户端 CLI）

管理界面「运行监控 → 节点管理」（`/nodes`）只读列出已上报的客户端机器，接口是 `GET /dashboard/client-nodes`。CLI 在已有 MCP 请求上附带 `X-AI-Memory-Node` 与 `X-AI-Memory-CLI-Version` 头，服务端按机器 ID 覆盖最近上报；不上报不新增节点，也不从记忆 `source` 反推。列表显示机器 ID、CLI 版本、服务端当前可下发版本、是否落后、最近上报时间和在线/过期状态；默认每页 10 条，可按机器 ID、是否落后、是否过期筛选。超过 7 天未上报标为过期但记录保留；读不到可下发版本时落后状态显示未知。没有节点时页面会提示需要客户端升级到支持上报的 CLI。该页和接口只给管理员令牌，分权限只读/可写令牌即使范围为全部也不能访问；响应不含令牌、证书或客户端配置内容。`data/ai-memory.sqlite` 的 `client_node` 表保存每台机器一条最近记录。服务端可下发版本取自 `cli/ai-memory.py` 的 `CLI_VERSION`；任何 CLI 内容改动都必须递增该版本号（`YYYY.MM.DD.N`，同日多次改动递增末段），否则 `self-update` 会按同版本跳过更新、落后状态也会失准。

## 配置前缀对照

「服务配置 → 系统设置 → 配置前缀」（接口 `GET /dashboard/config/env-map`）列出所有配置档案字段：配置种类、页面字段名、对应环境变量名（`AI_MEMORY_*`）、当前值来源（配置档案 / 环境变量 / 代码默认）、当前值和兼容别名状态。页面上按种类、页面字段、环境变量、当前来源分别筛选。密钥、密码、令牌字段只显示是否已配置，不返回值。页面上字段名与 `data/secrets.sqlite` 里存的字段名都不带前缀；`AI_MEMORY_*` 只是环境变量命名约定，目前没有集中前缀开关，兼容别名层（`app/env_map.py` 的 `ENV_PREFIX` / `ALIAS_PREFIXES`）为后续换前缀预留，当前 `ALIAS_PREFIXES` 为空、页面显示「预留，未启用」。
