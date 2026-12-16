# 测试

已经进套件的行为以 `tests/` 为准。待生成的清单：

- [2026-12-16-pending-search-trial.md](2026-12-16-pending-search-trial.md)
- [2026-12-16-pending-timeline.md](2026-12-16-pending-timeline.md)
- [2026-12-16-pending-entity-admin.md](2026-12-16-pending-entity-admin.md)
- [2026-12-16-pending-precompact.md](2026-12-16-pending-precompact.md)
- [2026-12-16-pending-review-cli.md](2026-12-16-pending-review-cli.md)
- [2026-12-16-pending-prometheus.md](2026-12-16-pending-prometheus.md)
- [2026-12-16-pending-scoped-tokens.md](2026-12-16-pending-scoped-tokens.md)
- [2026-12-16-pending-release.md](2026-12-16-pending-release.md)

评测基线在 [eval-history.md](eval-history.md)。协议和重跑脚本是 `scripts/eval-recall.py`。

## 跑法

解释器用 `.venv/bin/python`（3.14.10）。系统 `python3` 是 3.13，项目限定 `>=3.14,<3.15`。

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
