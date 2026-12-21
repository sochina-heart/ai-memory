# 召回消融（eval-recall ablate）

不要在这份清单里写 pytest。落到 `tests/test_eval_ablate.py`。解释器用 `.venv/bin/python`。不连 Qdrant，不调嵌入或对话模型。`rt._connect_memory`、`_search`、`QDRANT_CLIENT` 全部用假对象替换。

`scripts/eval-recall.py` 的 `run` 和新增的 `ablate` 共用 `_evaluate` / `_metrics`。`ablate` 在同一个进程里按 `--variant name:key=value,...` 逐组调用 `memory_search`，只允许 `rrf_k`、`rrf_w_dense`、`rrf_w_bm25`、`rrf_w_entity`、`mmr_lambda`、`abstain_cosine_min` 六个键。

落点：`tests/test_eval_ablate.py`（2026-12-21 全部通过）。

- [x] `_parse_variant("baseline:")` 返回名字 `baseline` 和空参数；`_parse_variant("mmr_off:mmr_lambda=1.0")` 返回浮点 1.0。
- [x] `_parse_variant("rrf_k5:rrf_k=5")` 返回整数 5，不是字符串。
- [x] 不认识的键、缺 `=`、格式缺项的 variant 抛 `ValueError`，错误文本列出可用键。
- [x] 不传 `--variant` 时只跑一组 `baseline:`。
- [x] `ablate` 的每组结果都调用同一个 `_evaluate`，参数原样透传给 `memory_search`（包括 tags / category 为 None 的情况）。
- [x] 报告中 `configs[i]` 含 `name` / `params` / `recall_at_5` / `top1` / `misses` / `median_ms` / `p99_ms` / `abstain_empty` / `abstain_failed` / `results`。
- [x] `run` 重构后报告键和数值不变：同一批假命中下 `recall_at_5`、`top1`、`misses`、`median_ms`、`p99_ms`、`abstain_*` 与旧实现一致。
- [x] `_search` 的 `params=None` 与旧调用等价；传 `params` 时作为关键字参数传给 `memory_search`。
- [x] 题面文件为空时 `ablate` 返回 1 并打印错误，不写报告。
