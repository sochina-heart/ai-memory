# 待生成用例：ONNX 观测、查询改写、简报压缩（2026-12-21）

功能：第 4、5 项的观测收尾（预热、健康检查、Prometheus 指标、评测结果页），以及默认关闭的查询改写和 `memory_brief` 压缩。新配置全部进入「系统设置 → 应用配置 → 运行时开关」的「本地模型」「查询改写」「简报压缩」分组；查询改写离线评测与消融脚本为 `scripts/eval-rewrite.py`，`tests/` 里的套件本次不改。

## ONNX 预热、健康检查、指标与评测页

1. `onnx_support.BoundedRunner.stats()` 记录 `calls` / `ok` / `busy` / `timeout` / `error` / `last_ms` / `avg_ms`；前一轮未结束时下一次调用立即返回 None 并计入 `busy`；超时仍返回 None 且不阻塞调用线程。
2. `local_rerank.warmup()` 在开关关闭、目录为空或模型缺失时返回状态且不抛异常；开关打开、模型就绪时加载模型并跑一次极小输入，`status()["warmup"]["ok"]` 为 true，`loaded=true`，`stats.calls` 增加；模型加载失败时 `warmup.ok=false` 且带错误码。
3. `injection_guard.warmup()` 与 `status()` 覆盖写入/检索两个独立开关、阈值、高风险阈值、模型就绪、已加载、预热结果和调用统计；模型缺失或开关全关时服务不加载也不抛异常。
4. 服务启动线程调用 `onnx_status.warmup_all()`；`apply_live_config("runtime")` 保存 ONNX 开关后触发后台预热；预热失败只写 warning，不影响服务启动或保存成功。
5. `memory_health()` 返回 `onnx.rerank`、`onnx.injection` 和 `onnx.enabled`，不含模型正文或权重路径之外的文件内容；`health_report.build()` 也带 `onnx`；状态读取失败时 `health_report` 退回 `{"enabled": false}`。
6. `/metrics` 在调用后输出 `ai_memory_onnx_requests_total{kind,outcome}`、`ai_memory_onnx_duration_seconds_sum/count{kind}`、`ai_memory_injection_flagged_total{stage,risk}`；标签值按字典序稳定输出，特殊字符转义；未调用时不输出空的请求/逾期序列也不影响原有检索指标。
7. `injection_guard.record()` 成功写入后增加对应 `stage` / `risk` 的 flagged 计数；SQLite 写失败时不增加指标也不向调用方抛错。
8. `onnx_eval.snapshot("rerank" | "injection")` 读取 `data/<kind>/latest.json` 与历史报告，返回状态、`has_report`、`latest`、`history`；缺少目录或报告 JSON 损坏时返回空报告而不抛异常；历史只返回摘要元数据且按文件名倒序，最多 50 份。
9. `GET /dashboard/rerank-eval`、`GET /dashboard/injection-eval` 返回同一结构；非 GET 方法或非法路径不可用，非管理员项目令牌按现有诊断页规则拒绝。
10. 页面「智能诊断 → 重排评测 / 注入评测」显示开关、模型就绪、已加载、预热结果、调用/回退计数、最近/平均耗时；有报告时显示摘要、逐题或样例明细和历史；无报告时提示运行对应脚本；页面只读。

## 查询改写（默认关闭）

11. `query_rewrite.rewrite_queries()` 先调用 `rt.screen_secret`；脱敏后正常查询才送模型，`reject` 时不调用模型直接返回 None；空白查询和非法模式分别返回 None / 回退 `rewrite`。
12. 三种策略的解析：`rewrite` 取第一行并去引号/围栏；`hyde` 合并空白并截断到 1200 字；`multi` 优先解析 JSON 数组，非法 JSON 时按行解析并去重，条数不超过配置上限；模型返回空、超时、异常时返回 None。
13. `memory_search` 在 `AI_MEMORY_QUERY_REWRITE=false` 时直接走原函数，结果结构、耗时和 `query` 字段与改动前完全一致，不调用改写。
14. 打开开关后，只有首次结果为空、`note=no_relevant_match`、或按现有 `AI_MEMORY_GAP_COSINE_MIN` / `AI_MEMORY_GAP_RRF_MIN` 判定为 empty/low_score 缺口时才调用改写；正常命中的查询不调用模型、不增加 `rewrite` 字段；默认关闭路径不带 `rewrite` 字段。
15. 改写成功且二次检索有结果时返回二次结果，`query` 保持原查询，`rewrite={mode,applied:true,elapsed_ms,queries}`，`timing` 日志含 `rewrite_ms`；只计一次 `memory_search` 活动和指标（延迟的初始/二次检索不重复写活动）。
16. 改写失败、超时、脱敏 reject、二次检索无结果或异常时回退原查询结果，`rewrite.applied=false` 且带 `elapsed_ms`；不改变原结果顺序、弃答门槛和字段。
17. `mode=hyde` 用生成的假设片段作为二次查询；`mode=multi` 用原查询加变体分别检索，按 RRF 合并按 id 去重并截断到 `limit`，保留原查询字段、移除子结果的 `related`，再次走文本预算裁剪。
18. 改写调用共享有界 runner：前一次未结束时的触发直接回退原查询；改写请求和响应不写进活动日志正文；凭证拒绝时不会泄露查询。
19. `scripts/eval-rewrite.py` 对题面文件跑 baseline、`rewrite`、`hyde`、`multi` 消融，逐题记录两种排名、延迟、是否回退，以及库外弃答题被返回的数量；写 `data/rewrite/rewrite-*.json` 与 `latest.json`，强制关闭产品改写避免双重改写；缺题面返回非零且不连模型。
20. 系统页「查询改写」分组字段保存后热生效：`AI_MEMORY_QUERY_REWRITE`、`_MODE`、`_COUNT`、`_TIMEOUT_MS` 进入环境并由 `reload_operator_switches` 更新；非法模式保存前被字段校验拒绝，越界整数/超时被拒绝。

## `memory_brief` 压缩（默认关闭）

21. `AI_MEMORY_BRIEF_COMPRESS=false` 时 `memory_brief` 完全不调用压缩模块，输出、`truncated`/`omitted`、缓存与改动前一致。
22. 打开后，只有 `memories` 文本总 token 超过本次 `max_tokens` 预算才调用模型；未超预算时不调用模型、不写压缩缓存、不带 `compressed` 字段。
23. 模型返回合法 `{"items":[{"id","summary"}]}` 时只替换更短的条目，保留 id/顺序/其他字段，条目带 `compressed: true` 与 `compressed_from_chars`，响应带 `compressed: true`；`core` 槽原文、顺序和数量完全不变。
24. 模型返回非法 JSON、缺 `items`、空摘要、未知 id、超时或抛异常时回退原始条目并继续由 `_present_brief` 做规则预算裁剪；不会把未压缩内容丢弃或报错。
25. 压缩缓存按模型名、来源 id/正文摘要和预算构造 key；同一输入在 TTL 内命中缓存不调模型，TTL 为 0 时禁用缓存；不同预算或正文变化不命中；缓存上限为 256 且淘汰最旧项。
26. 压缩后仍超出预算时由 `_present_brief` 继续按原规则裁剪；`count`/`total`/`truncated`/`omitted` 与最终条目一致；`memory_brief` 返回仍带 `elapsed_ms`。
27. 系统页「简报压缩」分组字段 `AI_MEMORY_BRIEF_COMPRESS`、`_TIMEOUT_MS`、`_CACHE_TTL` 可保存并热生效；`AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL=0` 和负数边界校验正确。