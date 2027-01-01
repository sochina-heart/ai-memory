# 待生成：作用域字段改名为 scope_id

只列还没写进本仓库测试目录的行为。对应需求见 [docs/plans/2027-01-01-scope-id-rename.md](../plans/2027-01-01-scope-id-rename.md)。生成用例阶段不改产品代码。解释器用 `.venv/bin/python`。不连生产记忆服务，不改正式集合。已有按 `user_id` 分桶的检索、写入、审核、保留规则用例，改名后要改断言字段，不要另起一套无关覆盖。建议落点：存储与检索 `tests/test_store.py`、`tests/test_ai_memory_reads.py`、`tests/test_ai_memory_writes.py`；审核与缺口 `tests/test_review_queue.py`、`tests/test_search_gap.py`；迁移脚本若新增则单列测试文件。产品代码尚未落地，现在不提前写测试代码。

- [ ] 新写入的 global / 项目 / 组记忆 payload 主字段是 `scope_id`，值与原来的作用域键相同
- [ ] 只有旧字段 `user_id` 的点仍能按原作用域检索和列出
- [ ] `scope_id` 与 `user_id` 同时存在且相同，按 `scope_id` 处理
- [ ] 两个字段都缺失时仍落到 `global`
- [ ] 两个字段都在但值不同时不静默选用
- [ ] 审核、缺口、保留规则可用 `scope_id` 筛选；过渡期 `user_id` 参数结果相同
- [ ] 页面该列不再显示为「用户」
- [ ] 导入只含 `user_id` 的旧导出文件仍能恢复作用域
- [ ] 迁移 dry-run 不改点、不改表
- [ ] 确认迁移后抽查三类作用域的 `scope_id` 等于迁移前的 `user_id`，同一查询命中不变
