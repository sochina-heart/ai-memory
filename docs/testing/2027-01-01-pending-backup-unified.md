# 待生成：备份统一归档

只列还没写进 `tests/` 的行为；生成用例阶段不改产品代码，也不提前写测试代码。运行环境用 `.venv/bin/python`，建议落点按条目拆到 `tests/test_backup_artifacts.py`、`tests/test_backup_restore.py`、`tests/test_backup_gate.py`，并复用 `tests/test_backup.py`、`tests/test_backup_drill.py` 的临时目录与假传输写法。已有正文备份、归档校验、恢复演练用例不要重写。

- [ ] 统一调度：四类开关、默认 04:00、同一周期失败类型单独重试、成功类型不重复、跨日状态重置。
- [ ] `ArtifactStore`：类型命名、原子写入、SHA-256 旁路、远端上传与清理、失败续传、损坏产物拒绝、保留 5 份。
- [ ] Qdrant 快照：创建 / 下载长超时、流式 gzip、加密上传、服务端快照清理、上传失败复用本地产物、恢复前创建回滚快照。
- [ ] 状态归档：SQLite 在线快照、必需 / 可选文件清单、敏感文件权限、恢复前停服门禁、逐文件回滚点。
- [ ] Graphiti：SSH 来源校验、最新 dump 选择、MANIFEST、远程暂存、隔离恢复实例、线上目录不被覆盖。
- [ ] 恢复：四类单一恢复计划与执行、统一恢复预校验全部产物、状态 → Qdrant / 正文回退 → Graphiti 顺序、失败即停。
- [ ] 迁移门禁：缺记录、超过 24 小时、早于最近审计、缺本地产物、缺 / 错 SHA-256、各写入脚本拒绝与 dry-run 不受影响。
