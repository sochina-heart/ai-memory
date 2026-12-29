# 待生成：技能草稿按成功次数或检索次数入选

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码，也不在本文件里写 pytest。解释器是 `.venv/bin/python`。不连真 Qdrant，不调嵌入或对话模型，不读仓库 `data/`。已有 `tests/test_skill_drafts.py` 里按 `success_count` 入选、失败次数拦截、确认文件不覆盖的用例不要重写。

建议落点：`tests/test_skill_drafts.py`。

- [ ] `success_count=0`、`fail_count=0`、`access_count=3` 的 workflow 会写出草稿。
- [ ] `success_count=0`、`fail_count=0`、`access_count=2` 的 workflow 不写草稿。
- [ ] `success_count=3`、`fail_count=0`、`access_count=0` 的 workflow 仍写出草稿。
- [ ] `access_count=5` 但 `fail_count=1` 的 workflow 不写草稿。
- [ ] `AI_MEMORY_SKILL_DRAFT_MIN=4` 时，`access_count=3` 不写，`access_count=4` 写出。
- [ ] 隐藏的 workflow 即使 `access_count` 达到门槛也不写草稿。
