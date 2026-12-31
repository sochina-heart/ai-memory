# 待生成：Stop 按 transcript 尾部再吸收，以及 Codex / CodeBuddy 事件

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码，也不在本文件里写 pytest。解释器是 `.venv/bin/python`。不连真 Qdrant，不调嵌入或对话模型。已有 `tests/test_precompact.py` 里同一键第二次跳过、以及 `tests/test_cli.py` 里 Stop 失败进 outbox 的用例不要重写。`tests/test_precompact.py` 的默认事件表已按新注册表改过断言。

建议落点：`tests/test_precompact.py`、`tests/test_cli.py`。

- [ ] 同一 session 第一次 Stop 成功入队后，transcript 尾部不变，第二次 Stop 记 `skip (Stop: already absorbed)`，不再调用 `memory_absorb`。
- [ ] 同一 session 第一次 Stop 之后 transcript 尾部变了，第二次 Stop 再次调用 `memory_absorb`。
- [ ] 送出的尾部已截到 12000 字、长度不变但正文变了，第二次 Stop 仍再次调用 `memory_absorb`。
- [ ] 旧 state 只有 `chars`、没有 `digest` 时，同一 session 的第二次 Stop 仍跳过。
- [ ] Stop 成功日志含 `queued=true`；响应带 `reason` 时日志含 `reason=`。
- [ ] `ai-memory archive` 非 JSON 输出含 `queued=`。
- [ ] outbox 重放成功后，state 写入该次 transcript 的 `digest`；随后尾部变化的 Stop 会再抽。
- [ ] 默认安装后，CodeBuddy 配置含 `PreCompact`，Codex 配置含 `UserPromptSubmit`。
