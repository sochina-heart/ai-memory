# 还没做的功能

截至 2026-12-18。这里只记还没做的产品功能，尚未排期。落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

## 优先推荐

### 3. 评测回归还剩的两块

- 已有：系统设置「召回测评」可以定时或手动重跑 `data/eval-questions.json`，页面给出最近一次 recall@5 / top1。造题仍是手动，定时不调对话模型。
- 还没做：把 `memory_feedback` 的负反馈累积成回归题；把多次分数画成趋势，而不只留最近几条记录。
- 约束：沿用 `docs/testing/eval-history.md` 的协议和基线，不更换嵌入模型。

## 建议优先级

优先推荐里还开着的是负反馈回归题和分数趋势。
