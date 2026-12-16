# 压缩前自动存档

`PreCompact` hook 和 `ai-memory archive`。不写 pytest。服务端不读取客户端 token 预算。

- [ ] `hook_event_name` 为 `PreCompact`、`pre-compact` 或 `pre_compact` 时走和 Stop 相同的 transcript 抽取，去重键是 `precompact:<session_id 或路径>`，不覆盖 `stop:` 那条。
- [ ] 没有 transcript、正文不足 120 字、或这个键已经做过时，不调用 `memory_absorb`，进程退出码 0。
- [ ] 调用 `memory_absorb` 时 `provenance_writer` 是 `hook`，`source` 含 `hook:precompact` 或 `cli:precompact`。事实进 staging，并按现有审核范围进 `review_item`。原始 transcript 不入库。
- [ ] 连不上时按 Stop 的规则进 outbox，不让 hook 把客户端退出来卡住。
- [ ] `ai-memory archive --file` 对 `.jsonl` 走 transcript 尾部解析，其他文件按纯文本读最后 20000 字。省略 `--file` 时读 stdin。不足 120 字时打印跳过，退出码 0。
- [ ] Claude Code 和 Codex 的默认安装事件包含 `PreCompact`。WorkBuddy、CodeBuddy、Trae 的默认事件不变。
