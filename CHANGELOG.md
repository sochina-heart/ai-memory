# 变更

## 未发布 — 2027-01-02

- 实现检索性能需求的 R2 远程重排连接复用（默认关闭）：新增运行时开关 `AI_MEMORY_RERANK_KEEPALIVE`，打开后远程重排改用带连接池的持久 `httpx.Client`，HTTP 错误、超时、传输失败及关闭连接场景仍回退原 RRF 顺序或自动重建连接；关闭开关恢复原 `urllib` 路径。用例见 `tests/test_rerank_remote.py`。
- R3 批量嵌入核对完成并补齐验收用例：确认 `memory_add`、文档摄取、后台整理与导入已走 `embed_many`，补充分批上限 32、索引保序、逐条等价、批次失败逐条回退及单条失败不返回部分向量测试，见 `tests/test_store.py`；无产品代码改动。
- 实现检索性能需求的 R1 重排缓存（默认关闭）：新增 `AI_MEMORY_RERANK_CACHE`、`AI_MEMORY_RERANK_CACHE_TTL`（默认 60 秒）、`AI_MEMORY_RERANK_CACHE_MAX`（默认 128 条），已接入运行时开关热重载与配置页；缓存只保存成功重排结果，键覆盖查询、候选 id/正文及顺序、`top_n` 和重排模型标识，失败/超时继续回退 RRF 且不写缓存，`local_rerank.status()["cache"]` 暴露命中、未命中、过期、跳过、淘汰、错误和失败回退计数。默认关闭时行为不变。用例见 `tests/test_local_rerank.py`。固定基线量化验收与 R2/R3 尚未开始。

## 未发布 — 2027-01-01

- 文档精简：删除已部署且行为已写入 usage / CLI / 运维文档与本节的需求文档 `docs/plans/2027-01-01-cli-mcp-self-update.md`、`docs/plans/2027-01-01-client-node-page.md`、`docs/plans/2027-01-01-scope-id-rename.md`，以及全部勾选完成的待测清单 `docs/testing/2027-01-01-pending-cli-self-update.md`、`docs/testing/2027-01-01-pending-client-node-page.md`；未完成项（`docs/testing/2027-01-01-pending-scope-id-rename.md` 与 `docs/testing/2027-01-01-pending-ftp-rest-resume.md`）保留。同步 [tests.md](docs/testing/tests.md) 与本节引用，收敛 CLI / 集成文档中重复的节点上报段落，把过时的「42 个工具」更正为实测 49 个。
- 作用域字段由 `user_id` 改名为 `scope_id`：Qdrant payload 与 `distill_queue`、`retrieval_gap`、`review_item`、`review_archive`、`dedupe_candidate`、`retention_rule` 六张 SQLite 表列名统一改名；读路径仍认旧 `user_id`，管理接口继续接受旧参数。正式库先备份后迁移，5916 个点只改字段名、值不变、不重嵌；回滚用当日手动 Qdrant 快照、状态归档和 `app.bak-20270101-201743`。未完成的改名用例仍见 `docs/testing/2027-01-01-pending-scope-id-rename.md`。
- 客户端节点管理只读页上线：新增「运行监控 → 节点管理」（`/nodes`）与 `GET /dashboard/client-nodes`，展示机器 ID、CLI 版本、服务端可下发版本、是否落后、最近上报时间与在线/过期状态；支持按机器 ID、是否落后、是否过期筛选，默认每页 10 条；超过 7 天未上报标为过期并保留记录；仅管理员令牌可访问。CLI 在已有 MCP 请求上附带 `X-AI-Memory-Node` 与 `X-AI-Memory-CLI-Version`，上报失败不影响原命令退出码和 hook 召回；`data/ai-memory.sqlite` 新增 `client_node` 表。用例见 `tests/test_client_nodes.py`、`tests/test_cli.py`、`tests/test_client_node_page.py`。2027-01-01 22:28 前后端部署到 NAS：备份 `app.bak-20270101-222832` / `cli.bak-20270101-222832/ai-memory.py` / `data.bak-20270101-222832` / `index.html.bak-20270101-222832` / `assets.bak-20270101-222832`，本地与远端上传文件哈希一致；`ai-memory-mcp.service` active（NRestarts 0），重启后新日志无 ERROR / Traceback，`client_node` 表已创建，未带令牌的 `/dashboard/client-nodes` 为 401、管理员令牌返回 200；前端产物 `index-CrmnCUga.js` + `index-Dx9-6joe.css`，8443 入口与新资源均返回 200。本机已 `install-cli --force` 更新 CLI 并上报成功。
- CLI 版本号递增约定补齐：`CLI_VERSION` 从 `2027.01.01.1` 升至 `2027.01.01.2`。任何修改 `cli/ai-memory.py` 内容的改动都必须递增该日期戳版本（`YYYY.MM.DD.N`，同一天多次改动递增末段），否则 `self-update` 会按同版本跳过更新、节点管理落后状态也会失准。说明见 [cli.md](docs/guides/cli.md)、[usage.md](docs/guides/usage.md) 与 [usage.en.md](docs/guides/usage.en.md)。2027-01-01 22:36 仅部署 `cli/ai-memory.py` 到 NAS：备份 `cli.bak-20270101-223650/ai-memory.py`，本地与远端哈希 `81b69b66…` 一致；重启后 `ai-memory-mcp.service` active（NRestarts 0）、新日志无 ERROR / Traceback；可下发版本变为 `2027.01.01.2`，本机 `self-update` 升至 `2027.01.01.2` 并上报成功，节点管理显示 `outdated=false`。
- 客户端 CLI 支持一次性安装与自更新：`ai-memory install-cli` 把脚本装到 `~/.ai-memory-hook/ai-memory.py`；`ai-memory self-update` 可手动立即更新，`--dry-run` 只查看，`--force` 用于本地改动或降级。非 hook 命令默认每 24 小时自动检查一次，git 工作区跳过自动更新。服务端新增只读工具 `memory_cli_bootstrap`，默认只返回版本和 SHA-256。后端部署同时上传 `cli/ai-memory.py`，NAS 不执行该文件。`install-cli` 不覆盖已有入口；正式客户端须让 `~/bin/ai-memory`（Windows 为 `~/bin/ai-memory.cmd`）和 PATH 入口执行安装副本，否则 hook 仍跑仓库启动器。说明见 [cli.md](docs/guides/cli.md)、[Linux 集成](docs/guides/client-integration-linux.md) 与 [Windows 集成](docs/guides/client-integration-windows.md)。用例见 `tests/test_cli_bootstrap.py`、`tests/test_cli.py`。2027-01-01 14:14 已部署到 NAS：备份 `app.bak-20270101-141415` / `cli.bak-20270101-141415/ai-memory.py` / `data.bak-20270101-141415`，本地与远端 `app/ai_memory_mcp.py`、`app/cli_bootstrap.py`、`cli/ai-memory.py` 哈希一致；`ai-memory-mcp.service` active（NRestarts 0），`memory_cli_bootstrap` 返回 `2027.01.01.1`，未带令牌的 `/dashboard/summary|dicts|backups` 为 401。
- 对象存储支持独立从副本：对象存储档案增加「从副本」角色，选中档案仍是唯一主目标，从副本数量通过页面档案增减；四类备份同时上传主从目标、双写校验和、列表并集与下载回退，任一目标失败即备份失败并保留本地副本。提交 `1c8a3bf`。
- 备份统一归档：四类备份默认每天 04:00、保留最近 5 份；Qdrant 快照压缩加密上传，状态与关键配置做 SQLite 一致性归档，Graphiti dump 经只读 SSH 拉取后流式加密上传；支持单一与统一恢复、迁移前备份门禁。运维说明见 [operations.md](docs/operations/operations.md)。
- 补齐备份统一归档与主从副本 pytest（共 63 个用例，落点见 [tests.md](docs/testing/tests.md)）。修复本地裁剪对自定义前缀不生效、状态归档遇到损坏 SQLite 抛出原始异常、技能草稿 SHA-1 指纹触发弱哈希扫描失败；测试临时目录 `.pytest-tmp` 已加入 `.gitignore`。提交 `2f29b8f`…`5301eec`。
- 13:38/13:39 前后端部署到 NAS 正式环境（备份统一归档、主从副本及前缀裁剪/SQLite 报错修复上线）：后端备份 `app.bak-20270101-133838` / `data.bak-20270101-133838`，本地与远端 `app/backup.py`、`app/skill_drafts.py` 哈希一致；`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups` 为 401。前端产物 `index-C6kWwl_Y.js` + `index-Dx9-6joe.css`，备份 `index.html.bak-20270101-133951` 与 `themes.bak-20270101-133951`，8443 入口与主题清单返回 200。
- 文档清理：删除已全部勾选的待生成清单 `docs/testing/2027-01-01-pending-backup-unified.md` 与已完成的需求文档 `docs/plans/2027-01-01-backup-default-storage.md`、`docs/plans/2027-01-01-backup-secondary-replica.md`，同步 [tests.md](docs/testing/tests.md)、[usage.md](docs/guides/usage.md) 与 [usage.en.md](docs/guides/usage.en.md)。另清理 NAS 上 `document` 外的旧备份与迁移残留文件（`/tmp/ai-memory-rename-*`、`/tmp/ai-memory-depfix-*`、`/tmp/backup-reorg*` 等）。
- 11:08 后端部署到 NAS 正式环境（主题卡任务 id 不再发给正式 Qdrant retrieve）：备份 `app.bak-20270101-110736` / `data.bak-20270101-110736`，本地与远端 `app/ai_memory_runtime.py` 哈希一致。`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups` 为 401。
- 文档清理：删除已全部勾选的待生成清单 `docs/testing/2026-12-29-pending-embed-cache-l1.md`、`docs/testing/2026-12-29-pending-skill-draft-access.md`、`docs/testing/2026-12-29-pending-skill-draft-list.md`、`docs/testing/2026-12-29-pending-skill-draft-merge.md`、`docs/testing/2026-12-30-pending-skill-draft-steps.md`、`docs/testing/2026-12-31-pending-memory-governance.md`，以及 R4 一次性现网替换留下的 `docs/testing/2026-12-31-pending-machine-id-env.md`。历史变更记录里的「待生成用例见」改为对应测试文件，治理需求关联文档改指向 [tests.md](docs/testing/tests.md)。R4 硬约束仍写在 [机器 ID 需求](docs/plans/2026-12-31-machine-id-env.md) 和 [operations.md](docs/operations/operations.md)。当前 `docs/testing/` 无待生成清单。
- 文档清理：删除已完成的待生成清单 `docs/testing/2027-01-01-pending-topic-card-retrieve.md`，以及已落地且行为已写入 usage / CLI / 运维文档的需求说明 `docs/plans/skill-draft-merge.md`、`docs/plans/skill-draft-steps.md`、`docs/plans/2026-12-31-outbox-scheduled-retry.md`。同步 [remaining.md](docs/plans/remaining.md)、[performance.md](docs/design/performance.md)、[open-questions.md](docs/design/open-questions.md)，并更新仍未收尾的治理需求、质量清单和 hook 排查记录。
- 补齐查询向量缓存本机 LRU、技能草稿入选/列表/合并/步骤、机器 ID 环境变量与记忆治理的 pytest。落点见 [tests.md](docs/testing/tests.md)。R4 现网存量替换没有仓库脚本，不补 pytest。

## 未发布 — 2026-12-31

- 主题卡队列任务 id（如 `topic_card:fact`）不再发给正式环境的 Qdrant `retrieve`。这类 id 不是 UUID，原先每次入队都会打 `point retrieve failed for topic_card:*` 和 400 堆栈；卡片仍按原路径写入。测试用的内存库仍可按这类 id 取点。用例见 `tests/test_review_gone_points.py`、`tests/test_topic_card.py`。
- `memory_update` 重写正文且不再需要指针时，删除陈旧的 `pointer_missing`。只改类别、标签、保护或到期日不动该标记。旧脏标记等到该条下次改正文时清除。`memory_health_report` 保留原 `counts` / `items`，并新增 `active_counts` 与 `history_counts`；`cold` / `expired` 仍留在 `counts`。
- 评测题面增加 `affected` / `remap` / `validate` / `rollback`：默认 dry-run，写入前带时间戳备份并原子替换，问句和弃答集不动。`scripts/scope-govern.py` 默认只盘点 `workdir` / `demo` / `soft`，确认后才按映射改 scope。审核批量补 dry-run；冲突建议增加 `decide-batch` 与 `scripts/conflict-batch.py`，未确认不改记忆。失效侧仍是评测 gold 时拒绝 supersede / stale。
- 2026-12-31 23:09 在本机经现网 MCP 对集合 `ai-memory-v5`（4966 点）做检索测量：同一问句 warmup 后 3 次 `memory_search` 的客户端 `elapsed_ms` 为 435.5 / 1129.2 / 374.7，p50 435.5 ms。MCP 不返回 `timing` 分段，写入测量会写入共用库，因此未改现网默认检索或写入行为。
- 23:33 前后端部署到 NAS 正式环境（记忆治理：`pointer_missing` 清除、健康报告分列、评测题面同步、scope/冲突 dry-run 脚本）：后端备份 `app.bak-20261231-233319` / `data.bak-20261231-233319`，脚本备份 `scripts.bak-20261231-233319`；本地与远端 `app/health_report.py`、`app/ai_memory_write.py`、`app/eval_gold.py`、`app/scope_govern.py`、`app/conflict_review.py`、`app/review_api.py`、`app/dashboard.py` 以及 `scripts/eval-recall.py`、`scripts/scope-govern.py`、`scripts/conflict-batch.py` 哈希一致。`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups` 为 401。`memory_health_report(refresh=true)` 已返回 `active_counts` / `history_counts`：`counts.global_without_project=504`，`active_counts=371`，`history_counts=133`。前端产物 `index-D5pGByQE.js` + `index-Dx9-6joe.css`，备份 `index.html.bak-20261231-233429` 与 `themes.bak-20261231-233429`，8443 入口 HTTP 200。当时机器 ID 存量迁移尚未执行。
- 2027-01-01 00:18 经 OpsMaxx 在 NAS 对集合 `ai-memory-v5` 做机器 ID 存量替换：先建快照 `ai-memory-v5-1681968102773400-2026-12-31-16-16-43-6.snapshot`（旧快照保留），再把剩余 82 条 `host:ws-win32-wrathfist` 换成 `host:win-48c05f86-7475-4d82-bbca-838a6c44728b`。只改 payload `source`。替换后 5113 点不变，映射内旧标签为 0，`srv-nas-zos` 仍 1 条。`ai-memory-mcp.service` 与 `qdrant.service` 均为 active。
- 客户端支持用 `AI_MEMORY_HOST_TAG` 指定稳定机器 ID（`win|linux|wsl|vm-win|vm-linux` + 标准小写 UUID）。非法值回落自动推断，并在 stderr、`hook.log` 和 `doctor` 的 `host` 行提示。未设置时仍按发行版和主机名推断。`ai-memory add` 会在 `source` 缺少 `host:` 时补上当前机器 ID。设置方法见 Linux / Windows 集成文档。用例见 `tests/test_cli.py`。R4 现网存量替换没有仓库脚本，不补 pytest。
- 新增 `scripts/ensure-host-tag.sh` 与 `scripts/ensure-host-tag.ps1`：已有合法机器 ID 就复用，没有则按已确认映射取值或生成新 UUID，并写入用户环境变量和 `~/.ai-memory-hook/host-id`。`.sh` 只用于 Linux / WSL，原生 Windows 用 `.ps1`。客户端在环境变量缺失时读取该文件。
- `UserPromptSubmit` 因重复提问或检索失败早退时会重放 outbox；检索失败后若剩余预算不够一次抽取，补发时间补到该事件客户端超时上限。新增 `ai-memory outbox-flush`，供手动或自行挂定时任务排空本机队列；空队列立即返回，失败仍退出 0。Linux 新电脑用 `scripts/install-outbox-flush-cron.sh` 挂当前用户 crontab，用 `scripts/check-outbox-flush-schedule.sh` 检查是否已挂上。步骤见 [Linux 集成方案](docs/guides/client-integration-linux.md)。用例见 `tests/test_cli.py`。
- Stop / PreCompact 按 transcript 尾部摘要去重：同一 session 尾部没变才跳过，尾部变了再交给 `memory_absorb`。成功日志和 `ai-memory archive` 输出补上 `queued=`，响应里有 `reason` 时一并写出。CodeBuddy 默认注册 `PreCompact`，Codex 默认注册 `UserPromptSubmit`。用例见 `tests/test_cli.py`、`tests/test_precompact.py`。

## 未发布 — 2026-12-30

- 技能草稿只收正文带有可执行步骤的 workflow。一句约定、坑点和偏好即使检索次数达到门槛也不写草稿；重新生成会去掉这类未确认旧文件。已确认草稿仍不覆盖。用例见 `tests/test_skill_drafts.py`。
- 11:24 后端部署到 NAS 正式环境（技能草稿只收有步骤的流程）：备份 `app.bak-20261230-112405` / `data.bak-20261230-112405`，本地与远端 `app/policy.py`、`app/skill_drafts.py` 哈希一致，`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups|skill-drafts` 为 401。部署后重新生成：30 份草稿；「改文件用临时文件 + os.replace 原子替换。」已去掉。

## 未发布 — 2026-12-29

- 技能草稿改为同一项目里内容接近的 workflow 合成一份：向量余弦都不低于 0.75 才并入同一组，跨项目不合并。没有向量时仍按单条写出。已确认草稿里的来源不再进入新草稿；未确认的旧单条文件在重新生成后清掉。列表「来源」在多条时显示条数，详情列出全部来源 id。用例见 `tests/test_skill_drafts.py`。
- 审核页「技能草稿」改为列表：摘要、确认状态、来源 id 和「查看」。`GET /dashboard/skill-drafts` 列出 `data/skill-drafts/` 里的草稿，`GET /dashboard/skill-drafts/<id>` 返回正文。`memory_skill_drafts` 仍只返回 id。用例见 `tests/test_skill_drafts.py`。
- 22:10 前后端部署到 NAS 正式环境（技能草稿列表、详情，以及同一项目里内容接近的 workflow 合成一份）：后端备份 `app.bak-20261229-221034` / `data.bak-20261229-221034`，本地与远端 `app/skill_drafts.py`、`app/dashboard.py` 哈希一致，`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups|skill-drafts` 为 401。前端产物 `index-CWoyrvzm.js` + `index-Dx9-6joe.css`，备份 `index.html.bak-20261229-221156` 与 `themes.bak-20261229-221156`，8443 入口 HTTP 200。部署后重新生成：78 份草稿，其中 11 份合并，最大一组 4 条来源。
- 技能草稿候选改为：失败次数为 0，且成功次数或检索次数达到 `AI_MEMORY_SKILL_DRAFT_MIN`（默认 3）。原先只看成功次数，而成功次数几乎只在 `memory_feedback(useful)` 时加 1，现网 workflow 最高只到 1，生成结果一直是 0。检索命中会累加 `access_count`，用它识别反复被搜到的流程。用例见 `tests/test_skill_drafts.py`。
- 18:46 后端部署到 NAS 正式环境（技能草稿按成功次数或检索次数入选）：备份 `app.bak-20261229-184632` / `data.bak-20261229-184632`，本地与远端 `app/policy.py`、`app/secret_store.py` 哈希一致，`ai-memory-mcp.service` active（NRestarts 0），重启后日志无 ERROR / Traceback，未带令牌的 `/dashboard/summary|dicts|backups` 为 401。现网集合 `ai-memory-v5` 4257 点。
- 查询向量缓存在 Redis / Garnet / SQLite 前加本机 LRU：命中留在进程内，未命中才向持久层回填；Redis / Garnet 写入先落本机再异步写穿。`memory_health.embed_cache` 仍报所选后端名。缓存套接字超时从 30 秒收到 1 秒，整理队列的 Redis 超时仍是 30 秒。2026-12-29 14:10 已部署到 NAS 正式环境：后端备份 `app.bak-20261229-141019` / `data.bak-20261229-141019`，本地与远端 `app/embed_cache.py`、`app/ai_memory_background.py` 哈希一致，`ai-memory-mcp.service` active（NRestarts 0），启动日志无 ERROR / Traceback，`memory_health.embed_cache=garnet`。用例见 `tests/test_embed_cache.py`。
- 文档去掉过时口径：[performance.md](docs/design/performance.md) 与 [remaining.md](docs/plans/remaining.md) 的现网点数据改为 2026-12-29 18:48 health 的 4257；延迟数字仍用 12-27 19:40 到 12-29 12:21 窗口；检索 `timing` 行补上 `rerank_ms` / `inject_ms` / `rewrite_ms`；`.env.example` 的正式集合名改为 `ai-memory-v5`。

## 未发布 — 2026-12-26

- `memory_get` 支持 UUID 短前缀解析：正文交叉引用常写 8 位短 id（如 `06a18bae`），此前直接发给 Qdrant 触发 400 堆栈并返回 not found。现在完整 UUID / 整数 id 走原路径；十六进制短前缀经 `app/ai_memory_runtime.py` 的 `resolve_id_prefix` 扫集合做唯一性解析，唯一命中返回完整 id，命中多条报 `ambiguous` 并附 `candidates`，无命中报 `memory not found`，非法 id 不再发给 Qdrant。无新增开关，默认生效。用例见 `tests/test_memory_get_prefix.py`。2026-12-26 12:17 已部署到 NAS 正式环境：后端备份 `app.bak-20261226-121641` / `data.bak-20261226-121641`，本地与远端 `app/` 逐文件哈希一致，`ai-memory-mcp.service` active（NRestarts 0），启动日志无 Traceback，Qdrant `ai-memory-v5` green；经 CLI 实测短前缀 `06a18bae` 解析为完整 id 返回，未知前缀干净返回 not found、不再打堆栈。
- 管理界面文案与布局收敛：删除各页面顶部与区块内的冗余说明（维护规则、确认方式、诊断页头提示、空状态长句等），字段说明与「可留空」提示改放到输入框占位符；修正合并标签页外层页签容器继承底部内边距导致的标签下方大空白，统一独立页面顶部留白与首块上边距；「数据维护 → 备份与恢复」四张操作卡改为等高紧凑布局并把上次成功备份并入备份卡，「知识图谱」页重做工具栏、画布标题状态、空状态与节点详情浮层，实体别名与合并面板移到画布下方并默认收起。
- 七套主题适配补齐：模型配置默认行与选中行操作列的背景改为主题语义变量（修复暗夜主题白块）；类型徽章的 kind / embedding / rerank、清除按钮悬停、搜索图标、弹窗关闭按钮、分页禁用态、侧栏展开按钮等写死的浅色全部改为变量；加深或提亮七套主题的次要文字色，调深暗夜霓虹的成功 / 警告按钮底色，保证时间、状态与辅助标签对比度一致。已逐页复查全部页面标签、弹窗、下拉与项目选择层在 7 套主题下的显示。
- 00:01 前端部署到 NAS 正式环境（本轮界面与主题调整上线，无后端改动）：构建产物 index-qHIsQhIT.js + index-CbA-w5Eq.css，远端旧版备份 index.html.bak-20261226-000133，8443 入口 HTTP 200，/dashboard/summary 未带令牌返回 401 属正常。
- 管理界面支持自定义主题：七套默认主题变量从 `web/src/styles.css` 迁到 `web/themes/<id>.css`，由 `web/themes/index.json` 清单索引并按需加载；新增 `web/src/theme.ts` 在首屏预加载已保存主题、校验清单，文件缺失或加载失败回退默认 `aurora`，主题选择器自动列出清单里的自定义主题。`web/themes/README.md` 给出目录约定、变量分组与新增步骤。Vite 开发服务器直接提供 `/themes/`，普通构建复制到 `dist/themes`，`scripts/deploy-frontend.sh` 上传主题文件、备份远端 `themes/` 并在跳过 public 复制时直接取 `web/public/favicon.svg`。
- 00:12 前端部署到 NAS 正式环境（自定义主题机制上线，无后端改动）：主题清单与七套默认主题 CSS 上传到远端 `themes/`，备份 `index.html.bak-20261226-001248` 与 `themes.bak-20261226-001248`；构建产物 `index-CRvAbVHM.js` + `index-Dx9-6joe.css`，8443 入口、`/themes/index.json` 与各主题 CSS 均返回 200，`/dashboard/summary` 未带令牌返回 401 属正常。
- 冲突低分建议归档与跳过已决对：巡检跳过已接受 / 已忽略及一侧已失效的建议对，新增 `AI_MEMORY_CONFLICT_ARCHIVE_LOW`（默认关）/ `_SCORE`（0.8）/ `_LAYER_SCORE`（0.5）开关与两道门槛，诊断页显示当轮归档数；2026-12-26 11:42 已部署到 NAS，低分自动归档开关仍关。用例见 `tests/test_conflict_review.py`、`tests/test_runtime_switches.py`、`tests/test_schedules_api.py`。
- Graphiti 图库定时备份：`scripts/graphiti-backup.service` 与 `scripts/graphiti-backup.timer` 已在 VPS 启用，每日 03:20 运行 `/opt/backup-graphiti.sh backup`；2026-12-26 当前库归档 `/opt/graphiti-backups/20261226-110443/neo4j.dump`（157149700 字节），同日演练读到 6710 节点 / 12669 关系，与线上一致，详见 [operations.md](docs/operations/operations.md)。
- 补齐 2026-12-25 两份待生成清单的全部测试用例（分权限令牌窗口契约与管理接口权限、配置前缀页四项筛选），新增 `tests/test_scoped_token_page.py`、`tests/test_env_map_filters.py`，删除已完成清单并同步 [tests.md](docs/testing/tests.md)。
- 文档集中清理：删除已完成且过时的四份需求 / 计划文档（`new-features.md`、`ai-requirements.md`、`ai-dev-plan.md`、`ai-automation-requirements.md`），把仍有效的「不做 / 暂不排期」结论收拢到 [remaining.md](docs/plans/remaining.md) 并更新为 2026-12-26 现网口径；清理 [eval-history.md](docs/testing/eval-history.md) 的空 LongMemEval 表、合并 [tests.md](docs/testing/tests.md) 的重复用例落点；修正三份客户端集成 / CLI 文档中的 MCP 工具数与 schema 大小（42 个、约 39 KB / ≈10k tokens）；同步中英文 README、usage、operations 与性能记录。

## 未发布 — 2026-12-25

- 项目标识支持 SVN 地址（`svn://`、`svn+ssh://`）：服务端按 `host[:port]/path` 归一化并保留端口，与旧 SVN 派生路径 scope 同哈希；hook 在 git remote 取不到时读取 `.svn/wc.db` 的 `REPOSITORY.root` 作为项目地址，仍取不到才回落目录名 slug。用例见 `tests/test_policy.py`、`tests/test_cli.py`。
- 补齐 2026-12-24 两份待生成清单的全部测试用例（Graphiti 备份 conf 键与演练库拷贝、审核 LLM 复核、四类分类自动应用、AI 决策汇总），删除已完成清单并同步 [tests.md](docs/testing/tests.md)；`tests/test_backup_graphiti_script.py`、`tests/test_review_triage_job.py` 等同步修复旧断言。
- 新增定时任务「技能草稿」（`AI_MEMORY_SKILL_DRAFT` 默认关闭，间隔 `AI_MEMORY_SKILL_DRAFT_INTERVAL` 默认 86400 秒）：维护 tick 调用现有 `memory_skill_drafts`，只写 `data/skill-drafts/` 下未确认 Markdown；已确认文件不覆盖，不写回记忆库，也不发布成技能。开关和间隔在「系统设置 → 定时任务」与运行时开关「定时任务」分组，保存后热生效。审核页「生成草稿」和 MCP 仍可立即运行。
- 客户端 CLI 健壮性改进：项目层 core 查询失败时降级保留 global 注入；`Client` 增加总 deadline，hook 在整次调用预算内发请求并读响应；连接超时/4xx 错误提示更明确，`call --args` 非法 JSON 或缺失 `@文件` 返回用法错误（退出码 2）；cache/state 写入改为同目录临时文件 + `os.replace` 原子替换。
- 客户端接入补齐 Cursor 与 Qoder：`CLIENTS` 注册表新增 Cursor（扁平 `hooks.json`、camelCase 事件键、`additional_context` 输出、`workspace_roots` cwd 解析）和 Qoder（`~/.qoder/settings.json`）；`doctor` 增加 wrapper 可执行权限检查与真实 `SessionStart` 探针；补齐 `cli/{linux,windows}/hooks/` 的 grok/cursor/qoder 模板并同步中英文集成文档。用例见 `tests/test_cli.py`。
- 12:54 前后端整包部署到 NAS 正式环境（技能草稿定时任务、SVN 项目标识与补齐测试随之上线）：后端备份 `app.bak-20261225-125438` / `data.bak-20261225-125438`，`ai-memory-mcp.service` active，/dashboard/summary 等接口返回 401（未带令牌）；前端产物 `index-uk3Tw4ie.js` + `index-DFw1kwMX.css`，备份 `index.html.bak-20261225-125542`，8443 入口 HTTP 200。
- 仪表盘界面整理：应用配置页把「分权限令牌」并入配置种类表，通过「查看」打开签发 / 轮换 / 撤销窗口；配置前缀页改为按种类、页面字段、环境变量、当前来源四项分别筛选；记忆列表新增正文关键字搜索（`GET /dashboard/memories` 与 `memory_list` 支持 `keyword`，分页前子串过滤）；记忆详情在记忆列表页改为弹窗，各筛选输入框补一键清除按钮。对应用例已补齐，落点见 [tests.md](docs/testing/tests.md)。
- 23:17 前后端整包部署到 NAS 正式环境（分权限令牌窗口、配置前缀四项筛选、记忆列表正文搜索与界面调整上线）：后端备份 `app.bak-20261225-231710` / `data.bak-20261225-231710`，`ai-memory-mcp.service` active，/dashboard/summary 等接口返回 401（未带令牌）；前端产物 `index-TOO8cTYY.js` + `index-BjQEN7Cb.css`，备份 `index.html.bak-20261225-231807`，8443 入口 HTTP 200。

## 未发布 — 2026-12-24

- 定时结果 AI 自动化四项能力开发并部署到 NAS（均默认关闭、可审计可回滚，行为见 [usage.md](docs/guides/usage.md) 与 [operations.md](docs/operations/operations.md)）：
  - 审核队列语义疑难项 LLM 复核与置信度打分：`app/triage_llm.py`，规则先分桶，仅 `hold` 与非安全工具低置信 `suggest` 批量送模型；新增 `AI_MEMORY_TRIAGE_LLM_REVIEW` / `TRIAGE_LLM_LIMIT` / `TRIAGE_LLM_BATCH` / `TRIAGE_LLM_TIMEOUT_MS`，模型失败、超时或解析失败回退规则结论，自动接受 / 驳回写 `triage_llm_accepted` / `triage_llm_rejected` 审计。
  - 建议自动应用扩展：`app/auto_apply.py` 共享入口，新增总开关 `AI_MEMORY_ADVISORY_AUTO_APPLY` 与 `cross_scope` / `dedupe_review` / `conflict_review` / `entity_align` 四类独立开关及门槛，核心槽 / 受保护 / 私密记忆受护栏保护，失败保持 pending；实体对齐 `review` 行补 `alias_name` / `canonical_name` 与相似度分数，冲突建议支持 `decision=revoked` 撤回失效。
  - 统一「AI 决策汇总」定时任务：`app/ai_decision.py`，汇总审核分类、标签、实体对齐、跨项目、近重预审与冲突建议的最新结果；只有低影响、达 `AI_MEMORY_AI_DECISION_CONFIDENCE`、未决定且非受保护项才自动处理，高影响项只进只读清单；`GET/POST /dashboard/ai-decision`，页面「智能诊断 → AI 决策汇总」只读展示来源、动作、影响、置信度和理由。
  - 定时报告改滚动归档 `app/report_archive.py`（append-only JSONL + `latest.json`，保留历史并支持存量迁移）。
- `app/secret_store.py` / `app/migrate_secrets.py` 扩展密钥档案与迁移；`GET /dashboard/schedules` 含 `ai_decision` 与新的自动分类 / 自动应用字段，`schedule_plan.PRIORITY` 在 `cross_scope` 后插入 `ai_decision`，运行时开关「审核队列」支持保存并热生效。
- 22:28 前后端整包部署到 NAS 正式环境（第 1–4 项 AI 自动化能力随之上线，默认关闭）：后端备份 `app.bak-20261224-222814` / `data.bak-20261224-222814`，`ai-memory-mcp.service` active，Qdrant `ai-memory-v5` 就绪；前端产物 `index-yQ4_VoY2.js` + `index-DFw1kwMX.css`，备份 `index.html.bak-20261224-222910`，8443 入口 200，本地与远端 `app/` 文件哈希逐一比对一致。
- 22:44 在 NAS 正式环境开启四项 AI 自动化能力的全部开关并通过配置接口热生效（`restart_required=false`）：`triage_llm_review`、`advisory_auto_apply`（原已开）、`auto_apply_cross_scope` / `dedupe` / `conflict` / `entity_review`、`ai_decision`；`ai_decision` 按间隔 86400 秒与错峰 +1 小时 50 分钟排入次日凌晨。代码默认仍关闭，文档同步标注现网状态与回滚方式。
- 文档清理：以 2026-12-24 部署与开启状态为准更新计划文档的状态与排期描述，清理已关闭的审计结论、过期评测基线说明与 README 中英双语的智能诊断页清单；新增两份待生成用例清单，并同步 [tests.md](docs/testing/tests.md) 的落点。

## 未发布 — 2026-12-23

- 定时任务错峰改为约 10 分钟一档，错峰偏移从 web 配置读取并热生效：`app/schedule_plan.py` 不再硬编码偏移表，按优先级序号 × 运行时开关 `AI_MEMORY_STAGGER_MINUTES`（默认 10 分钟，范围 0–1440，定时任务页顶部与运行时配置均可改，保存后 reload 立即生效）计算；`GET /dashboard/schedules` 返回 `stagger.value` / `stagger.field`，`POST /dashboard/schedules` 支持 `key=stagger`，分钟级冲突按同一步长顺延；`_duration` 对非整小时改为「X 小时 Y 分钟」显示。日终总结与每日备份仍按固定钟点。
- 23:21 前后端整包部署到 NAS 正式环境（含定时任务动态错峰间隔与第 1–6 项 AI 能力）：后端备份 `app.bak-20261223-232014` / `data.bak-20261223-232014`，`ai-memory-mcp.service` active（NRestarts 0）；前端产物 `index-LXmgbeou.js` + `index-DbjgNv-9.css`，备份 `index.html.bak-20261223-232113`；8443 入口 200，`/dashboard/schedules` 返回 `stagger.value=10` 且 `backfill` / `health_check` 等已按 10 分钟步长显示错峰。
- 21:51 前后端整包部署到 NAS 正式环境（默认关闭的新能力同步上线）：后端备份 `app.bak-20261223-215100` / `data.bak-20261223-215100`，前端产物 `index-Da3RzjQw.js` + `index-nPjfVcsH.css`，线上新接口与入口验证通过。
- 文档清理：修正运维文档中无效环境变量 `AI_MEMORY_TLS_CA`、过时的 MCP 工具数与 schema 大小（40 个、约 44 KB / ≈11k tokens）、以及计划文档中第 6–8 项「未部署」状态；Linux 集成方案改为推荐导出服务端签发 CA 到 `~/.ai-memory-hook/ai-memory-ca.crt` 并保留 `pin_sha256` 双保险，避免只靠叶证书指纹。
- 新增「系统设置 → 配置前缀」页与 `GET /dashboard/config/env-map` 接口：列出所有页面配置字段、对应 `AI_MEMORY_*` 环境变量、当前来源（配置档案 / 环境变量 / 代码默认）、当前值和预留的兼容别名状态；密钥类字段只显示是否已配置，不返回值。兼容别名层（`app/env_map.py` 的 `ENV_PREFIX` / `ALIAS_PREFIXES`）为后续改前缀预留，当前默认空。用例见 `tests/test_env_map.py`。
- 新增 PII 脱敏开关与隐私建议：`AI_MEMORY_PII_REDACT`（默认关闭，热生效）在凭证脱敏外追加邮箱 / 手机号 / 证件号规则与可选模型 PII 标签，沿用 `[REDACTED:种类]` 与 `secret_ref`；新增定时任务「隐私建议」（`AI_MEMORY_PII_SUGGEST` 默认关闭，间隔 / 每轮上限可配）正则扫描项目记忆命中后只写审核队列 `tool=pii` 待审行，报告落 `data/pii-suggest/`（不含正文与命中值），接口 `GET/POST /dashboard/pii-suggest`；审核页来源新增「隐私建议」，采纳在写锁内标 `sensitivity=private`（缺到期日补 90 天）并记 `pii_private_accepted` 审计，驳回记 `pii_private_rejected`，`tool=pii` 行不触发审核门禁。用例见 `tests/test_pii.py`。
- 新增定时任务「实体对齐建议」（`AI_MEMORY_ENTITY_ALIGN` 默认关闭，间隔 `AI_MEMORY_ENTITY_ALIGN_INTERVAL`、每轮上限 `AI_MEMORY_ENTITY_ALIGN_LIMIT`）：读 Graphiti 实体名做廉价筛选，再由对话模型给出同义 / 缩写 / 别名候选对与理由，只写建议不改图；图谱页实体管理面板新增「AI 对齐建议」，采纳只写 `entity_alias`、可撤回，确认 / 忽略 / 撤回记入新增的 `entity_audit` 表；接口 `GET/POST /dashboard/entity-align`、`POST /dashboard/entity-align/decide`。用例见 `tests/test_entity_align.py`。
- 新增定时任务「标签与类别建议」（`AI_MEMORY_TAG_SUGGEST` 默认关闭，间隔 `AI_MEMORY_TAG_SUGGEST_INTERVAL`、每轮上限 `AI_MEMORY_TAG_SUGGEST_LIMIT`）：后台对未打标签的可见记忆生成标签建议与明显错判分类的纠正，只写建议不改记忆；累计建议落 `data/tag-suggest/`，仪表盘新增「智能诊断 → 标签建议」页（`GET/POST /dashboard/tag-suggest`、`POST /dashboard/tag-suggest/decide`），可采纳 / 忽略 / 撤回，采纳与撤回走写锁并记 `memory_audit`。用例见 `tests/test_tag_suggest.py`。
- 管理界面新增主题切换：深空极光（默认）、苹果清透、海洋蓝调、翡翠轻商务、护眼豆沙绿、GitHub 浅色、暗夜霓虹共 7 套，导航壳 / 工作区 / 光晕统一走 CSS 变量，切换写 `html[data-theme]`，选择持久化到 `localStorage` 的 `ai-memory.theme`。入口在导航栏的主题选择器（顶栏布局在顶栏右侧，侧栏布局在侧栏底部）。
- `scripts/deploy-frontend.sh` 与 `scripts/deploy-backend.sh` 均新增可选 `SSH_CONFIG`，传给 ssh/scp 的 `-F`（如 `SSH_CONFIG=/dev/null` 可绕过本机异常的系统 ssh_config）；同步更新中英文 README 与运维文档。
- 管理界面视觉收敛：7 套主题改为完整语义变量体系（底色 / 文字 / 强调 / 状态 / 导航壳 / 圆角 / 阴影），每套主题独立配色与质感；标题区改为纯色标题 + 记忆卡片徽记 + 主题色分隔线，指标卡与卡片去掉彩色渐变顶条和粉彩底，改为平底与语义细线；按钮、标签、提示条、表格、表单、分页、弹窗与滚动条全部随主题变量切换。
- 校准按钮与筛选控件尺寸：自绘下拉跟随主题圆角与 36px 控件高度，筛选条内下拉与日期框按同级宽度对齐；按钮增加最小宽度，检索页第一行网格重排（刷新不再挤成窄条）；标签多时单行横向滚动，分段控件选中态在暗夜主题下改用对比色文字。
- 前端重新部署到 NAS 正式环境（8443 nginx 的 `ai-memory-web`，产物 `index-D0nWSD35.js` + `index-Bb4KNDnf.css`，备份 `index.html.bak-20261223-161451`），入口 HTTP 200；同步中英文 README 与运维文档。
- 补齐英文版 `docs/guides/usage.en.md` 与 `docs/operations/operations.en.md`（与中文版逐节对应、互相链接），`README.en.md` 的正文引用与文档索引优先指向英文版并保留中文版入口。
- 文档与测试同步收尾：六项新 AI 能力的用例全部生成并仅跑对应功能测试通过；删除 `docs/testing/` 下 9 份已完成的待生成清单，`pending-tests.md` 改为 `tests.md`（保留跑法、数据标记与假对象约定并更新用例落点）；计划文档去掉已完成排期与待生成清单引用，状态随 23:08 / 23:21 两次部署更新为「已开发并部署」；中英文 README 链接同步指向 `docs/testing/tests.md`。
- 修复 `app/dashboard.py` 的 `methods_for` 漏登记四项新诊断接口（`/dashboard/fact-audit`、`/dashboard/tuning-suggest`、`/dashboard/gap-questions`、`/dashboard/cross-scope` 及 `/dashboard/cross-scope/decide`），此前 HTTP 层在 CORS 方法表处直接返回 404；对应用例补上 `methods_for` 断言。
- 23:07 前后端整包部署到 NAS 正式环境（六项新 AI 能力随之上线，默认关闭，web 页面可热加载开关）：后端备份 `app.bak-20261223-230621` / `data.bak-20261223-230621`，`ai-memory-mcp.service` active（NRestarts 0），Qdrant / garnet / nats / MCP transport 全部就绪；前端产物 `index-HgLkyax1.js` + `index-CMj0_eX7.css`，备份 `index.html.bak-20261223-230738`，8443 入口 200，新诊断接口经 8443 与 8765 均返回 401（路由存在、鉴权生效）。

## 未发布 — 2026-12-22

- 管理界面重做：深色玻璃导航 + 浅色工作区，导航支持左侧、顶部、左侧+顶部三种布局，选择写入 `localStorage`；顶部布局的模块改为悬停/点击展开的垂直下拉，登录入口移到侧栏底部（顶部布局时在顶栏右侧）。
- 全站页面增加标题区与统一视觉：渐变标题、指标卡、胶囊标签页、卡片/表格/筛选面板和空状态统一圆角与阴影；智能诊断、记忆管理、检索、维护和配置页全部同步。
- 记录列表改为单行展示，超长内容省略并提供「查看」详情；智能诊断新增诊断明细 tab，答案评测与诊断条目分开；模型配置表重新分配列宽，修复维度、类型等短值被挤成省略号的问题。
- 时间显示统一为 `YYYY-MM-DD HH:mm`，兼容后端的 `2026-12-22 00:07:43` 与 ISO `2026-12-22T00:07:43+08:00`，清除界面上的 `T` 和斜杠日期。
- 按钮体系改为 Element 风格：实色主按钮、白底描边默认按钮、语义色成功/警告/危险，表格行内使用浅色描边；统一 36px / 30px 高度、8px / 7px 圆角和焦点态。
- 同步 README 中英双语的导航、登录位置、页面结构与前端发布说明。

## 未发布 — 2026-12-21

- 修复答案级评测引用解析：`citations` 接受模型返回的 1-based 序号 / `[n]` 并映射回命中 id，提示词明确要求写 `id=` 后的字符串；新增对应单测。
- 重排成功后只调整 RRF 前 `AI_MEMORY_ONNX_RERANK_TOP_N` 条，其余候选保留原 RRF 顺序继续进入 MMR 池；`TOP_N < limit` 时仍能补足请求条数。
- 冲突建议支持浏览归档报告（`GET /dashboard/conflict-review?report=<归档文件名>`），归档建议可按 `suggestion_id` 决策；已确认的 `supersede` / `stale` 可 `decision=revoked` 撤回，恢复失效侧字段、保留侧 `supersedes` 与 BM25 缓存，并记 `conflict_revoke` 审计。
- 查询改写评测与产品路径对齐：只在首次空页、`note=no_relevant_match` 或缺口阈值命中时改写，改写检索为空/失败/超时回退原查询；`multi` 按 RRF 融合并截断。报告 `meta` 记录 `query_rewrite`、`query_rewrite_mode`、`onnx_rerank`、`rerank_provider`，召回与答案级评测也记录这四个检索开关；查询改写定时题数默认改为 200，满题时跑完全部弃答题。
- 新增评测回归门禁 `app/eval_regression.py`：`eval_recall` / `eval_answer` / `rewrite_eval` / `brief_eval` 完成后与上一份报告或 `data/eval-guard/baselines.json` 对比，阈值可由 `AI_MEMORY_EVAL_GUARD_*` 调整；超阈值写 `data/eval-guard/latest.json`、健康报告 `eval_guard`，触发 `eval_regression` 告警和 `ai_memory_eval_regressions_total{eval}` 指标。
- 评测回归门禁增加配置可比性判断：`eval_recall` / `eval_answer` / `rewrite_eval` 比较前校验四个检索开关，任一侧缺失或不同时跳过比较（`compared=false`、`skip_reason=config_missing|config_mismatch`）且不告警，健康报告 `eval_guard` 带 `compatible` / `skip_reason`。
- 统一后台 LLM 调用观测 `app/llm_observe.py`：按 task 记录 `ok` / `empty` / `error` / `timeout`、耗时、token（`OpenAICompatLLM.generate_with_usage`）与回退，`/metrics` 增 `ai_memory_llm_*`，`memory_health` 增 `llm`；`ai_diagnostics.chat` 与后台直调补齐任务名。
- 新增仓库内 Semgrep 规则 `.semgrep/rules.yml`（SSRF `urlopen`、动态 SQL、弱哈希）并在 CI 的 Ruff format 与 Pytest 之间运行。
- 新增定时任务「注入评测」（`AI_MEMORY_INJECTION_EVAL` / `AI_MEMORY_INJECTION_EVAL_INTERVAL`）和「智能诊断 → 注入评测」的立即运行按钮，读写同一份 `data/injection/` 报告；`GET/POST /dashboard/injection-eval`。
- 缺口聚类新增 `AI_MEMORY_GAP_CLUSTER_DRAFT`（默认关闭）与 `POST /dashboard/gap-clusters/draft|revoke`：人工把簇建议转为 `source=gap_cluster` 的暂存候选记忆并进入审核队列，采纳前不进默认检索/brief，撤回删除暂存点并记审计。
- 补齐上述能力及相关回归的测试用例，并清理 `docs/testing/` 已完成待生成清单（当前无待生成项）。

## 未发布 — 2026-12-20

- 修复答案级评测执行记录里的「未命中」统计：按 `queries - retrieved` 计算并写入 `stats.retrieval_misses`。
- 定时任务按优先级错峰：新增 `app/schedule_plan.py`，间隔类任务在配置间隔外叠加固定错峰；定时任务页 `next_at` 按优先级做分钟级去重，`cadence` 标「错峰 +N 分钟」，到期判断、维护 tick 与页面共用同一偏移；日终总结和每日备份仍按固定钟点。
- 审核页「可合并」新增「AI 预审」：调用当前对话模型对存量近重候选逐对给出合并 / 忽略 / 需人工建议和理由，只写 `data/dedupe/` 报告与页面展示；核心槽和受保护记忆不会被建议失效，仍需人工确认，不自动合并、不物理删除。
- `POST /dashboard/dedupe-candidates` 新增 `action=pre_review` 后台启动预审；`GET` 返回 `pre_review` 快照、运行历史和定时状态。
- 新增定时任务「近重 AI 预审」：默认关闭，可在定时任务页修改开关与间隔（`AI_MEMORY_DEDUPE_REVIEW_INTERVAL`），无待审候选时不调用模型；审核页「预审记录」和定时任务页可查看最近运行日志。
- 存量近重 85 对待审已按预审结果处理完：合并 78 对、驳回 7 对，待审清零（合并只标失效，不物理删除）。
- 定时任务页「调整」改为任务详情窗口：可切换定时开关、修改参数，并新增「执行记录」页；执行日志改为只写 `data/<任务英文名>/<自增编号>.json`（每个任务保留最新 2000 份），不再重复写 SQLite 的 `schedule_run`；新增 `GET /dashboard/schedules/logs` 和 `GET /dashboard/schedules/log`。
- 同步客户端集成文档：Linux / Windows 都补齐 `UserPromptSubmit` 通道、Grok 的 `SessionStart` 顶层 `systemMessage`，以及 Claude / CodeBuddy / Codex / Grok 的最新事件表。
- 系统设置移除「召回测评」tab：召回测评只保留「定时任务 → 召回测评」的开关、参数、立即运行和执行记录，结果改从 `/dashboard/eval-recall` 接口读取；定时任务页去掉「最近一次」列和调整弹窗里的「最近一次」区块。
- 定时任务执行记录的「时间」改为完整年月日 + 时分；「审核归档」补上「下次」运行时间（按 5 分钟清扫间隔估算，TTL 关闭时不显示）。
- 仪表盘新增「智能诊断」：答案级评测（冻结题面检索后作答 + 裁判，附来源 id 和诊断）、检索缺口聚类（读 `retrieval_gap`，可回退规则分组）、冲突与失效建议（待审近重 + 跨层相近对，人工确认后才可标失效）。三项默认关闭，写 `data/eval-answer/`、`data/gap-clusters/`、`data/conflicts/`；新增 `GET/POST /dashboard/eval-answer`、`/dashboard/gap-clusters`、`/dashboard/conflict-review` 和 `POST /dashboard/conflict-review/decide`，定时任务页新增同名开关与执行记录。

## v0.0.1 — 2026-12-15

开源首个版本。
