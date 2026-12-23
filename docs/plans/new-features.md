# 还没做的功能

截至 2026-12-23。当前没有剩余待排期项。若后续新增功能，落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。AI 能力开发计划见 [ai-dev-plan.md](ai-dev-plan.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

2026-12-23 盘点的 7 项 AI 能力候选（事实一致性校验、检索参数自 tuning、缺口驱动主动提问、Git 变更决策接入、知识全景、跨项目迁移建议、重排持续微调）：第 1–6 项已开发并部署到 NAS 正式环境（默认关闭），实现见 [ai-dev-plan.md](ai-dev-plan.md)「已开发并部署」一节，用例见 [tests.md](../testing/tests.md)；第 7 项重排模型持续微调暂无法开展（缺训练框架与数据积累，2026-12-23 确认）；多模态文档接入不考虑。同日新增的三项 AI 能力（自动标签与类别纠正、实体对齐建议、PII 脱敏与 `private` 建议）均已开发并部署到 NAS 正式环境（默认关闭），见 [ai-dev-plan.md](ai-dev-plan.md)「已开发并部署」一节，用例分别在 `tests/test_tag_suggest.py`、`tests/test_entity_align.py`、`tests/test_pii.py`。

2026-12-21 按 P0→P3 完成：重排后保留完整 MMR 池、冲突建议归档报告与撤回、查询改写评测对齐产品路径、召回/答案级评测记录检索开关、评测回归门禁与告警、安全扫描规则固化进 CI、统一 LLM 调用观测、注入评测定时任务、缺口聚类转人工记忆草稿。测试用例落点与跑法见 [tests.md](../testing/tests.md)。

已落地的能力：本地 ONNX 重排与注入标记、ONNX 预热/健康/指标/评测页、查询改写及消融评测与定时任务、`memory_brief` 压缩及质量评测/指标、技能草稿 LLM 增强、本地小模型 provider（`provider=onnx` 进程内 ONNX 适配 100–200MB 模型，`provider=openai` 接本地 OpenAI 兼容服务；后台任务按比例分流和回退，含 `model_dir` 配置页、运行时开关、健康状态和指标）、注入评测定时任务、缺口聚类人工草稿入审核队列、冲突历史报告与撤回、统一 LLM 观测、评测回归门禁。代码默认关闭；NAS 现网已打开 DashScope 重排。配置入口都在「系统设置 → 应用配置」及「运行时开关」，行为见 [usage.md](../guides/usage.md)，运维见 [operations.md](../operations/operations.md)。
