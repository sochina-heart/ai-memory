# 可以拆成扩展的计算

截至 2026-12-17。原先列的三块（分词与 BM25、文档切块打包、旧密钥库的 SM3 / SM4）都已经放进同进程扩展 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm`。不另开服务，也不把 Granian `workers` 加到 1 以上。

## 留在 Python

这些不再拆成扩展：

- MMR、余弦、Jaccard 留在 `app/retrieval.py`。每次只碰十几条。
- Markdown 解析留在 `markdown-it-py`。扩展只接收已经标好的行号和文本。
- 检索编排、写锁、MCP、仪表盘、队列、Graphiti。时间在 Qdrant、SQLite 或网络上。
- `consolidate.py` 的置信度和原文核对，`policy.py` 的相对时间、分类和秘密扫描，`reflexion.py` 的模型输出解析，`rerank.py` 的乘子。它们对一条文本做判断，规则跟着产品改。
- 秘密正则已经在 Python 的 `re` 里。凭证模型已经是 `onnxruntime` 和 `tokenizers`。新密钥库的 AES 已经是 `cryptography`。
