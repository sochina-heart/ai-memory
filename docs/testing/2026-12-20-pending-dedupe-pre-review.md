# 待生成用例：近重 AI 预审（2026-12-20）

功能：审核页「可合并」的 `AI 预审`。读取 `dedupe_candidate` 待审对和 Qdrant 正文，调用当前对话模型给出 `merge` / `dismiss` / `review` 建议，只写 `data/dedupe/pre-review-*.json` 与 `pre-review-latest.json`，不修改记忆或候选行。

## 待补用例

1. `app.dedupe_review.run()`：fake Qdrant + fake LLM 返回合法 JSON 时，写入报告并返回 `merge` / `dismiss` 计数；候选行状态保持 `pending`。
2. 模型返回带代码围栏或前后说明的 JSON 时可解析；非法 JSON、缺少 `action`、`merge` 缺少合法 `keep` 时退回 `review`，不抛异常。
3. 模型建议合并会失效核心槽或受保护记忆时，退回 `review`，`keep_id` 为空。
4. 一侧 point 缺失、隐藏或没有正文时，该对记为 `review` 并带错误码，其余对继续处理。
5. 模型调用抛出异常时，该对记为 `review` 且带异常类型，批任务继续并记录日志。
6. 没有待审对时不调用模型，报告 `pending=0`；`QDRANT_CLIENT` 为空时 `start()` / `run()` 返回明确错误。
7. `start()` 在后台线程运行；运行中再次 `start()` 返回「预审进行中」；`snapshot()` 合并运行状态与磁盘最新报告。
8. `GET /dashboard/dedupe-candidates` 返回 `pre_review` 快照；`POST` 的 `action=pre_review` 启动预审并把结果映射为 200 / 400。
9. 报告写入失败时仍返回建议且页面可用，不因日志目录不可写导致 worker 卡死。
10. `DedupePanel` 显示「AI 预审」按钮、运行中禁用与轮询、每条候选的建议文案（合并保留左侧/右侧、忽略、需人工）以及模型/时间摘要；不出现自动提交合并的路径。