# 存量近重定时扫描

不要在这份清单里写 pytest。扫描、候选表和人工合并仍落在 `tests/test_dedupe_backfill.py`。定时任务页、运行时开关和调度分别补在 `tests/test_schedules_api.py`、`tests/test_runtime_switches.py`、`tests/test_scheduler.py`。解释器用 `.venv/bin/python`。不连真 Qdrant，不调模型，不读仓库 `data/`。候选用例用临时的 `BACKUP_HISTORY_DB`，扫描用 `tests/fakes.py` 的 World 和 FakeQdrant。

「定时任务 → 存量近重」默认开，间隔默认 86400 秒。进程启动后首轮只计时。每一轮扫完整库，写 `data/dedupe/` 报告，并把新对写入 `dedupe_candidate`。已合并或已驳回的对不会重新打开。默认不自动合并。`AI_MEMORY_DEDUPE_AUTO_MERGE` 打开后，只隐藏同时满足这些条件的待审对：关系是 `contains`，`suggested_keep` 是两侧之一，两侧都还可见，且两侧都不是核心槽或受保护记忆。普通近重继续待审。页面上手动「扫描存量」仍先 dry-run，确认后再写入候选。

现有用例会先红，生成时改断言，不要改产品代码去迁就旧清单：

- `tests/test_schedules_api.py::test_all_eight_jobs_are_listed` 的任务键列表要加上 `dedupe_scan`，位置在 `triage` 之后、`summary` 之前。
- `tests/test_runtime_switches.py` 的 `_RUNTIME_ENV_KEYS` 和 `live` 夹具还原项要加上 `AI_MEMORY_DEDUPE_SCAN`、`AI_MEMORY_DEDUPE_SCAN_INTERVAL`、`AI_MEMORY_DEDUPE_AUTO_MERGE`，以及对应的 `DEDUPE_SCAN`、`DEDUPE_SCAN_INTERVAL`、`DEDUPE_AUTO_MERGE`。

- [ ] 默认 `DEDUPE_SCAN` 为真，`DEDUPE_SCAN_INTERVAL` 为 86400，`DEDUPE_AUTO_MERGE` 为假。间隔小于 3600 或大于 31622400 时夹到边界。
- [ ] 运行时档案有 `dedupe_scan`、`dedupe_scan_interval`、`dedupe_auto_merge`，分别绑定 `AI_MEMORY_DEDUPE_SCAN`、`AI_MEMORY_DEDUPE_SCAN_INTERVAL`、`AI_MEMORY_DEDUPE_AUTO_MERGE`。页面保存后立即生效。
- [ ] `GET /dashboard/schedules` 列出 `dedupe_scan`，标签「存量近重」，分组「审核」，开关 `dedupe_scan`，字段是 `dedupe_scan_interval` 和 `dedupe_auto_merge`。默认节奏含「写入候选」和「不自动合并」。
- [ ] `POST /dashboard/schedules` 能保存该任务的间隔和自动合并开关；未知字段返回 400。
- [ ] `maybe_due` 在开关关闭时不跑。打开后第一次调用只把下次时间定在一个间隔之后，不扫描。间隔缩短后，已排定的下次时间提前。扫描进行中时到期也不开新的一轮，下次时间先不动。空闲且到期后调用 `scheduler.invoke("dedupe_scan", manual=False)`。
- [ ] 定时一轮调用 `scheduled_pass`：写报告，`write_rows` 为真，候选表增加新对。同一对再次扫描只刷新仍为 pending 的行，merged / dismissed 保持原状态。
- [ ] 自动合并关闭时，pending 的 `contains` 对仍是 pending，两侧记忆都还可见。
- [ ] 自动合并打开时，符合条件的 `contains` 对变成 merged，落选侧带 `invalid_at`，保留侧仍可见。点没有被删除。
- [ ] 自动合并打开时，`near` 对、任一侧是核心槽、任一侧是受保护记忆、建议保留不是两侧之一、或正文已不再构成包含关系的对，都保持 pending。
- [ ] 手动 `action=scan` 仍是 dry-run，不写候选表。扫描进行中时，定时一轮返回失败，文案为「扫描进行中」。
- [ ] 「立即运行」走 `run_now("dedupe_scan")`，马上返回「扫描已开始」，这一下不写 `schedule_run`。后台扫完后才记一行，文案含扫描条数、候选对数和写入数。Qdrant 未初始化或扫描进行中时马上失败，并记下失败。`GET /dashboard/schedules` 在扫描期间把 `dedupe_scan.running` 设为真。定时一轮仍等扫描结束再记录。
- [ ] 「可合并」页帮助文字写明定时任务默认每天扫描并写入候选，不自动合并。
