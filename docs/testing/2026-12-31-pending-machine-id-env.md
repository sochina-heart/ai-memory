# 待生成：显式机器 ID 环境变量

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码、不提前写测试代码。
建议用现有 CLI 测试方式加载 `cli/ai-memory.py`，monkeypatch 环境变量，并在每条用例前后清空 `_HOST_CACHE` / `_HOST_SOURCE` / `_HOST_WARN`。
已有 hook 写入用例通过 monkeypatch `local_host` 固定 `ws-test`，不要重写那些断言。
建议落点：`tests/test_cli.py`。

- [ ] 未设置 `AI_MEMORY_HOST_TAG` 时，`local_host()` 仍返回原来的 `ws-…` 推断标签
- [ ] `win` / `linux` / `wsl` / `vm-win` / `vm-linux` 五种前缀加标准小写 UUID 均被接受，并按小写写入
- [ ] 大写 UUID 会被收成小写后接受
- [ ] 缺 UUID、前缀不在五种之内、含空格或非法符号时，回落自动推断，不把非法值写入标签
- [ ] 非法值会给出可读提示；`doctor` 的 `host` 行为 warn，并同时带上推断出的 ID
- [ ] 合法环境变量时，`doctor` 的 `host` 行显示该 ID，来源为环境变量
- [ ] 未设置环境变量时，`doctor` 的 `host` 行显示推断 ID，来源为自动推断
- [ ] 环境变量缺失但 `~/.ai-memory-hook/host-id` 合法时，`local_host()` 使用文件中的 ID，`doctor` 来源为本机文件
- [ ] `scripts/ensure-host-tag.sh` 在已有合法 ID 时复用，不重新生成
- [ ] `scripts/ensure-host-tag.sh` 在已确认机器上首次运行时写入映射表中的 ID，而不是随机 UUID
- [ ] hook 写入的 `source` 使用当前 `local_host()`；合法环境变量覆盖后带对应 `host:<ID>`
- [ ] `ai-memory add` 在 `--source` 不含 `host:` 时补上 `host:<当前ID>;…`
- [ ] 存量 `srv-` 标签仍标注 `[远程主机:…]`，且 `_annotate` 不丢这些条目
- [ ] R4 dry-run 只列出将改的记忆 id、旧 `host:` 标签、新标签和条数，不改 Qdrant，不碰本机或 NAS 磁盘
- [ ] R4 正式执行只更新 payload 的 `source` 字段，条数不变，正文、向量和其他字段不变
- [ ] R4 备份是集合级可回滚副本，不覆盖已有备份，不删除源数据
- [ ] R4 流程不包含 `rm -rf`、清盘、格式化、清空 home；未经当次明确授权，不删除任何目录
- [ ] 未取得当次明确确认时，R4 不执行
