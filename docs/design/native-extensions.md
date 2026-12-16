# 可以拆成扩展的计算

截至 2026-12-16。这里只记能放进同进程扩展的纯计算。不另开服务，也不把 Granian `workers` 加到 1 以上。

当前集合大约 500 个点。热检索大约 22 ms，并发远低于单进程大约 45 qps。这三块现在不必实现。测量见 [performance.md](performance.md)。

## 推荐语言

三块都用 **Rust**，作为当前进程里的扩展，计算时放开 GIL。索引和密钥运算留在扩展内，Python 只传字符串、数字和字节。

不用 C#。C# 进不了这个 Python 进程，只能再开一个服务。热检索大约 22 ms，多一次进程通信会更慢。

## 检索原语

推荐语言：**Rust**。

`app/retrieval.py` 不读 Qdrant。可放进扩展的是：

- 分词 `tokenize`
- `BM25Index` 的建索引、`with_upsert`、`with_remove`、`scores`
- MMR `mmr_select`
- 余弦 `cosine_similarity`
- Jaccard `token_jaccard`

BM25 倒排表留在扩展里。增量更新靠进程内共享 postings；按文档把倒排表交回 Python，边界开销会把收益吃掉。

Python 仍决定何时重建、TTL、脏标记，以及冷藏、私密、过期、取代这些过滤。检索编排、RRF 权重、类别和解释留在 `app/ai_memory_search.py`。

这是三块里唯一落在检索热路径上的。

## 文档切块

推荐语言：**Rust**。

`app/document_parser.py` 里按标题、代码块和字数窗口把正文打包成块的那一段。Markdown 解析继续用 `markdown-it-py`，扩展只接收行号和文本。

这段在文档导入路径上，不在检索路径上。

## SM3 / SM4

推荐语言：**Rust**。

`app/gm_cipher.py` 的 SM3 和 SM4。输入输出是密钥和密文。只用于还没迁走的旧密钥库。新库走 `cryptography` 的 AES-GCM-SIV。记录很短，调用也不频繁。

## 留在 Python

这些不再拆成扩展：

- 检索编排、写锁、MCP、仪表盘、队列、Graphiti。时间在 Qdrant、SQLite 或网络上。
- `consolidate.py` 的置信度和原文核对，`policy.py` 的相对时间、分类和秘密扫描，`reflexion.py` 的模型输出解析，`rerank.py` 的乘子。它们对一条文本做判断，规则跟着产品改。
- 秘密正则已经在 Python 的 `re` 里。凭证模型已经是 `onnxruntime` 和 `tokenizers`。新密钥库的 AES 已经是 `cryptography`。
