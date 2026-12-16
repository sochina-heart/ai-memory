# 分权限令牌

本实例的只读令牌、范围、过期和轮换。不写 pytest。环境变量里的访问令牌仍是管理员。

- [ ] `memory_token_create` 只接受 `role=read|write` 和 `scope=all|project|global`。`scope=project` 必须带能解析的项目；其他 scope 带了 `project` 就拒绝。`expires_at` 不是 ISO-8601，或已经过去，就拒绝。成功时响应有一次明文 `aim.<id>.<secret>`，列表和日志里没有这段明文。
- [ ] 库里只存哈希。哈希对不上、id 不存在、已过期，都当坏令牌，HTTP 返回 401。
- [ ] 没设 `AI_MEMORY_ACCESS_TOKEN` 时，HTTP 仍按原来的方式放行，不要求分权限令牌。设了管理员令牌时，非管理员令牌不能调用 `memory_token_create`、`memory_token_rotate`、`memory_token_revoke`、`memory_token_list`。
- [ ] 只读令牌可以 `memory_search`、`memory_get`、`memory_list`、`memory_brief`、`memory_history`、`memory_health`、`memory_review_list`。`memory_add`、`memory_update`、`memory_delete`、`memory_review_decide` 返回 `forbidden`。
- [ ] 项目令牌不带 `project` 时，调用被收成该项目。`include_global` 即使传了 true 也会改成 false。带了别的项目或 `group` 返回 `forbidden`。按 id 读到别的项目的点也是 `forbidden`。
- [ ] global 令牌带了非空项目返回 `forbidden`。它不能把记忆写进项目。
- [ ] 范围为 all 的可写令牌可以改记忆，仍不能签发令牌，也不能当管理员改配置。备份、导入、导出、删整个 scope 只允许管理员令牌。
- [ ] `memory_token_rotate` 返回新明文，旧令牌在 `grace_until` 前仍通过校验，默认 24 小时。`grace_hours` 超出 1–168 拒绝。新令牌沿用原来的角色、范围和 `expires_at`，不把过期时间往后推。已经撤销的 id 不能再轮换。
- [ ] `memory_token_revoke` 后立刻 401，即使还在原来的宽限窗口里。
- [ ] 仪表盘 `GET /dashboard/tokens` 列表、`POST /dashboard/tokens` 创建、`POST /dashboard/tokens/rotate`、`POST /dashboard/tokens/revoke` 与上面的工具相同。项目令牌访问 `/dashboard/config`、`/metrics`、`/activity/api` 得到 403。范围为 all 的令牌可以抓 `/metrics`。
- [ ] 进程内直接调用、没有设置本次请求的 grant 时，行为与加上分权限之前相同。
