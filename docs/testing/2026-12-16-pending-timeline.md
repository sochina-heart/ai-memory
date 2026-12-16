# 记忆演化时间线

`GET /dashboard/timeline` 和仪表盘「检索与图谱 → 演化时间线」。不写 pytest。

- [ ] 没有 Qdrant 时返回 `ok: true`、空 `chains`、`note: qdrant_unavailable`。
- [ ] 私密记忆不进扫描结果。已被取代、已过期、冷藏的行留在版本链里。
- [ ] 链按 `supersedes` / `superseded_by` 排成从旧到新。没有链接的记忆单独成链。
- [ ] 链按最新一版的 `created_at` 从新到旧排。`limit` 默认 40，只接受 1–80。
- [ ] 不传 `as_of` 时，`active` 按现在计算。传入 `YYYY-MM-DD` 时，只改变 `active` / `active_id`，不增删链。
- [ ] `invalid_at` 或 `valid_to` 早于或等于 `as_of` 的版本 `active` 为 false。还没到 `valid_from` 的版本也是 false。
- [ ] `entity` 去掉首尾空白后按正文子串匹配，大小写不敏感。链上任一版匹配就保留整条链，包括不包含这个词的前后版本。超过 80 个字符返回错误。
- [ ] 扫描超过 2000 条时 `truncated` 为 true，并且不再扫后面的 scope。
- [ ] `include_global=false` 且没有 project 时返回和列表一样的 scope 错误。
- [ ] 页面滑块右端是今天，不带 `as_of`。往左拖写成 `as_of=YYYY-MM-DD`。当时有效的卡片高亮，并写出失效时间。
