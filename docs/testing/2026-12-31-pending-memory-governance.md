# 待生成：记忆质量治理与检索写入优化

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码、不提前写测试代码。
产品代码已落地，下列行为仍待补用例。已有健康巡检覆盖在 `tests/test_health_report.py`，已有脱敏写入覆盖在 `tests/test_ai_memory_writes.py`，已有冲突与审核覆盖在 `tests/test_conflict_review.py`、`tests/test_review_queue.py`，已有题面修补覆盖在 `tests/test_eval_ablate.py`。不要重写那些既有断言，只补新口径。
建议落点：`tests/test_ai_memory_writes.py`、`tests/test_health_report.py`、`tests/test_conflict_review.py`、`tests/test_review_queue.py`；脚本类放到对应脚本测试或独立文件。

- [ ] `memory_update` 把带 `pointer_missing=true` 的正文改成无脱敏占位后，payload 和 `memory_get` 都不再带该标记
- [ ] 新正文仍含 `[REDACTED:*]` 且未传 `secret_ref` 时，继续保留 `pointer_missing=true` 并返回 `pointer_required=true`
- [ ] 传入合法 `secret_ref` 后正文追加位置指针，并清除 `pointer_missing`
- [ ] 只改 `category` / `tags` / `protected` 时，不误清也不误置 `pointer_missing`
- [ ] 健康报告继续返回原 `counts` / `items` / `eval_guard`；新增 `active_counts` 与 `history_counts`
- [ ] `active_counts.global_without_project` 与默认 `memory_list` 的 active global 数量一致
- [ ] cold / expired 仍计入原 `counts`，不因为 active 分列变成恒为 0
- [ ] superseded / hidden / staged / private 不进入 `active_counts`，但可进入 `history_counts`
- [ ] eval 题面同步支持 dry-run，删除或合并 gold 时能列出旧 id 到新 id；歧义或目标不可见时失败并阻断
- [ ] eval 题面写入前生成带时间戳的备份，并用临时文件原子替换；回滚后文件与操作前一致
- [ ] scope 治理默认只 dry-run，不改正式库；确认执行后可用 manifest 回滚
- [ ] 冲突建议批处理先出影响清单，未确认不改记忆；误报可驳回
- [ ] 审核 `dry_run=true` 只返回将处理的条目，不改审核状态
- [ ] 失效侧仍是评测 gold，或题面文件损坏无法核对时，拒绝 supersede / stale，也不做 scope 迁移
- [ ] 治理脚本和回滚不得删除磁盘；未经当次明确授权，不删除任何目录
