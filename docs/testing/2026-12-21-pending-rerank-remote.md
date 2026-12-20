# 待生成用例：远程重排 provider（MoArk / 阿里云 DashScope）（2026-12-21）

功能：`rerank` 配置种类（模型与存储 → 重排）与运行时开关 `rerank_provider`（`onnx` / `moark` / `dashscope`）、`rerank_timeout_ms`；远程请求按每批最多 24 条候选分片；`scripts/eval-rerank.py --model-dir` 留空时按当前配置选择本地 ONNX 或远程 provider。

1. `secret_store.KINDS["rerank"]` 包含 `model`、`base_url` 和 secret `api_key`（可选），`_secret_required` 允许空密钥；ModelsPage 可按 RERANK 类型新建/编辑/测试连接（测试走 `/models`），ConfigPage 不重复显示。
2. 运行时字段 `rerank_provider`（choices `onnx`/`moark`/`dashscope`）和 `rerank_timeout_ms`（100–60000，默认 15000）保存热生效，清空 `local_rerank` 服务缓存并刷新 `rt` 全局；保存 `rerank` 档案同样热生效并导出 `AI_MEMORY_RERANK_*`。
3. `MoArkRerankModel` 向 `{base_url}/rerank` POST `{model, query, documents}`，带 `Authorization: Bearer`、`Content-Type`、`X-Failover-Enabled`；响应解析 `results` 或 `data` 的 `{index, relevance_score|score}`，按 index 映射回候选顺序；文档超过 24 条时拆成多请求且每请求 documents ≤24。
4. `DashScopeRerankModel` 向配置的 DashScope endpoint POST `{model, input:{query, documents}, parameters:{return_documents:false}}`，解析 `output.results` 的 `{index, relevance_score}`；HTTP 错误提取 `code/message`，空结果/无可用分数时抛出并让上层回退。
5. `local_rerank.get_service()` 按 provider 缓存：`moark`/`dashscope` 使用 `RERANK_BASE_URL`/`RERANK_MODEL`/`RERANK_API_KEY`（key 缺失时 ready=false 且不加载），`onnx` 继续使用本地目录/线程/截断参数；`create_eval_model()` 在 `--model-dir` 为空时按 provider 构建远程模型，配置不完整时返回明确错误。
6. `scripts/eval-rerank.py` 报告 `meta.provider` 与 `meta.model`；本地 ONNX 和阿里云 `qwen3.7-text-rerank` 评估报告写入 `data/rerank/`，`rerank_ms` 只测评分阶段，不影响 `memory_search` 默认关闭路径。
7. 阿里云 token 订阅计划无 rerank 模型、按量付费 key 可调用 `qwen3.7-text-rerank`；MoArk 402/401 等失败均被 `BoundedRunner` 捕获并回退原 RRF 顺序，不使检索报错。