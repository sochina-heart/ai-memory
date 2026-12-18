# 召回造题：取样与限流重试

不要在这份清单里写 pytest。落到 `tests/test_eval_generate_script.py`。解释器用 `.venv/bin/python`。不连 Qdrant，不调嵌入或对话模型，不读仓库 `data/`。造题与落盘继续用现有假对象。

`scripts/eval-recall.py` 的 `_candidates` 先要求 `kind=fact`，再调用 `ai_memory_runtime._skip_for_retrieval`。暂存、已隐藏（含已取代和过期）、冷存储、私有记忆不进样本。没有 `payload` 的行把整行交给同一函数，现有假样本仍能造题。`_ask` 的 429/5xx 看异常自己的 `status_code`，没有就看 `response.status_code`。其它错误仍然立刻抛出。空回复返回空串，不因 `splitlines()` 抛 `IndexError`。

- [ ] 暂存（`staging` 为真）、`superseded_by` 非空、已过期、`storage_tier=cold`、`sensitivity=private` 的 fact，长度在 30–600 之间，也不进入 `_candidates`。
- [ ] 同样长度的普通 fact 仍按项目分层进入样本。
- [ ] `httpx.HTTPStatusError` 只有 `response.status_code == 429`（异常对象上没有 `status_code`）时，`_ask` 会睡觉再试，而不是第一次就抛出。5xx 同样重试。
- [ ] 400 这类其它状态码第一次就抛出，不重试。
- [ ] 模型返回空串时 `_ask` 返回空串。
