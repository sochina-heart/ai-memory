# 召回测评定时只留在定时任务页

不要在这份清单里写 pytest。接口和调度仍落在 `tests/test_eval_recall_job.py`、`tests/test_schedules_api.py`。解释器用 `.venv/bin/python`。不连真 Qdrant，不调模型，不读仓库 `data/`。

「召回测评」页不再放定时开关、间隔秒数和造题条数。这三项只在「定时任务 → 召回测评」改。测评页仍显示定时开或定时关，仍可造题、立即测评，并查看造题记录和评测记录。`POST /dashboard/eval-recall` 的 `save` 仍可用。

现有用例会先红，生成时改断言，不要改产品代码去迁就旧清单：

- `tests/test_eval_recall_job.py::test_system_settings_and_eval_page_contract` 不再要求召回测评页有 `type="checkbox"`、`checked={view?.enabled === true}`、`间隔秒数`、`范围 3600 到 31622400`、`范围 20 到 400`。改为断言页上没有这些输入，并写明三项在「定时任务 → 召回测评」。造题和立即测评按钮的断言保留。
- `tests/test_schedules_api.py::test_all_eight_jobs_are_listed` 仍要加上 `dedupe_scan`，与存量近重清单相同。

- [ ] 召回测评页没有定时开关，也没有间隔秒数、造题条数输入框和保存按钮。
- [ ] 召回测评页帮助文字写明这三项在「定时任务 → 召回测评」。
- [ ] 召回测评页仍显示「定时开」或「定时关」，造题、立即测评、造题记录、评测记录仍可用。
- [ ] `GET /dashboard/schedules` 的 `eval_recall` 仍有开关 `eval_recall`，字段仍是 `eval_recall_interval` 和 `eval_recall_questions`。
- [ ] `POST /dashboard/schedules` 保存召回测评的开关、间隔和造题条数后，`GET /dashboard/eval-recall` 的 `enabled`、`interval`、`questions_limit` 跟着变。
