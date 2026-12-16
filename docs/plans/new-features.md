# 还没做的功能

截至 2026-12-16。这里只记还没做的产品功能，尚未排期。落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

## 优先推荐

### 3. 评测回归自动化

- 需求：把 `scripts/eval-recall.py` 接入定时任务，改动检索或配置后自动运行并记录结果；将 `memory_feedback` 的负反馈累积成回归题；仪表盘展示 recall@5 / top1 趋势。
- 约束：沿用 `docs/testing/eval-history.md` 的协议和基线，不更换嵌入模型。
- 2026-12-16 明确先不做这一项。

## 第二批

### 10. 上下文压缩前自动存档

- 需求：给 Codex / Claude Code 提供 hook 或 CLI 包装，在上下文压缩或会话退出前把当前关键决定摘要写入 `staging`，再由审核队列确认。
- 约束：不改变服务端看不到客户端 token 预算这一前提。

### 11. CLI 交互式审核和管理

- 需求：终端内支持 `list / search / diff / approve / reject / edit`，以及 TUI 浏览版本链和批量审核。

### 12. Prometheus 指标与告警

- 需求：暴露 `/metrics`，覆盖检索延迟、拒答率、队列积压、备份失败、图库熔断；支持 webhook 告警。

### 13. 分权限令牌与轮换

- 需求：在单 token 之外支持只读 token、按 scope 限定的 token、过期时间和一键轮换。
- 约束：仅做本实例访问控制，不做多租户。

### 14. 自动发布流水线

- 需求：把版本号更新、打 tag、推送和创建 Gitee Release 做成脚本或 CI 任务，自动生成 changelog，并明确 master / dev 的同步流程。

## 建议优先级

优先推荐里还开着的是评测回归自动化，2026-12-16 明确先不做。第二批仍未排期。
