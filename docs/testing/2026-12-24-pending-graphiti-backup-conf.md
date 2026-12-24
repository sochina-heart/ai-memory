# 待生成：Graphiti 备份脚本覆盖已有 conf 键

本清单只列还没写进 `tests/` 的行为。生成用例时不要改产品代码，也不要连真 Neo4j。解释器 `.venv/bin/python`。假命令和临时目录沿用 `tests/test_backup_graphiti_script.py`。

线上 `/opt/neo4j-graphiti/conf/neo4j.conf` 已经声明 `server.directories.data`、`server.directories.logs`、Bolt/HTTP 监听地址。备份和演练必须改这些键，不能再追加一份同名键。

- [ ] 假 live conf 已含 `server.directories.data`、`server.directories.logs`、`server.bolt.listen_address=:7688`、`server.http.listen_address=:7475` 时，`backup` 成功后工作目录 conf 里这些键各只出现一次，且 data/logs 指向工作目录，不指向 live home。
- [ ] 同一份假 live conf 下，`drill` 成功后演练 conf 里 data/logs/run 指向演练目录，Bolt 为 `17688`，HTTP 为 `17475`，且 `server.bolt.listen_address` 与 `server.http.listen_address` 各只出现一次。
- [ ] 上述两次运行都不改 live conf，live Bolt `7688` 仍在假 `ss` 端口表里。
- [ ] `backup` 在校验和 dump 之前，用工作目录实例在 Bolt `27688` 拉起副本并干净停掉；假 `neo4j` 日志里先有 `start` 再有 `stop`，且 live `7688` 仍在。
- [ ] 拷贝后的工作数据目录不再带 `store_lock`、`databases/store_lock`、`databases/neo4j/database_lock`。
- [ ] `drill` 在 load 之后把 live `databases/system` 拷到演练目录，这样计数请求能用与线上相同的账号；演练目录的 `neo4j` 库仍来自 dump。
