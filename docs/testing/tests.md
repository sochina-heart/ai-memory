# 测试

套件行为以 `tests/` 为准。本文记录跑法、测试数据隔离约定和假对象写法。

## 跑法

解释器用 `.venv/bin/python`（mise 的 Python 3.14.10）。项目限定 `>=3.14,<3.15`。Debian 自带的 `/usr/bin/python3` 是 3.13，有的 shell 里 `python3` 还可能是 mise 装的 3.11，都不要用来跑项目。首次运行前按 [README](../../README.md) 把 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm` 三个同进程扩展编进 `.venv`，否则导入 `app.retrieval`、`app.document_parser` 或 `app.gm_cipher` 会失败。

```text
.venv/bin/python -m pytest
```

本机缺 `fcntl` 时跑不了会导入 `secret_store` 的用例，完整套件在 Linux 或正式环境上跑。不连真 Qdrant，不调嵌入或对话模型，不读仓库的 `data/`。

只验证单个功能时直接指定对应测试文件，例如 `.venv/bin/python -m pytest tests/test_fact_audit.py -q`。

## 测试环境隔离

本机是专用开发/测试机。执行测试用例、pytest、本地前端/后端预览、迁移或清理脚本时，只能使用当前机器的本机依赖（Qdrant、Graphiti、Garnet、Redis、NATS、SQLite 等）；当前机器身份以 `AI_MEMORY_HOST_TAG` 为准，未设置时读取 `~/.ai-memory-hook/host-id`，不得用其他机器的 host tag 代替。

禁止连接共享生产记忆服务及其 Qdrant、Graphiti、Garnet、Redis、NATS、SQLite 等依赖；禁止把 `VITE_API_PROXY`、本地后端或脚本配置指向生产/远程地址。无法确认本机身份、连接目标不是本机或身份不符时立即停止并报告，不自动回退到其他环境。测试使用本机测试集合、fixture 或 mock，不修改生产数据。

## 主要用例落点

- 事实一致性校验与定时诊断公共层：`tests/test_fact_audit.py`；检索参数调优：`tests/test_tuning_suggest.py`；缺口主动提问：`tests/test_gap_questions.py`。
- Git 变更决策接入：`tests/test_git_import.py`（与转录导入共用 `app/import_support.py`）。
- 知识全景：`tests/test_memory_digest.py`；跨项目迁移建议：`tests/test_cross_scope.py`。
- 标签与类别建议、实体对齐建议、PII 脱敏与隐私建议：`tests/test_tag_suggest.py`、`tests/test_entity_align.py`、`tests/test_pii.py`。
- 召回消融与评测回归：`tests/test_eval_ablate.py`、`tests/test_eval_regression.py`、`tests/test_eval_recall_job.py`、`tests/test_eval_answer.py`、`tests/test_rewrite_eval.py`、`tests/test_brief_eval.py`、`tests/test_rerank_remote.py`。
- 定时任务与运行时开关：`tests/test_schedule_plan.py`（优先级错峰与 `AI_MEMORY_STAGGER_MINUTES` 动态读取/热保存）、`tests/test_schedules_api.py`、`tests/test_runtime_switches.py`、`tests/test_scheduler.py`、`tests/test_baseline_schedule.py`、`tests/test_skill_draft_schedule.py`。
- 缺口聚类、冲突建议、近重预审、注入评测、安全扫描：`tests/test_gap_clusters.py`、`tests/test_conflict_review.py`、`tests/test_dedupe_review.py`、`tests/test_dedupe_review_schedule.py`、`tests/test_injection_eval.py`、`tests/test_semgrep_rules.py`、`tests/test_security_scan_fixes.py`。
- 本地小模型与 ONNX：`tests/test_small_llm.py`、`tests/test_onnx_observability.py`、`tests/test_query_rewrite.py`、`tests/test_brief_compress.py`、`tests/test_skill_drafts_llm.py`。
- 健康检查与服务诊断：`tests/test_cli.py`、`tests/test_memory_health.py`、`tests/test_health_check.py`、`tests/test_env_map.py`。
- 客户端 CLI 自更新：服务端 `memory_cli_bootstrap` 默认不回正文、`include_body` 与文件哈希一致、缺失/空文件/非法版本、分权令牌 `forbidden` 在 `tests/test_cli_bootstrap.py`；手动 `self-update`、24 小时自动检查、hook 跳过、git 工作区、Windows 旁路文件、`install-cli` 不覆盖 shim/config/CA 在 `tests/test_cli.py`。CLI 版本号用 `YYYY.MM.DD.N` 日期戳，任何内容改动必须递增（当前 `2027.01.01.2`），节点上报用例断言请求头携带 `cli.CLI_VERSION`。
- 节点管理页（客户端机器只读盘点）：服务端上报/过滤/分页/7 天过期/可下发版本对比、管理员权限与不含敏感字段在 `tests/test_client_nodes.py`；CLI 附带请求头、上报失败不影响命令与 hook 召回在 `tests/test_cli.py`；页面路由、空/加载/失败态、筛选回第一页、默认每页 10 条在 `tests/test_client_node_page.py`。
- 作用域字段改名为 `scope_id`：待生成用例见 [2027-01-01-pending-scope-id-rename.md](2027-01-01-pending-scope-id-rename.md)。
- FTP 分块上传 REST 续传：待生成用例见 [2027-01-01-pending-ftp-rest-resume.md](2027-01-01-pending-ftp-rest-resume.md)。
- Graphiti 图库备份脚本：`tests/test_backup_graphiti_script.py`（临时目录 + 假命令，不连真 Neo4j；覆盖已有 conf 键、不重复写键、副本实例端口、锁文件清理和演练系统库拷贝）。
- 审核队列 LLM 复核、分类自动应用、AI 决策汇总与冲突低分归档：`tests/test_review_triage_job.py`、`tests/test_auto_apply.py`、`tests/test_ai_decision.py`、`tests/test_conflict_review.py`（含近重 / 跨层分门槛）、`tests/test_schedules_api.py`、`tests/test_runtime_switches.py`。
- 记忆列表正文关键字过滤：`tests/test_memory_tags.py`（`memory_list(keyword=...)` 在分页前按正文子串过滤，`/dashboard/memories` 透传 `keyword`）。
- `memory_get` 短 ID 前缀解析：`tests/test_memory_get_prefix.py`（UUID 短前缀唯一命中解析、歧义附 `candidates`、无命中 not found、完整 UUID / 整数 / 旧式假 id 不受影响，非法 id 不发给 Qdrant）。
- 应用配置页的分权限令牌：`tests/test_scoped_token_page.py`（窗口/表单/明文/操作按钮契约与管理接口权限）。已有后端覆盖在 `tests/test_scoped_tokens.py`。
- 配置前缀页的四项筛选：`tests/test_env_map_filters.py`（页面契约与本地筛选）。已有后端覆盖在 `tests/test_env_map.py`。
- 查询向量缓存本机 LRU 与 1 秒超时：`tests/test_embed_cache.py`（包装后仍报 redis/garnet/sqlite、本机 LRU 命中与回填、异步写穿、clear/close、默认 1 秒超时；整理队列仍 30 秒）。
- 技能草稿按成功次数或检索次数入选、列表与详情、按项目合并相近 workflow、只收有步骤的流程：`tests/test_skill_drafts.py`。审核页仍直接调用 `memory_skill_drafts` 的断言在 `tests/test_skill_draft_schedule.py`。
- Stop 按 transcript 尾部再吸收：`tests/test_cli.py`；`ai-memory archive` 输出 `queued=` 与 CodeBuddy / Codex 默认事件：`tests/test_precompact.py`。
- outbox 定时重试与 hook 早退分支补发：`tests/test_cli.py`。
- 显式机器 ID 环境变量、非法值回落、doctor 来源、`ensure-host-tag.sh` 复用/映射、add/hook 补 `host:`、存量 `srv-` 标注：`tests/test_cli.py`。已有 hook 写入用例仍通过 monkeypatch `local_host` 固定标签。R4 现网存量替换没有仓库脚本，不补 pytest。
- 记忆质量治理：`pointer_missing` 清除在 `tests/test_ai_memory_writes.py`；健康报告 `active_counts` / `history_counts` 在 `tests/test_health_report.py`；冲突批处理与 gold 拦截在 `tests/test_conflict_review.py`；审核 dry-run 在 `tests/test_review_queue.py`；题面 affected/remap/validate/rollback 在 `tests/test_eval_gold.py`；scope dry-run 与 manifest 回滚在 `tests/test_scope_govern.py`。
- 主题卡任务 id 不向正式 Qdrant retrieve：`tests/test_review_gone_points.py`（跳过 retrieve、合法 UUID 仍取点、真失败仍记日志）、`tests/test_topic_card.py`（正式客户端把 `topic_card:fact` 当主题任务；内存库同名点仍留给原文蒸馏）。
- 备份统一归档与主从副本：`tests/test_backup_schedule_unified.py`（四类开关、默认 04:00、同周期重试与跨日重置）、`tests/test_backup_artifacts.py`（命名、原子写入、SHA-256 旁路、续传、保留 5 份）、`tests/test_qdrant_backup.py`（长超时、流式 gzip、加密、服务端清理、回滚快照）、`tests/test_state_backup.py`（SQLite 在线快照、清单、停服门禁与逐文件回滚）、`tests/test_graphiti_backup.py`（SSH 来源校验、dump 选择、隔离恢复）、`tests/test_backup_restore.py`（单一与统一恢复顺序、回退与失败即停）、`tests/test_backup_gate.py`（门禁条件与写入脚本拒绝）、`tests/test_backup_replicas.py`（页面角色、导出、双写、回退与各自保留 5 份）。测试与开发环境的备份产物文件名以 `dev` 或 `test` 开头。

## 测试数据的标记

套件写下的数据都带标记。2026-12-13 那次活库里冒出 `srv1` / `srv2` / `sum1`，只能靠 id 不像 UUID 去猜，猜完还得手工删：

- 进程级：`tests/conftest.py` 设 `AI_MEMORY_ORIGIN=test`，`review_queue.enqueue` 把它写进 `origin` 列（`app/data_origin.py`）。一道 `WHERE origin = 'test'` 就能把测试行和真实流量分开。
- 用户级：新用例用 `tests/marks.py` 的 `test_user("alice")`，得到 `test:alice`。Qdrant payload 的 `scope_id` 里存的也是这个 id，所以散落在向量库里的点同样可查。
- 兜底：`live_database_guard` 夹具让任何打开仓库 `data/*.sqlite` 的用例当场失败；会话结束时若 `data/` 里的库被改过，终端会单独列出来。

advisory 类后台任务的报告目录由 `app/ai_diagnostics.py` 的 `directory` 决定，用例必须把它和 `rt.BACKUP_HISTORY_DB` 指到 `tmp_path`，并隔离 `AI_MEMORY_SECRETS_PATH` / `AI_MEMORY_SECRETS_KEY_FILE` / `AI_MEMORY_SECRETS_OVERLAY`，否则报告或配置会写进仓库 `data/`。`AdvisoryTask` 实例的 `run_fn` / `start` 在构造时绑定，替换模块函数对后台线程无效，要 patch `_TASK.run_fn` 或 `_TASK.start`。

清理用 `scripts/purge_test_data.py`，默认只读：

```text
python scripts/purge_test_data.py            # 盘点带标记的行
python scripts/purge_test_data.py --qdrant   # 连 Qdrant 点一起盘点
python scripts/purge_test_data.py --apply    # 定点删除
```

`--bad-ids` 额外把非 UUID 的 memory id 也算可疑。它只删带标记的行，不删 collection，也不动 `data/secrets.sqlite`；`scripts/cleanup_test_data.sh` 是清空整个 dev 集合，用途不同。

## 假对象

- NATS 的假消息 `ack` 写成 `async def ack(self)`。普通方法返回协程时，`await` 会报 `'_Ack' object can't be awaited`。
- 协程 `close()` 之后 `cr_frame` 是 `None`，读不出协程名，不要拿它做断言。
- 还原 `ai_memory_runtime._DISTILL_QUEUE` 的用例里，`name` 断言放在 `try` 里。还原后再读，得到的是内存队列。
- `_call` 的「未连接」只用 `_loop is None` 或未启动的循环覆盖。循环正在跑时抛的是 `TimeoutError`。
