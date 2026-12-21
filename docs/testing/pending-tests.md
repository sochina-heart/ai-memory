# 测试

已经进套件的行为以 `tests/` 为准。这份清单只列待生成项，已生成的用例直接进 `tests/`。

当前没有待生成项。2026-12-21 的 3 份清单已全部生成：doctor 自检在 `tests/test_cli.py`，记忆标签在 `tests/test_memory_tags.py`，召回消融在 `tests/test_eval_ablate.py`；清单保留在 [pending-doctor](2026-12-21-pending-doctor.md)、[pending-tags](2026-12-21-pending-tags.md)、[pending-eval-ablate](2026-12-21-pending-eval-ablate.md) 供回溯。重排保留 MMR 池与冲突历史报告/撤回在 `tests/test_rerank_mmr_pool.py`、`tests/test_conflict_review.py`；查询改写评测对齐、检索开关记录与回归门禁在 `tests/test_eval_regression.py`（改写旧用例同步在 `tests/test_rewrite_eval.py`）；统一 LLM 观测与安全扫描 CI 在 `tests/test_llm_observe.py`、`tests/test_semgrep_rules.py`；注入评测定时任务与缺口聚类草稿在 `tests/test_injection_eval.py`、`tests/test_gap_cluster_drafts.py`。本地小模型 provider 的用例在 `tests/test_small_llm.py`；ONNX 观测、查询改写与简报压缩在 `tests/test_onnx_observability.py`、`tests/test_query_rewrite.py`、`tests/test_brief_compress.py`；查询改写评测与定时、技能草稿增强、简报压缩质量在 `tests/test_rewrite_eval.py`、`tests/test_skill_drafts_llm.py`、`tests/test_brief_eval.py`；远程重排在 `tests/test_rerank_remote.py`；安全扫描修复回归在 `tests/test_security_scan_fixes.py`。近重 AI 预审的用例在 `tests/test_dedupe_review.py` 与 `tests/test_dedupe_review_schedule.py`；答案级评测、缺口聚类和冲突建议的用例在 `tests/test_eval_answer.py`、`tests/test_gap_clusters.py`、`tests/test_conflict_review.py`。

评测基线在 [eval-history.md](eval-history.md)。协议和重跑脚本是 `scripts/eval-recall.py`。召回测评与负反馈回归定时任务的接口和调度在 `tests/test_eval_recall_job.py`；服务健康检查定时任务和结果接口在 `tests/test_health_check.py`；定时任务页与运行时开关在 `tests/test_schedules_api.py`、`tests/test_runtime_switches.py`、`tests/test_scheduler.py`。

## 跑法

解释器用 `.venv/bin/python`（mise 的 Python 3.14.10）。项目限定 `>=3.14,<3.15`。Debian 自带的 `/usr/bin/python3` 是 3.13，有的 shell 里 `python3` 还可能是 mise 装的 3.11，都不要用来跑项目。首次运行前按 [README](../../README.md) 把 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm` 三个同进程扩展编进 `.venv`，否则导入 `app.retrieval`、`app.document_parser` 或 `app.gm_cipher` 会失败。

```text
.venv/bin/python -m pytest
```

本机缺 `fcntl` 时跑不了会导入 `secret_store` 的用例，完整套件在 Linux 或正式环境上跑。不连真 Qdrant，不调嵌入或对话模型，不读仓库的 `data/`。

## 测试数据的标记

套件写下的数据都带标记。2026-12-13 那次活库里冒出 `srv1` / `srv2` / `sum1`，只能靠 id 不像 UUID 去猜，猜完还得手工删：

- 进程级：`tests/conftest.py` 设 `AI_MEMORY_ORIGIN=test`，`review_queue.enqueue` 把它写进 `origin` 列（`app/data_origin.py`）。一道 `WHERE origin = 'test'` 就能把测试行和真实流量分开。
- 用户级：新用例用 `tests/marks.py` 的 `test_user("alice")`，得到 `test:alice`。Qdrant payload 里存的也是这个 id，所以散落在向量库里的点同样可查。
- 兜底：`live_database_guard` 夹具让任何打开仓库 `data/*.sqlite` 的用例当场失败；会话结束时若 `data/` 里的库被改过，终端会单独列出来。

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
