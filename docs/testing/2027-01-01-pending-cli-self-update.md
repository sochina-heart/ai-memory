# 待生成：客户端 CLI 自更新

只列还没写进 `tests/` 的行为。生成用例阶段不改产品代码。运行：`.venv/bin/python -m pytest tests/test_cli.py tests/test_cli_bootstrap.py -q`。建议落点：服务端 `tests/test_cli_bootstrap.py`，客户端 `tests/test_cli.py`。不要重写现有 hook / install-hooks 用例。

- [x] `memory_cli_bootstrap()` 默认返回版本和 SHA-256，不含 `body` → `tests/test_cli_bootstrap.py::test_bootstrap_default_omits_body`
- [x] `memory_cli_bootstrap(include_body=true)` 返回的正文与 `cli/ai-memory.py` 一致，SHA-256 匹配 → `tests/test_cli_bootstrap.py::test_bootstrap_include_body_matches_file_and_hash`
- [x] CLI 文件缺失、空文件或版本号非法时返回 `ok=false` → `tests/test_cli_bootstrap.py::test_bootstrap_rejects_missing_empty_or_invalid_version`
- [x] 分权 read/write 令牌调用 `memory_cli_bootstrap` 得到 `forbidden` → `tests/test_cli_bootstrap.py::test_scoped_tokens_cannot_call_cli_bootstrap`
- [x] `ai-memory self-update --dry-run` 打印当前版本、远端版本，不改安装文件 → `tests/test_cli.py::test_self_update_dry_run_prints_versions_and_keeps_file`
- [x] 远端版本更高时 `self-update` 替换 `~/.ai-memory-hook/ai-memory.py` 并留下一份 `.bak` → `tests/test_cli.py::test_self_update_replaces_install_path_and_keeps_one_backup`
- [x] 版本一致时重复 `self-update` 不再写备份 → `tests/test_cli.py::test_self_update_same_version_does_not_rewrite_backup`
- [x] SHA-256 不匹配、空正文或非法版本时拒绝替换，退出码非零 → `tests/test_cli.py::test_self_update_rejects_bad_payload`
- [x] 本地文件被改过时默认拒绝，`--force` 才覆盖 → `tests/test_cli.py::test_self_update_refuses_dirty_local_unless_forced`
- [x] 远端版本更低时默认不降级，`--force` 才降级 → `tests/test_cli.py::test_self_update_refuses_downgrade_unless_forced`
- [x] 关闭 `auto_update` 后手动 `self-update` 仍可执行 → `tests/test_cli.py::test_self_update_runs_when_auto_update_is_off`
- [x] 非 hook 命令超过 24 小时才自动检查；窗口内不发请求 → `tests/test_cli.py::test_auto_update_waits_for_24h_window`
- [x] `ai-memory hook` 不触发自动更新 → `tests/test_cli.py::test_hook_does_not_auto_update`
- [x] 自动检查失败不改变当前命令的退出码 → `tests/test_cli.py::test_auto_update_failure_keeps_command_exit`
- [x] git 工作区内跳过自动更新；手动更新不改仓库里的 `cli/ai-memory.py` → `tests/test_cli.py::test_git_worktree_skips_auto_update_and_manual_keeps_repo_cli`
- [x] Windows 自动更新写 `ai-memory.py.next`，下次启动再替换 → `tests/test_cli.py::test_windows_auto_update_writes_sidecar_then_applies_on_next_start`
- [x] `install-cli` 不覆盖已有 shim、`config.json` 和 CA → `tests/test_cli.py::test_install_cli_keeps_existing_shim_config_and_ca`
- [x] 配置缺失时 `self-update` 沿用现有配置错误，不连默认地址 → `tests/test_cli.py::test_self_update_missing_config_keeps_existing_error`
