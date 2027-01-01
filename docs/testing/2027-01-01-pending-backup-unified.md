# 已完成：备份统一归档

原待生成清单已按顺序全部写完，落点按条目拆到 `tests/test_backup_schedule_unified.py`、`tests/test_backup_artifacts.py`、`tests/test_qdrant_backup.py`、`tests/test_state_backup.py`、`tests/test_graphiti_backup.py`、`tests/test_backup_restore.py`、`tests/test_backup_gate.py`、`tests/test_backup_replicas.py`。运行环境用 `.venv/bin/python`，沿用 `tests/test_backup.py`、`tests/test_backup_drill.py` 的临时目录与假传输写法；测试与开发环境的备份产物名以 `dev` 或 `test` 开头。已有正文备份、归档校验、恢复演练用例未重写。

- [x] 统一调度：四类开关、默认 04:00、同一周期失败类型单独重试、成功类型不重复、跨日状态重置。
- [x] `ArtifactStore`：类型命名、原子写入、SHA-256 旁路、远端上传与清理、失败续传、损坏产物拒绝、保留 5 份。
- [x] Qdrant 快照：创建 / 下载长超时、流式 gzip、加密上传、服务端快照清理、上传失败复用本地产物、恢复前创建回滚快照。
- [x] 状态归档：SQLite 在线快照、必需 / 可选文件清单、敏感文件权限、恢复前停服门禁、逐文件回滚点。
- [x] Graphiti：SSH 来源校验、最新 dump 选择、MANIFEST、远程暂存、隔离恢复实例、线上目录不被覆盖。
- [x] 恢复：四类单一恢复计划与执行、统一恢复预校验全部产物、状态 → Qdrant / 正文回退 → Graphiti 顺序、失败即停。
- [x] 迁移门禁：缺记录、超过 24 小时、早于最近审计、缺本地产物、缺 / 错 SHA-256、各写入脚本拒绝与 dry-run 不受影响。
- [x] 对象存储主从副本：页面「从副本」开关与角色展示、主唯一/选为主时自动关闭从副本、导出 `AI_MEMORY_BACKUP_REPLICAS_JSON`、主从双上传与校验和双写、任一目标失败报错、列表并集、下载主到从回退、主从各自保留 5 份。
