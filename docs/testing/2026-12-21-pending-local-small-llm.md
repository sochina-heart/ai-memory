# 待生成用例：本地小模型 provider（2026-12-21）

功能：在「系统设置 → 应用配置 → 本地小模型」配置可选模型档案（`provider=onnx` 进程内 ONNX 因果模型 KV-cache 解码，适合 100–200MB 级 int8 模型；`provider=openai` 接本地 OpenAI 兼容服务），「运行时开关 → 本地小模型」控制开关、比例、任务列表、超时、回退和最大 token。后台任务经 `rt._llm_summary(..., task=...)` 按比例分流，默认关闭，不替换现网嵌入，也不改变默认检索路径。

## 配置与页面

1. `secret_store.KINDS["small_llm"]` 为多档案、非必填；包含 `provider`（`openai`/`onnx`）、`model`、`base_url`、`model_dir`、`chat_format`（`auto`/`chatml`/`plain`）和 secret `api_key`，均可留空；`catalog()` 正常返回该种类及其 profile。
2. 运行时开关新增字段并全部可选：`small_llm`、`small_llm_ratio`（0–1）、`small_llm_tasks`、`small_llm_timeout_ms`（100–120000）、`small_llm_fallback`、`small_llm_max_tokens`（32–4096）；`catalog()` 的字段视图带标签、分组、范围。
3. 系统页「应用配置 → 本地小模型」可新建/编辑/选择档案，保存后 `apply_live_config("small_llm")` 热生效并通过 `export_environ` 导出 `AI_MEMORY_SMALL_LLM_*` 连接字段，同时刷新 `rt` 全局并 `reset_provider()`；保存失败/非法字段按现有 `SecretError` 返回。
4. 运行时保存 `small_llm*` 字段走 `reload_operator_switches()` 热更新；`AI_MEMORY_SMALL_LLM_TASKS` 合法项去重保序，空值回退默认 `summary,distill,evolve,topic_card,absorb,relink,reflect`，非法值回退默认并 warning；`AI_MEMORY_SMALL_LLM_PROVIDER` 只接受 `openai`/`onnx`；`AI_MEMORY_SMALL_LLM_CHAT_FORMAT` 只接受 `auto`/`chatml`/`plain`。

## 模型 provider

5. `provider=openai` 复用 `OpenAICompatLLM`，传入 `base_url`、`api_key`、`model`、`max_tokens` 和由超时换算的 HTTP timeout；未填 `base_url`/`model` 时 `status()["ready"]` 为 false 且不尝试连接。
6. `provider=onnx` 检查目录内有 `model_int8.onnx` / `model_quantized.onnx` / `model_q4f16.onnx` / `model_q4.onnx` / `model.onnx` 之一和 `tokenizer.json`；缺文件时 `ready=false`、provider 加载失败返回 None，不抛到后台任务；目录实际为 `dist/models-raw/smollm2-135m-instruct-onnx` 时可生成非空文本。
7. ONNX 解码器读取 `config.json` 的 `num_key_value_heads` / `num_attention_heads` / `hidden_size` / `num_hidden_layers` / `max_position_embeddings` 与 `tokenizer_config.json` 的 `chat_template`；按 `past_key_values.*` 输入与 `present.*` 输出配对，首步传 0 长度 past，后续传单 token + 完整 attention_mask + 递增 position_ids；`eos_token_id`、`eos_token`、`pad_token` 纳入停止条件，输出不超过 `max_tokens`，长 prompt 在上下文上限内截断。
8. ChatML 格式化输出 `<|im_start|>system\n...<|im_end|>\n<|im_start|>user\n...<|im_end|>\n<|im_start|>assistant\n`；`chat_format=plain` 使用分段纯文本；`auto` 根据 tokenizer 配置中的 `<|im_start|>` 判断；空 messages 或全空内容不崩溃。
9. `status()` 返回 `enabled`、`provider`、`model`、`base_url`、`directory`、`chat_format`、`ready`、`loaded`、`ratio`、`tasks`、`timeout_ms`、`fallback`、`max_tokens`，不返回 API key；`get_provider(load=False)` 不触发权重加载。

## 路由、回退与指标

10. 默认关闭时 `rt._llm_summary(prompt, system, task=...)` 不调用 `small_llm`，直接走主模型；`task` 为空同样走主模型。
11. 打开后只有 `task` 在 `SMALL_LLM_TASKS` 且按 `task + 模型 + 目录 + 消息前 2000 字` 的 SHA-256 分桶落在 `SMALL_LLM_RATIO` 内才调用小模型；ratio=0 永不路由，ratio=1 全部路由；同一输入结果稳定可复现；未命中时走主模型且不写小模型请求指标。
12. 小模型返回非空文本时直接作为 `_llm_summary` 结果；返回空、超时、busy、异常、provider 未加载时记录对应 outcome，并按 `SMALL_LLM_FALLBACK=true` 回退主模型；`SMALL_LLM_FALLBACK=false` 时抛出 RuntimeError 且不调用主模型。
13. 后台任务透传 task：`summary`、`distill`、`evolve`、`topic_card`、`absorb`、`relink`、`reflect`、`query_rewrite`、`brief_compress`、`skill_draft`；各任务在默认开启路由时按默认任务列表决定是否可分流。
14. `/metrics` 输出 `ai_memory_small_llm_requests_total{task,outcome}`（ok/empty/timeout/busy/error/unavailable）和 `ai_memory_small_llm_fallbacks_total{task}`，标签稳定；`memory_health()` 与 `health_report.build()` 带 `small_llm` 状态，状态读取异常时退回 `{"enabled": false}` 或错误字段。
15. 并发调用时 ONNX/OpenAI 小模型通过 `onnx_support.BoundedRunner` 串行，一次调用超时后后续并发立即回退主模型而不阻塞请求线程。