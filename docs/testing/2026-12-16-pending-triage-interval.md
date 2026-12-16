# 自动分类改为间隔

产品代码已改。自动分类不再读 `AI_MEMORY_TRIAGE_AT` / `rt.TRIAGE_CLOCK`。新字段是 `triage_interval`（秒），环境变量 `AI_MEMORY_TRIAGE_INTERVAL`，默认 7200，页面范围 3600–31622400。旧档案里的 `triage_at` 在读取时丢掉。

请只改测试，不要改 `app/`。

## 要改的断言

- `tests/test_schedules_api.py`：自动分类字段顺序是 `triage_interval`、`triage_buckets`、`triage_limit`。当前值是 7200。节奏文案含「2 小时」和桶名，不再要求 `04:30` 或 `T04:30`。
- `tests/test_review_triage_job.py` 的 `test_triage_runs_once_per_day`：改成间隔语义。
  - 没有 `triage-state.json` 时，`_triage_due` 为真。
  - `last_run` 只有日期 `2026-12-13` 时，按当地 04:30 算。间隔 86400 秒：当天 04:31 不到点，次日 04:30 到点。
  - `last_run` 是带时区的 ISO 时间时，未满间隔不到点，满间隔到点。
  - 间隔设为 43200 时，满 12 小时到点。
- `tests/test_scan_budget.py` 和 `tests/test_workflow_review_sweep.py` 的运行时全局名单：`TRIAGE_CLOCK` 换成 `TRIAGE_INTERVAL`。

用仓库的 `.venv/bin/python -m pytest` 跑上面这些文件。不要连真实 Qdrant 或 Neo4j。
