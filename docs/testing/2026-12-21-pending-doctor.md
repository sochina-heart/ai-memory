# CLI 自检（doctor）

不要在这份清单里写 pytest。落到 `tests/test_cli.py`。解释器用 `.venv/bin/python`。不连 Qdrant，不调嵌入或对话模型，不读仓库 `data/`。`_call` 一律用假对象替换，别打真服务。

`ai-memory doctor` 只读检查：解释器版本、入口脚本、CLI 配置、服务连通、逐客户端 hook 注册。输出人类可读或 `--json`；有任何 `fail` 时退出码 1，只有 `warn` 时退出码 0。检查项顺序固定为 interpreter → launcher → config → service → hooks:*。

落点：`tests/test_cli.py` 的 `test_doctor_*` / `test_cmd_doctor_*`（2026-12-21 全部通过）。

- [x] 解释器低于 3.13 时 `_doctor_interpreter` 返回 `fail`，detail 里带版本号和可执行路径。
- [x] `_ai_memory_launcher` 返回的名字在 PATH 里解析不到时，`_doctor_launcher` 返回 `fail`；解析到时返回绝对路径。
- [x] 配置文件不存在时 `_doctor_config` 返回 `fail`，不抛异常，且这一次不再执行 service 检查。
- [x] 配置里 token 为空、或 CA 文件不存在且没有 `pin_sha256` 时返回 `warn`；两者齐全时返回 `ok`。
- [x] `_doctor_service` 收到 `TransportError` 时返回 `fail`，detail 截断到 200 字符，不发第二遍请求。
- [x] 客户端目录不存在时跳过该客户端，不产生 `hooks:*` 行。
- [x] 配置存在但没有 ai-memory hook 时返回 `warn`；注册了事件但包装脚本缺失时返回 `fail`；事件不齐时 `warn` 并列出缺失事件名。
- [x] `~/.qoder` / `~/.cursor` / `~/.windsurf` 存在时提示「已安装但未接入」，不进入 `fail`。
- [x] `cmd_doctor --json` 的输出包含 `ok`、`checks`、`elapsed_ms`，`checks` 每项都有 `name` / `status` / `detail`。
- [x] 任一检查 `fail` 时 `cmd_doctor` 返回 1；全部 `ok`/`warn` 时返回 0。
- [x] 人类可读输出里状态列宽固定，`warn` 不计入阻塞，摘要写「无阻塞问题（N 条警告）」。
