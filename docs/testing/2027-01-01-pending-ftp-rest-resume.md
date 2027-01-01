# 待生成：FTP 分块上传 REST 续传

只列还没写进该仓库测试目录的行为。生成用例阶段不改产品代码、不提前写测试代码。

运行环境：本机 `.venv/bin/python -m pytest tests/test_backup.py -q`。假 FTP 对象，不连真实 FTP、不连生产记忆服务。

已有覆盖、不要重写：`tests/test_backup.py` 的 `test_ftp_chunks_resume_with_rest` 只验证假对象按 REST 偏移拼接字节。

建议落点：`tests/test_backup.py`。

- [ ] 假 FTP 的 `sendcmd("REST <offset>")` 返回 `350 Restart position accepted` 时，大于 `chunk_bytes` 的文件能传完后续分块，远端字节与本地一致
- [ ] 假 FTP 若只实现 `voidcmd` 且把 REST 的 350 当成错误，分块上传失败；真实 `ftplib` 路径必须走 `sendcmd`
- [ ] 首块上传成功后进程中断，状态文件记下 `offset=chunk_bytes`；再次上传同一摘要时从该偏移 REST 续传，而不是重传第一块
- [ ] 小于等于 `chunk_bytes` 的文件仍走单次 `STOR`，不发 REST
