# CLI 审核

`memory_review_list`、`memory_review_decide` 和 `ai-memory review`。不写 pytest。

- [ ] `memory_review_list` 默认只看 `pending`，`limit` 只接受 1–50。每行带队列里的 id、状态、工具、项目，以及 `memory_get` 正文的 160 字摘录。队列里没有正文。
- [ ] 某条 `memory_get` 失败时，这一行摘录为空，其余行照常返回。
- [ ] `memory_review_decide` 一条时走单条决定，多条时走批量。`accept` 清 staging 并记 `useful`。`reject` 记 `wrong`，不删点，不写 `invalid_at`。重复同一决定返回 `unchanged`，不再次计数。
- [ ] 没有 id、或决定不是 accept/reject 时返回错误，不改队列。
- [ ] `ai-memory review list` 打出 id、状态和摘录。`review diff <id>` 按从旧到新打出版本链，标出当前版和 `invalid_at`。
- [ ] `review approve` / `review reject` 接受多个 id。`review edit <id> 正文` 只调用 `memory_update`，不自动采纳。
- [ ] 不带子命令且 stdin 是终端时进入逐条循环：`a`/`r`/`d`/`e` 作用于序号，`A` 采纳当前这一页，`q` 退出。不是终端时退出码 2，并提示改用子命令。
