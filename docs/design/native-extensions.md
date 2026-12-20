# 可以拆成扩展的计算

截至 2026-12-17。分词与 BM25、MMR、余弦、token Jaccard、文档切块打包、旧密钥库的 SM3 / SM4 都已经放进同进程扩展 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm`。不另开服务，也不把 Granian `workers` 加到 1 以上。

`mmr_select` 在计算前放开 GIL。余弦和 Jaccard 每次只算一对，留在 GIL 上。近重和 brief 折叠的循环仍在 Python 里。

## 留在 Python

这些不再拆成扩展：

- Markdown 解析留在 `markdown-it-py`。扩展只接收已经标好的行号和文本。
- 检索编排、写锁、MCP、仪表盘、队列、Graphiti。时间在 Qdrant、SQLite 或网络上。
- `consolidate.py` 的置信度和原文核对，`policy.py` 的相对时间、分类和秘密扫描，`reflexion.py` 的模型输出解析，`rerank.py` 的乘子。它们对一条文本做判断，规则跟着产品改。
- 秘密正则已经在 Python 的 `re` 里。凭证模型、本地重排和注入检测模型都已经走 `onnxruntime` 和 `tokenizers`，模型加载、超时和有界推理的公共封装在 `app/onnx_support.py`；这些编码器模型留在 Python，不再拆 Rust 扩展。新密钥库的 AES 已经是 `cryptography`。
