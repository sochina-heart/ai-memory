# Prometheus 指标与告警

`GET /metrics`、检索/备份计数、图库熔断窗口、告警 webhook。不写 pytest。

- [ ] 未设 `AI_MEMORY_ACCESS_TOKEN` 时，`GET /metrics` 返回 200，`Content-Type` 含 `text/plain` 和 `version=0.0.4`。正文含 `ai_memory_search_duration_seconds`、`ai_memory_search_requests_total`、`ai_memory_backup_failures_total`、`ai_memory_graph_circuit_open`。
- [ ] 设了访问令牌时，不带 Bearer 返回 401；带当前令牌或宽限期内的旧令牌返回 200。`POST /metrics` 返回 405。
- [ ] 一次成功的 `memory_search` 让 `result="ok"` 加 1，并把耗时记进直方图。`note=no_relevant_match` 记为 `result="abstain"`，不记成 `ok`。`ok` 为 false 记为 `result="error"`。
- [ ] 拒答率只看最近最多 50 次成功检索。样本少于 `AI_MEMORY_ALERT_ABSTAIN_MIN` 时不发 `abstain_rate`。达到门槛且比例不低于 `AI_MEMORY_ALERT_ABSTAIN_RATIO` 时发送，载荷没有查询和记忆正文。
- [ ] 单次检索耗时达到 `AI_MEMORY_ALERT_SEARCH_MS` 时发送 `search_slow`。同一告警名在 `AI_MEMORY_ALERT_COOLDOWN_S` 内不重复。
- [ ] 备份抛错或返回失败时 `ai_memory_backup_failures_total` 加 1，并发送 `backup_failure`。成功的备份不加这个计数。
- [ ] `ai_memory_queue_depth` 只在读到数字时出现，标签是 `distill`、`review`、`graphiti`。深度达到 `AI_MEMORY_ALERT_QUEUE_DEPTH` 时发送 `queue_backlog`，并带上队列名。
- [ ] Graphiti HTTP 连续 3 次传输失败或 5xx 后，30 秒内 `run_statements` 不再发请求，返回 `graph_circuit_open`，`ai_memory_graph_circuit_open{graph="graphiti"}` 为 1。401 和查询错误不计这次失败。成功一次后窗口关闭。
- [ ] Graphiti 检索连续失败只把同一指标置 1，不跳过这次调用。投影库熔断仍跳过调用，对应 `graph="projection"`。
- [ ] 未设 `AI_MEMORY_ALERT_WEBHOOK_URL` 时不发告警，`/metrics` 仍可抓。设了 secret 时请求带 `X-AI-Memory-Signature: sha256=`。5xx 会重试，其他 4xx 不重试。
- [ ] 静态页开着时，`/metrics` 仍走到指标路由，不返回 `index.html`。
