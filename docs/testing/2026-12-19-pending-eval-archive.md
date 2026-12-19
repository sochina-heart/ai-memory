# 召回测评的造题记录和评测记录

不要在这份清单里写 pytest。造题和跑分的归档落到 `tests/test_eval_recall_job.py`，两个查看按钮的页面契约可以补在同一文件。解释器用 `.venv/bin/python`。不连 Qdrant，不调模型，不读仓库 `data/`。题面目录继续用 `AI_MEMORY_EVAL_DIR`，运行记录库继续用临时的 `BACKUP_HISTORY_DB`。

造题成功后，`app/eval_archive.py` 把当时的 `eval-questions.json` 复制到测评目录的 `questions/<自增id>.json`，并在 `eval_question_set` 写入编号、时间和这个路径。跑分成功后，把 `eval-recall-report.json` 复制到 `reports/<自增id>.json`，`eval_recall_run` 记下路径和 recall@5、top1、未命中、p99，以及对应的题面编号。库里没有行、磁盘上已有最新题面或报告时，第一次打开列表会把那一份补登记。失败的造题或跑分不写这两张表。列表接口不返回题目正文。

- [ ] 造题成功后多一行 `eval_question_set`，`questions/<id>.json` 的内容和当时的 `eval-questions.json` 一致，行里的 path 指向该文件。
- [ ] 跑分成功后多一行 `eval_recall_run`，`reports/<id>.json` 与当时的报告一致，`question_set_id` 是已有题面里最新的编号。
- [ ] 造题失败、跑分失败不增加这两张表的行。
- [ ] 两张表都是空、磁盘上已有题面和报告时，`question_sets()` 和 `runs()` 各补登记一次，再次调用不再复制。
- [ ] `GET /dashboard/eval-recall/questions` 和 `GET /dashboard/eval-recall/runs` 返回编号、时间和路径，响应里没有题目正文。
- [ ] 召回测评页有「造题记录」和「评测记录」两个按钮，分别打开窗口列出上面两张表。窗口按视口加宽到最多 1040px，两张表按列宽比例铺满，模型名和文件路径放不下时在格子里省略，鼠标移上去看全文，不出现横向滚动条。
