# 待生成：客户端 AI 回路补齐

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码，也不在本文件里写 pytest。解释器是 `.venv/bin/python`。不连真 Qdrant，不调嵌入或对话模型，不读仓库 `data/`。已有 `tests/test_gap_questions.py`、`tests/test_skill_drafts.py`、`tests/test_fact_audit.py`、`tests/test_cli.py`、`tests/test_runtime_switches.py`、`tests/test_onnx_observability.py` 里与开关默认值、草稿生成、事实校验子串核对相关的用例不要重写。

建议落点：`tests/test_gap_questions.py`、`tests/test_skill_drafts.py`、`tests/test_fact_audit.py`、`tests/test_cli.py`，以及新建 `tests/test_graph_ask.py`、`tests/test_nli_guard.py`、`tests/test_absorb_workflow.py`。

- [ ] `AI_MEMORY_GAP_QUESTIONS_CLIENT` 关闭时 `memory_gap_questions` 返回 `enabled=false` 且问题为空，不写记忆。
- [ ] 开关打开后只返回最新清单里通过凭证和 PII 检查的问题，`limit` 默认 5、上限 8。
- [ ] 客户端 `ask_gaps=false` 时 SessionStart 仍只注入 core 三槽。
- [ ] 客户端 `ask_gaps=true` 且服务端打开客户端提问时，SessionStart 在 core 之后附带最多 3 个问题；服务端关闭或调用失败时不附带，也不挡住 core 注入。
- [ ] 未确认草稿 `POST /dashboard/skill-drafts/<id>` 的 `publish` 被拒绝。
- [ ] 确认后重新生成不覆盖该文件；取消确认后可以再次被重新生成覆盖。
- [ ] 发布只把已确认草稿写到发布目录；`memory_skill_published` 列出已发布 id 和正文。
- [ ] CLI `skill-pull --dir` 默认不覆盖已有同名文件；`--force` 才覆盖。
- [ ] `AI_MEMORY_FACT_AUDIT_NLI` 关闭或模型文件缺失时，事实校验仍走对话模型。
- [ ] NLI 标签 `unsupported` 判为 contradiction，不因包含 `support` 被当成 entailment。
- [ ] NLI 给出 `unsupported` 或低分时只标疑点并进审核队列，不改正文、不删除。
- [ ] `AI_MEMORY_GRAPH_ASK` 关闭时 `memory_graph_ask` 明确返回 disabled，不写记忆。
- [ ] 打开后答案的 `citations` 只能是本次提供的记忆 id；图不可用时仍可用检索命中作答。
- [ ] Graphiti 可用时，第一跳相关记忆的正文再查一次图，作为第二跳。
- [ ] `AI_MEMORY_ABSORB_WORKFLOW` 关闭时 absorb 行为与现在一致。
- [ ] 开关打开且会话不像失败时，抽出带步骤的 `category=workflow`，hook 写入进 staging。
- [ ] 失败会话不抽 workflow；没有事实但开关打开时仍尝试抽 workflow。
- [ ] 审核页技能草稿列表和详情能确认、取消确认、发布已确认草稿。
