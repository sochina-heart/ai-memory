# 待生成用例：查询改写评测与定时、技能草稿增强、简报压缩质量（2026-12-21）

功能：把查询改写评测从手动脚本接到报表页和定时任务（`app/rewrite_eval.py`、`scripts/eval-rewrite.py`、`GET/POST /dashboard/rewrite-eval`）；技能草稿可选 LLM 增强（`app/skill_drafts.py`）；`memory_brief` 压缩质量评测与指标（`app/brief_eval.py`、`scripts/eval-brief-compress.py`、`GET /dashboard/brief-compress-eval`、`/metrics`）。所有新配置进入运行时开关的「技能草稿」和「定时任务」等分组，评测强制关闭产品改写，不修改记忆或默认检索路径。

## 查询改写评测与定时任务

1. `app.rewrite_eval.run()` 共享给 CLI、报表页和定时任务：缺题面、没有可用 `question`/`id` 或空题面时返回 `ok=false` 且不调用模型；强制 `QUERY_REWRITE=false`，结束后恢复原值。
2. 评测逐题运行 baseline、`rewrite`、`hyde`、`multi`；对库外弃答题同样统计返回非空的数量；报告含 `meta`、`summary.baseline`、`summary.modes` 和逐题 `results`，写入 `data/rewrite/rewrite-*.json` 与 `latest.json`。
3. `limit` 截断题面并对弃答题做 5–10 题封顶；`modes` 过滤为 `rewrite`/`hyde`/`multi`；非法策略、空策略或题面文件缺失时 CLI 返回非零。
4. 改写超时/异常/无结果时 fallback 到原查询结果并计入 `rewrite_fallbacks`，单题失败不中止整轮；指标计算与 baseline 对比一致，`delta` 可为负。
5. `GET /dashboard/rewrite-eval` 返回 `running`、`error`、`report`、`meta`、`summary`、`results`、`enabled`、`interval`、`limit`、`modes`、`reports`、`history`；`POST` 的 `action=run` 启动后台评测，运行中返回 409；未知 action 返回 400。
6. 后台 worker 完成或失败后写 `data/rewrite/state.json`、`schedule_state` 记录和 `_LAST`；无题面时 `maybe_due()` 记一笔失败记录并推进时间；开关关闭、运行中或未到期不启动。
7. 定时任务 `rewrite_eval` 接入 `scheduler.JOBS`、`run_due()` 和 `_SCHEDULE_JOBS`；默认关闭，`maybe_due()` 遵守 `AI_MEMORY_REWRITE_EVAL_INTERVAL` 与错峰；`GET /dashboard/schedules` 可保存开关、间隔、题数和策略并通过 `apply_live_config("runtime")` 热生效。
8. 系统页「定时任务」字段绑定 `AI_MEMORY_REWRITE_EVAL`、`_INTERVAL`、`_LIMIT`、`_MODES`；策略字符串只保留合法项，非法值回退全部策略并写 warning。
9. 页面「智能诊断 → 改写评测」显示题数、baseline、各策略 delta、p50/p95、弃答误返回、回退和逐题表；运行中按 5 秒轮询并禁用按钮，无报告时提示可运行；只读不写记忆。

## 技能草稿增强

10. `AI_MEMORY_SKILL_DRAFT_LLM=false` 时输出与旧行为逐字一致：`confirmed: false\nsource_id: <id>\n\n<原文>\n`，不调用模型；已有 `confirmed: true` 文件保持不动。
11. 打开增强后调用 `rt._llm_summary`，成功时草稿头仍由代码写死 `confirmed: false` + `source_id` + `generated_by: llm`；模型输出里的 `confirmed`/`source_id`/`generated_by` 行被剔除，代码围栏被去掉，正文截断到 4000 字；失败、超时、空输出回退原文草稿且仍写文件。
12. `AI_MEMORY_SKILL_DRAFT_DIR` / 运行时 `SKILL_DRAFT_DIR`、`AI_MEMORY_SKILL_DRAFT_MIN` / 运行时 `SKILL_DRAFT_MIN` 优先级正确；页面字段校验范围（超时 100–60000、最少次数 1–100）。
13. 响应仍只包含 `ok`/`count`/`ids`/`elapsed_ms`，不返回正文；活动日志不含正文；不调用 `memory_add`、不改 Qdrant。

## 简报压缩质量评测与指标

14. `app.brief_eval.run()` 从 live brief 取 memories 和 core，强制 `BRIEF_COMPRESS=true`、缓存 TTL=0，按 `budget=1` 触发压缩；没有 memories 返回错误，读取失败不抛异常。
15. 报告含 `summary.items`、`compressed_items`、`total_before_chars`、`total_after_chars`、`compression_ratio`、`tokens_before/after`、`key_tokens_total/kept`、`key_retention`、`items_full_key_retention`、`fallback`、`core_unchanged`、`elapsed_ms`、`model`，以及逐条 before/after、关键 token 和保留率；写 `data/brief-compress/brief-*.json` 与 `latest.json`。
16. 关键 token 提取包含数字/版本/百分比、路径、带分隔符的标识符和大写代码；压缩后大小写不敏感匹配；无关键 token 时 retention 为 1.0；未压缩或模型失败时 `fallback=true`，但 `core_unchanged` 始终为 true。
17. `scripts/eval-brief-compress.py` 参数 `--project`、`--limit`（1–30）、`--budget`、`--timeout-ms`、`--report` 生效；`GET /dashboard/brief-compress-eval` 返回 `enabled`、`timeout_ms`、`cache_ttl`、`latest` 摘要、`items`、`reports`。
18. `/metrics` 输出 `ai_memory_brief_compress_requests_total{outcome}`（ok/fallback/busy/timeout/error）、`ai_memory_brief_compress_duration_seconds_sum/count`、`ai_memory_brief_compress_cache_total{result}`、`ai_memory_brief_compressed_items_total`；缓存命中/未命中只在 TTL>0 时计数，压缩失败或没有变短时 items 不增加。
19. 页面「智能诊断 → 简报压缩」显示压缩开关、条目、压缩数、字数比、关键标识保留率、核心槽未变、耗时、回退和逐条对比表；无报告时提示运行脚本；只读。
20. 系统页「简报压缩」「技能草稿」分组字段保存后热生效；`AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL` 为 0 时缓存直接跳过且不记录缓存命中/未命中。