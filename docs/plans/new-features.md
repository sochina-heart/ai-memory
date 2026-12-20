# 还没做的功能

截至 2026-12-21。这里只记还没做、而且还能改的项，尚未排期。落地前需要单独确认范围、默认开关和兼容性。

明确先不做的项在 [remaining.md](remaining.md)。AI 能力开发计划见 [ai-dev-plan.md](ai-dev-plan.md)。设计上仍开着的问题在 [open-questions.md](../design/open-questions.md)。

当前剩余待排期：

- **多模态文档**：现网尚未配置 parser 档案和 `doc_dir`；按 PDF、Word、HTML、代码、OCR 逐类接入，`source=document` 不蒸馏、不走版本链、单文件失败隔离。
- **本地小模型 provider**：可选 OpenAI 兼容本地模型端点，后台任务可配比例和回退；一两百 MB 级别模型优先继续用进程内 ONNX / 现有本地模型路径，不引入 llama.cpp 或 Ollama，也不替换现网嵌入。

已落地并默认关闭的能力：本地 ONNX 重排与注入标记、ONNX 预热/健康/指标/评测页、查询改写及消融评测与定时任务、`memory_brief` 压缩及质量评测/指标、技能草稿 LLM 增强。配置入口都在「系统设置 → 应用配置 → 运行时开关」，行为见 [usage.md](../guides/usage.md)，运维见 [operations.md](../operations/operations.md)。