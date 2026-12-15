# 缺口形状与审核「不进检索」待生成测试（2026-12-13）

功能改动不写测试代码。需要覆盖的行为记在本文件，由其他 AI coding 生成 `tests/`。建议落在 `tests/test_search_gap.py` 与 `tests/test_review_queue.py` 的既有文件里，或新建 `tests/test_gap_shape.py`。解释器 `.venv/bin/python`，用临时 SQLite，不连真 Qdrant，不调模型。

## 一、缺口行的形状字段

查询被凭证脱敏整段拒掉时，`retrieval_gap` 不再只有空查询和 `redacted=1`，还写三列：`query_state`（`stored` / `redacted` / `rejected`）、`query_len`（原文字数）、`query_flags`（`cjk` / `url` / `path` / `code` / `digits`，逗号分隔）。三列都不含原文。

- [ ] `screen` 返回空串和 `redacted=True`、原文非空时，`query_state=rejected`，`query_len` 是原文长度，`query` 为空。
- [ ] `screen` 返回替换后的非空文本且 `redacted=True` 时，`query_state=redacted`，库存替换文本。
- [ ] `screen` 原样返回且 `redacted=False` 时，`query_state=stored`。
- [ ] `screen` 抛异常时按 `rejected` 记录，检索调用本身不失败（与既有 `test_observe_screens_query_and_survives_screen_error` 同一路径）。
- [ ] 中文查询记 `cjk`；含 `https://` 或 `www.` 记 `url`；含盘符、`/a/b`、`~/x` 这类记 `path`；含反引号、`select`、`def`、`::` 记 `code`；含三位以上连续数字记 `digits`。多个可同时出现，顺序固定为上述五项的先后。
- [ ] `record` 直接调用、不传新参数时，落库为 `stored` / `0` / 空串，旧调用点不受影响。
- [ ] `query_state` 不在三个值里时按 `stored` 落库。

## 二、列表与过滤

- [ ] `gap_log.listing` 的 `query_state="rejected"` 只返回这类行；未知值忽略、不报错。
- [ ] 每行返回 `query_state`、`query_len`（整数）、`query_flags`（字符串数组，空串给空数组）。
- [ ] `GET /dashboard/search-gaps?state=rejected` 过滤生效；`state` 不是小写标记时 400；`state` 长于 16 字符时 400。

## 三、旧库迁移

`sqlite_store.connect` 对旧表结构补列并回填。

- [ ] 旧 `retrieval_gap`（无三列）打开后三列存在，默认值分别是 `stored` / `0` / 空串。
- [ ] 迁移时 `redacted=1` 且 `query` 为空的行回填成 `rejected`；`redacted=1` 且 `query` 非空的行回填成 `redacted`；其余留 `stored`。
- [ ] 迁移时 `query_len` 按 `length(query)` 回填。
- [ ] 已经是新结构的库再打开一次不重复 ALTER、不覆盖已有值。

## 四、审核队列 `enters_search`

- [ ] `enqueue(..., enters_search=False)` 落库为 0，默认调用落库为 1。
- [ ] 命中已存在的 `memory_id` 且 `refresh=True` 时，`enters_search` 跟着新值更新；`refresh=False` 时不动。
- [ ] `get` 与 `listing` 都返回布尔 `enters_search`。
- [ ] 日终摘要写入时（`_queue_review` 走 `payload.source=daily_summary`）得到 `False`；distill、evolve、absorb 得到 `True`。
- [ ] 旧 `review_item` 表缺列时打开后补 `enters_search`，默认 1，且 `tool='summary'` 的旧行回填为 0。

## 五、验收口径

- 正式环境复测：`GET /dashboard/search-gaps?state=rejected` 能列出 12-12 那 5 条，`query_len` 非零、`query_flags` 非空；`GET /dashboard/review-queue?tool=summary` 的 4 条带 `enters_search=false`。
- 审核页对这几行显示「不进检索」标签，采纳提示改成「已采纳，计入一次有用反馈。日终总结不进默认检索。」
