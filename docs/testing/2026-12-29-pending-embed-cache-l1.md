# 待生成：查询向量缓存本机 LRU 与短超时

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码，也不在本文件里写 pytest。解释器是 `.venv/bin/python`。假 Redis 复用 `tests/test_embed_cache.py` 里的 `_Redis`，或同等内存假客户端。不连真 Garnet、Redis、Qdrant，不调嵌入模型，不读仓库 `data/`。已有 `MemoryEmbedCache` / `RedisEmbedCache` / `GarnetEmbedCache` / `SqliteEmbedCache` 的直接构造用例不要重写。

建议落点：`tests/test_embed_cache.py`。

- [ ] `open_embed_cache("redis", ...)` 在 ping 成功后，`name` 仍是 `redis`，返回值不是裸的 `RedisEmbedCache`。
- [ ] `open_embed_cache("garnet", ...)` 在地址带密码且 ping 成功后，`name` 仍是 `garnet`，返回值不是裸的 `GarnetEmbedCache`。
- [ ] `open_embed_cache("sqlite", ...)` 在文件能打开后，`name` 仍是 `sqlite`，返回值不是裸的 `SqliteEmbedCache`。
- [ ] Redis / Garnet / SQLite 打开后，第一次 `put` 再 `get` 能取回同一向量；第二次 `get` 在远端或 SQLite 被清空后仍能从本机 LRU 命中。
- [ ] 本机未命中时，从已写入的 Redis / Garnet / SQLite 回填，随后本机命中。可用两个包装实例共享同一个假 Redis 或同一个 SQLite 文件模拟重启。
- [ ] Redis / Garnet 的 `put` 在远端 `set` 尚未完成时，本机 `get` 已经能命中。可用会阻塞的假客户端卡住远端写入。
- [ ] SQLite 的 `put` 返回后，重新打开同一文件的新包装实例能读到该向量。
- [ ] `clear` 之后本机和持久层都未命中；`clear` 进行中尚未完成的异步写穿不能把旧向量写回持久层。
- [ ] `close` 会等尚未完成的 Redis / Garnet 写穿结束，再关闭远端连接。
- [ ] `open_embed_cache` 未显式传 `socket_timeout` 时，Redis / Garnet 客户端拿到的 `socket_timeout` 是 `1.0`，`socket_connect_timeout` 仍是 `2`。
- [ ] `_configure_embed_cache` 安装 Redis 或 Garnet 时，客户端 `socket_timeout` 等于 `ai_memory_background._EMBED_CACHE_SOCKET_TIMEOUT`（`1.0`），不等于 `_REDIS_SOCKET_TIMEOUT`。
- [ ] 整理队列打开路径仍把 `socket_timeout` 设为 `_REDIS_SOCKET_TIMEOUT`（`30`）。已有 `tests/test_ai_memory_export_import.py` 的队列超时用例不要改预期。
- [ ] 缓存 `get` / `put` 遇到远端超时或异常时返回未命中或吞掉写入失败，调用方可以继续走本机嵌入。
- [ ] 后端回退到 `memory` 时，返回值仍是 `MemoryEmbedCache`，`name` 是 `memory`。

生成时同步改这些过时断言，不要改产品代码去迁就旧预期：

- `tests/test_embed_cache.py::test_open_embed_cache_uses_garnet_when_the_url_has_a_password` 仍断言 `isinstance(opened, GarnetEmbedCache)`。
- `tests/test_embed_cache.py::test_open_embed_cache_uses_sqlite_when_the_file_opens` 仍断言 `isinstance(opened, sqlite_store.SqliteEmbedCache)`。
- `tests/test_embed_cache.py::test_configure_embed_cache_installs_redis` 仍断言 `socket_timeout == ai_memory_background._REDIS_SOCKET_TIMEOUT`。
- `tests/test_embed_cache.py::test_configure_embed_cache_installs_garnet` 仍断言 `socket_timeout == ai_memory_background._REDIS_SOCKET_TIMEOUT`。
