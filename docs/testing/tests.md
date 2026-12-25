# 测试

套件行为以 `tests/` 为准。本文记录跑法、测试数据隔离约定和假对象写法。

## 跑法

解释器用 `.venv/bin/python`（mise 的 Python 3.14.10）。项目限定 `>=3.14,<3.15`。Debian 自带的 `/usr/bin/python3` 是 3.13，有的 shell 里 `python3` 还可能是 mise 装的 3.11，都不要用来跑项目。首次运行前按 [README](../../README.md) 把 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm` 三个同进程扩展编进 `.venv`，否则导入 `app.retrieval`、`app.document_parser` 或 `app.gm_cipher` 会失败。

```text
.venv/bin/python -m pytest
```

本机缺 `fcntl` 时跑不了会导入 `secret_store` 的用例，完整套件在 Linux 或正式环境上跑。不连真 Qdrant，不调嵌入或对话模型，不读仓库的 `data/`。

只验证单个功能时直接指定对应测试文件，例如 `.venv/bin/python -m pytest tests/test_fact_audit.py -q`。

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
- Graphiti 图库备份脚本：`tests/test_backup_graphiti_script.py`（临时目录 + 假命令，不连真 Neo4j；覆盖已有 conf 键、不重复写键、副本实例端口、锁文件清理和演练系统库拷贝）。
- 审核队列 LLM 复核、分类自动应用和 AI 决策汇总：`tests/test_review_triage_job.py`、`tests/test_auto_apply.py`、`tests/test_cross_scope.py`、`tests/test_dedupe_review.py`、`tests/test_conflict_review.py`、`tests/test_entity_align.py`、`tests/test_schedules_api.py`、`tests/test_runtime_switches.py`、`tests/test_schedule_plan.py`、`tests/test_ai_decision.py`。
- 技能草稿定时任务：`tests/test_skill_draft_schedule.py`。
- 记忆列表正文关键字过滤：`tests/test_memory_tags.py`（`memory_list(keyword=...)` 在分页前按正文子串过滤，`/dashboard/memories` 透传 `keyword`）。
- 应用配置页的分权限令牌：待生成清单见 `docs/testing/2026-12-25-pending-scoped-token-page.md`。已有后端覆盖在 `tests/test_scoped_tokens.py`。
- 配置前缀页的四项筛选：待生成清单见 `docs/testing/2026-12-25-pending-env-map-filters.md`。已有后端覆盖在 `tests/test_env_map.py`。

## 测试数据的标记

套件写下的数据都带标记。2026-12-13 那次活库里冒出 `srv1` / `srv2` / `sum1`，只能靠 id 不像 UUID 去猜，猜完还得手工删：

- 进程级：`tests/conftest.py` 设 `AI_MEMORY_ORIGIN=test`，`review_queue.enqueue` 把它写进 `origin` 列（`app/data_origin.py`）。一道 `WHERE origin = 'test'` 就能把测试行和真实流量分开。
- 用户级：新用例用 `tests/marks.py` 的 `test_user("alice")`，得到 `test:alice`。Qdrant payload 里存的也是这个 id，所以散落在向量库里的点同样可查。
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
