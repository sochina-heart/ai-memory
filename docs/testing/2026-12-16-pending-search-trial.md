# 检索试调页

仪表盘「检索与图谱 → 试调」。接口仍是 `POST /dashboard/search`，`view` 保持 `search`。`explain` 的通道和拒答已经由 `tests/test_search_explain.py` 覆盖。这里只记页面契约，不写 pytest。

- [ ] `view=trial` 且查询非空时，请求体带 `explain: true`，`view` 仍是 `search`。
- [ ] 六个旋钮都留空时，请求体不带 `rrf_k`、`rrf_w_dense`、`rrf_w_bm25`、`rrf_w_entity`、`mmr_lambda`、`abstain_cosine_min`。
- [ ] 填了合法值才放进请求体：`rrf_k` 为 1–1000 的整数；三个权重为 0–10；`mmr_lambda` 和 `abstain_cosine_min` 为 0–1。`0` 要发出去，不能当成留空。
- [ ] 越界、空格以外的非数字、或 `rrf_k` 带小数时，不发请求，页面说明原因。
- [ ] 试调不把旋钮写进配置。切回「检索」或「简报」时，请求体不带 `explain` 和这些旋钮。
- [ ] 没有查询时试调不发请求，也不改拉简报。
- [ ] 响应有 `explain` 时，页面写出本次生效的 k、三路权重、MMR λ、弃答门槛，并标明用的是页面旋钮还是线上旋钮。
- [ ] `note` 或 `explain.abstain.reason` 为 `no_relevant_match` 时，列表为空，并写明本页最高原始余弦低于门槛。
- [ ] 命中行展示 `explain` 的向量、关键词、实体贡献，以及访问、质量、引用因子和 `reason`。
- [ ] `explain.mmr_dropped` 里的 id 可点开对应记忆。没有丢掉的候选时写明 MMR 没有丢掉。
