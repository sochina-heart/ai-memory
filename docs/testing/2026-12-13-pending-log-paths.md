# 失败路径日志待生成测试（2026-12-13）

功能改动不写测试代码。需要覆盖的行为记在本文件，由其他 AI coding 生成 `tests/`。建议落在 `tests/test_http_limits.py`、`tests/test_ai_memory_writes.py` 的既有文件里，或新建 `tests/test_log_paths.py`。解释器 `.venv/bin/python`，用 `caplog` 断言，不连真 Qdrant，不调模型。

## 一、工具调用行的错误码

`ai_memory_runtime._finish` 在 `ok=False` 时往那行 info 尾巴加 ` error=<短码>`；`ok=True` 或没有 `ok` 时不加。

- [ ] `_finish({"ok": False, "error": "memory store is busy, retry shortly"}, ...)` 的日志记录里有 `error=memory store is busy, retry shortly`。
- [ ] `_finish({"ok": True, "count": 2}, ...)` 的日志里没有 `error=`。
- [ ] `error` 含换行或 500 字长串时，落地文本是一行、且不超过 200 字（`_log_error` 的规整）。
- [ ] `error` 缺失或为 `None` 时按 `ok=False` 记录但不带 ` error=`。

## 二、写锁

`ai_memory_runtime._acquire_write_lock` 包住 `WRITE_LOCK.acquire`。

- [ ] 锁空闲时立即拿到，返回 True，不打 warning。
- [ ] 另一线程持锁超过 `WRITE_LOCK_WARN_S` 时返回 True，并打一条 `write lock slow scope=<name>`，带实际等待秒数。
- [ ] 等满 `WRITE_LOCK_TIMEOUT` 拿不到时返回 False，打一条 `write lock timeout scope=<name>`，此时 `memory_add` 仍返回 `ok=False` 和 busy 短码（保持既有 `test_ai_memory_writes.py` 里锁超时用例的行为）。
- [ ] `monkeypatch` 替换 `ai_memory_runtime.WRITE_LOCK` 后，辅助函数用的是替换后的锁（测试替身不能被绕开）。
- [ ] `memory_write`、`ai_memory_background`、`ai_memory_reflect` 里所有写锁获取都走这个辅助函数（源码级断言即可：`WRITE_LOCK.acquire(` 只出现在 `ai_memory_runtime.py`）。

## 三、鉴权与限流日志

`http_limits.log_reject` 供 MCP 中间件和 `activity.py` 共用，同一秒最多落一行。

- [ ] 错误 token 返回 401，且日志里有 `auth rejected code=401`、`reason=bad_token`、带 ip 和 path。
- [ ] 完全不带 `Authorization` 返回 401，`reason=missing_bearer`。
- [ ] 正确 token 不打任何 `auth rejected`。
- [ ] 同一秒内连续 5 次失败只落 1 行，下一行的 `suppressed` 等于被折叠掉的条数（4）。
- [ ] 失败进度耗尽后返回 429，`code=429`、`reason=rate_limited`。
- [ ] `TokenBucketRateLimitMiddleware` 超限时 429 且同样经 `log_reject` 记录。
- [ ] `activity.py` 的 `/dashboard/*` 与 `/activity/api` 鉴权失败、限流命中走同一个 `log_reject`，日志字段一致。

## 四、debug 兜底路径

- [ ] `backup._enter_ftp_dir` 的 `cwd("/")` 抛异常时打 `ftp cwd / failed`，函数继续往下走（返回拼接后的目录）。
- [ ] FTP 上传/下载/删除/列表的 `finally` 里 `quit()` 抛异常时打 `ftp quit failed`，主流程结果不变。
- [ ] `JetStreamQueue.close` 里 `nc.close()` 抛异常时打 `nats close failed`，线程仍被 join。
- [ ] `ai_memory_mcp._core_block` 在 `memory_core_get` 抛异常时返回空串并打 `core block unavailable`。

## 五、日志级别开关

- [ ] 默认（`AI_MEMORY_LOG_LEVEL` 未设）`logging.getLogger("ai-memory-mcp").level` 是 `INFO`，debug 记录不落到文件。
- [ ] `AI_MEMORY_LOG_LEVEL=DEBUG` 打开后同一记录会落地，`rt.LOG_LEVEL` 是 `"DEBUG"`。
- [ ] `AI_MEMORY_LOG_LEVEL=verbose`（不认识的值）在 `reload_operator_switches` 里抛 `RuntimeError`，消息带合法值清单。

## 六、运行时开关热加载（2026-12-13 补）

配置页保存后不重启即生效，判断依据是 `_RUNTIME_HOT` 与 `reload_operator_switches` 的重新赋值。

- [ ] `apply_live_config("runtime")` 在只改 `AI_MEMORY_LOG_LEVEL` 时返回 `(True, None)`，`rt.logger.level` 立刻变成新级别。
- [ ] 只改 `AI_MEMORY_EVOLVE` / `AI_MEMORY_COLD` / `AI_MEMORY_PURGE` / `AI_MEMORY_DAILY_SUMMARY` 时返回 `(True, None)`，对应全局跟着变。
- [ ] 只改 `AI_MEMORY_ACTIVITY` 时 `rt.ACTIVITY.enabled` 跟着变，`GET /activity/api` 不再返回新记录。
- [ ] 只改 `AI_MEMORY_WRITE_LOCK_TIMEOUT` / `AI_MEMORY_WRITE_LOCK_WARN_S` 时返回 `(True, None)`，`_acquire_write_lock` 下一次调用用新值。
- [ ] 改 `AI_MEMORY_ACTIVITY_ORIGINS` 或 `AI_MEMORY_BACKUP_INTERVAL` 时仍返回 `(False, None)`，页面提示要重启（`origins` 烤进中间件，备份设置启动时冻结）。
- [ ] 非法 `AI_MEMORY_LOG_LEVEL` 保存时返回 `(False, <错误文案>)`，进程环境回滚到保存前的值，`rt.LOG_LEVEL` 不变。
- [ ] 配置页「运行时开关」出现「日志级别」下拉（五个选项）、「写锁等待上限（秒）」「写锁慢等待提示（秒）」三行；空值保存后这几个键从 `os.environ` 消失并回到代码默认。

## 七、验收口径

1. `pytest -q` 全绿；上面每条至少有一条用例，或用例里的一段断言命中。
2. 正式环境部署后 `logs/ai-memory-mcp.log` 里能看到 `error=` 尾缀（用一次故意失败的 `memory_search` 触发即可），不再只有 `ok=False`。
3. 故意用错 token 打一次 `/mcp`，日志出现一行 `auth rejected code=401`，且一秒内多次只留一行、`suppressed` 递增。
