# 新需求：客户端 CLI 一次性引导与经 MCP 自更新（2027-01-01）

## 背景与目标

`cli/ai-memory.py` 是纯标准库单文件客户端薄壳，配合 `cli/linux/ai-memory` 或 `cli/windows/ai-memory.cmd` 启动器，负责把子命令和 hook 事件翻译成 MCP `tools/call`，不含任何 `app/` 依赖。目前新客户端要么拉取整份仓库、要么手工拷贝分发包，后续升级还需逐台覆盖文件；多机维护成本高，且容易装到不同版本。

目标：客户端只做**一次性引导**并写入 `~/.ai-memory-hook/config.json`，之后 CLI 复用已配好的 MCP 通道（`/mcp`，HTTPS + TLS + Bearer token）拉取自身最新版本与校验和并原子替换，实现「更新 NAS 服务端一处，所有客户端自动跟进」，无需拉仓库、无需另建静态文件服务、无需开放额外端口。

## 使用场景

- 在 WSL、Windows 工作站、公司笔记本等多台客户端部署同一套 `ai-memory` CLI 与编辑器 hook，不希望每台都 clone 仓库或手动传文件。
- CLI 修复或新增客户端能力后，直接在 NAS 上更新 `cli/ai-memory.py` 并重启服务，其余客户端下次调用自动升级到一致版本。
- 客户端离线或服务端暂时不可用时，已安装的 CLI 继续按本地版本工作，不影响 hook 和记忆检索。
- 升级出问题时，可以回退到上一个本地备份或固定到指定版本，不让某台客户端被自动更新卡死。

## 范围

包含：
- 服务端新增只读 MCP 工具 `memory_cli_bootstrap`，返回当前 CLI 版本号、正文和 SHA-256；不暴露凭据、服务端代码或用户数据。
- CLI 新增 `self-update` 子命令，以及按本地节流时间戳触发的自动版本检查（默认开启，可关闭）。
- 一次性引导说明：固定 `~/bin/ai-memory` shim + `~/.ai-memory-hook/config.json` + CA 证书/证书 pin + `ai-memory install-hooks`。
- 更新采用临时文件 + SHA-256 校验 + `os.replace` 原子替换，保留上一份 `.bak-<时间戳>` 以便回滚。
- 版本检查与下载失败时 fail-open（不阻断当前命令），并有独立超时，不拖慢 hook 路径。
- Linux / Windows 集成文档、CLI 文档与运维文档同步更新。

不包含：
- 不在 Windows 上自动重启正在运行的编辑器或覆盖被占用的 `ai-memory.py`；文件被占用时保留原文件并给出明确提示。
- 不自动改写 `~/.ai-memory-hook/config.json`、`~/bin/ai-memory` shim、CA 证书和编辑器 hook 配置（仅首次引导时配置）。
- 不引入第三方依赖、打包器或独立升级服务器；CLI 仍为纯标准库单文件，启动器仍可用 `-S`。
- 不把服务端 `app/` 代码下发到客户端，也不让客户端执行服务端下发的任意代码（仅替换自身单一脚本，且校验 SHA-256）。
- 不改 MCP 鉴权模型、TLS pin 校验或现有 memory 工具行为。
- 不在 hook 每次触发时都联网检查更新，避免增加 SessionStart / Stop 延迟。

## 优先级

中（多客户端维护效率与一致性改进；依赖现有 MCP 通道，不阻塞当前功能）。

## 验收标准

### 全局验收

- 客户端仅通过一次性引导即可使用全部 CLI 命令与 `install-hooks`；其后升级不再需要拉取仓库、手工传文件或访问额外服务地址。
- 服务端 `cli/ai-memory.py` 更新并重启后，支持自动更新的客户端在允许的节流窗口后用新版本，`ai-memory self-update` 可立即强制更新。
- 全流程只使用现有 `~/.ai-memory-hook/config.json` 的 MCP URL、token、CA / pin，不新增凭据文件，不把凭据写入 CLI 源码或日志。
- 相关行为补齐 pytest，落点见 `tests/test_cli.py` 与新增服务端 bootstrap 工具用例。

### 正向验收

- `memory_cli_bootstrap` 返回版本号、CLI 正文和 SHA-256，正文与仓库 `cli/ai-memory.py` 一致，SHA-256 与正文匹配。
- `ai-memory self-update --dry-run` 显示当前版本、远端版本和是否需要更新，不改动本地文件。
- `ai-memory self-update` 在远端版本更高时下载、校验并原子替换，替换后可正常执行 `ai-memory health` / `brief`；旧版备份成 `ai-memory.py.bak-<时间戳>`。
- 自动检查在超过节流窗口后的下一次 CLI 调用触发并更新，节流期内重复调用不发起额外网络请求。
- 用 `ai-memory install-hooks` 注册的 hook 在升级后无需重新注册，仍指向同一个固定 shim。

### 失败验收

- 服务端返回与正文不匹配的 SHA-256、空正文或非法版本字符串时，拒绝替换，保留当前文件并输出明确错误，退出码非零。
- MCP 请求超时、鉴权失败、TLS 证书或 pin 校验失败时，不替换本地文件；自动检查 fail-open，不打断当前 CLI 命令。
- 目标文件不可写或被占用（Windows 常见）时，清理临时文件，保留原文件与已有备份，提示手动重试或以管理员身份运行。

### 边界验收

- 远端版本低于或等于本地版本时不替换文件，也不产生多余备份。
- 本地 CLI 已被手工修改（哈希与已记录版本不一致）时，默认不覆盖，需显式 `self-update --force` 才替换，并先备份。
- 配置文件缺失、字段不全或 `ca` 文件不存在时，bootstrap 仍沿用现有 CLI 配置错误处理，不静默连往默认地址。
- 并发运行两个 CLI 进程同时触发更新时，靠临时文件 + `os.replace` 保证不会留下半截文件，且最多只保留一份有效备份。

### 幂等验收

- 连续多次执行 `ai-memory self-update`，版本一致后不再下载或写入备份。
- 重复执行一次性引导与 `ai-memory install-hooks` 不产生重复 hook 条目、不重复写 shim、不覆盖已有 `config.json` 与 CA 证书。

### 兼容验收

- 未开启自动更新的旧客户端继续按原方式工作，服务端新增工具不影响原有 42 个 MCP 工具。
- Linux / WSL 与 Windows 共用同一份 `~/.ai-memory-hook/config.json`，shim 形式分别为 `.sh` 与 `.cmd`，升级逻辑一致。
- 启动器 `-S` 前提不变：CLI 仍不 import 任何第三方包。

### 回滚路径

- 单次升级失败或新版本异常时，把 `ai-memory.py.bak-<时间戳>` 覆盖回 `ai-memory.py` 即可恢复；不删 shim、配置、CA 或 hook。
- 需要整体停用时，在 `config.json` 中关闭自动更新（或设置对应环境变量），并手动恢复指定版本文件。
- 服务端回滚：撤回 NAS 上的 `cli/ai-memory.py` 并重启 `ai-memory-mcp.service`；客户端下次按版本号判定不会降级覆盖，除非显式 `--force`。

## 当前状态与变更记录

| 日期 | 状态 | 说明 |
| --- | --- | --- |
| 2027-01-01 | 需求提出 | 依据用户「客户端不应每次拉取代码」与「有没有更好方式」的讨论，确定一次性引导 + 经 MCP 自更新方向；未改业务代码，未部署 |
