# 待生成：技能草稿列表与详情

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码，也不在本文件里写 pytest。解释器是 `.venv/bin/python`。不连真 Qdrant，不调嵌入或对话模型，不读仓库 `data/`。已有 `tests/test_skill_drafts.py` 里生成草稿、确认文件不覆盖、响应不含正文的用例不要重写。`tests/test_skill_draft_schedule.py` 里审核页仍直接调用 `memory_skill_drafts` 的断言不要改掉。

建议落点：`tests/test_skill_drafts.py`，仪表盘路径可补在同一文件。

- [ ] 目录里有未确认草稿时，`list_drafts` 返回 `id`、`source_id`、`confirmed=false`、摘要和更新时间，不返回正文。
- [ ] 已确认草稿的 `confirmed` 为 true。
- [ ] `read_draft` 返回去掉 `confirmed` / `source_id` 头之后的正文。
- [ ] 非法 id 返回 400，不存在的 id 返回 404。
- [ ] `GET /dashboard/skill-drafts` 的 `methods_for` 为 `GET, OPTIONS`；`/dashboard/skill-drafts/<id>` 为 `GET, POST, OPTIONS`；带斜杠的 id 不提供。
- [ ] 审核页「技能草稿」用表格列出摘要、状态和「查看」，不再把 UUID 整列铺开。
- [ ] 点「查看」打开详情，能看到草稿正文。
