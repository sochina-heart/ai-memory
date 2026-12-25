# 待生成：应用配置页的分权限令牌

本清单只列还没写进 `tests/` 的行为。生成用例时不要改产品代码，也不要在本文件阶段写 pytest。解释器 `.venv/bin/python`。假对象沿用 `tests/fakes.py` 的 `World`，把 `rt.BACKUP_HISTORY_DB` 指到 `tmp_path`，并隔离 `AI_MEMORY_SECRETS_PATH` / `AI_MEMORY_SECRETS_KEY_FILE` / `AI_MEMORY_SECRETS_OVERLAY`。不连真 Qdrant，不调真对话模型，不读仓库 `data/`。已有后端覆盖在 `tests/test_scoped_tokens.py`，不要重写那些用例。

建议落点：前端契约可读 `web/src/pages/ConfigPage.tsx`、`web/src/components/ScopedTokensPanel.tsx`、`web/src/api.ts`、`web/src/route.tsx`。后端签发、列表、轮换、撤销继续用现有 `tests/test_scoped_tokens.py`。

- [ ] `ConfigPage` 的应用配置表里，「分权限令牌」和「访问令牌」一样占一行，操作列是「查看」。种类表下方不再铺开令牌列表。
- [ ] 点「分权限令牌」的「查看」后弹出窗口，窗口标题是「分权限令牌」。签发、刷新、空列表「还没有分权限令牌。」都在这个窗口里。
- [ ] 页面文案不出现接口路径。权限显示「只读 / 可写」，范围显示「全部 / 某个项目 / 仅全局」。
- [ ] 签发对话框含权限、范围、到期（可留空）、备注（可留空）；范围为某个项目时才出现项目输入。
- [ ] 签发或轮换成功后弹出明文，带复制；关闭后列表不再出现明文。
- [ ] 可用令牌有「轮换」和「撤销」；宽限中的旧令牌仍可「撤销」，不能再「轮换」；已撤销且宽限结束的行没有这两个按钮。
- [ ] 撤销走确认框，确认文案含「马上失效」。
- [ ] `web/src/api.ts` 能列出、签发、轮换、撤销分权限令牌。
- [ ] 系统设置搜索词含「令牌」和「分权限」。
- [ ] 分权限令牌调用管理接口得到 forbidden；管理员令牌可以列出。
