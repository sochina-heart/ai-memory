# 客户端 CLI（`ai-memory`）

服务端只提供 MCP（`/mcp`，Streamable HTTP + TLS）。仓库里的 [cli/ai-memory.py](../../cli/ai-memory.py)
是**客户端侧**的薄壳：把子命令翻译成一次 `tools/call`，再把结果渲染成模型/人好读的紧凑文本。
纯标准库，不 import `app.*`，因此不需要虚拟环境、不拉 ai-memory/neo4j 依赖。启动器带 `-S` 跳过
site 初始化，纯解释器冷启约 60–100ms；命令耗时主要花在到服务端的 TLS 往返上（`health` 约 1s）。
改启动器时记住这个 `-S` 前提：一旦引入第三方包，要么去掉 `-S`，要么自己挂
site-packages。

## 为什么有它

- **省上下文**：49 个 MCP 工具的 schema 约 40 KB（≈10k tokens），每个会话都要加载；CLI 只在
  指令文件里写十几行用法（≈200 tokens）。
- **不依赖客户端挂载 MCP**：WorkBuddy 要点「信任」、Codex 要审阅 hook hash；CLI 是进程，
  `ai-memory health` 能跑就是能跑。hook 由 `ai-memory install-hooks` 统一写进各客户端配置，
  客户端不认这个事件时最多不触发，不会弄坏会话。
- **输出可被压缩**：`rtk` 一类工具只拦命令输出，CLI 的结果能被 hook 层截断/压缩；MCP 返回值
  直接进上下文，拦不住。

MCP 仍然保留，作为兼容层给只会 MCP 的客户端用。

## 目录

```text
cli/
├── ai-memory.py                  # 共享核心：MCP over HTTPS + 渲染 + hook 召回，纯标准库
├── windows/
│   ├── ai-memory.cmd             # Windows 启动器（cmd / PowerShell / hook）
│   └── hooks/               # hook 包装模板（.cmd）
└── linux/
    ├── ai-memory                 # Linux / Git Bash 启动器（sh）
    └── hooks/               # hook 包装模板（.sh）
        └── installed/       # 本机已安装 hook 的脱敏副本 + config.example.json
```

两个启动器都从自身位置反推 `cli/ai-memory.py`，不硬编码仓库绝对路径；解释器优先取
`AI_MEMORY_PY`，其次本机固定 Python，最后回落 `python3` / `python`。

## 安装

首次仍要有一份能跑的 CLI。之后升级走 `ai-memory self-update`，不必再拉仓库。

- 已有仓库或最小包时，先跑通当前 CLI，再执行 `ai-memory install-cli`。它把脚本装到 `~/.ai-memory-hook/ai-memory.py`；若 `~/bin/ai-memory`（Windows 为 `~/bin/ai-memory.cmd`）还不存在，就写入指向该文件的入口。已有入口、`config.json` 和 CA 不覆盖。
- 正式客户端的 `~/bin/ai-memory`（Windows 为 `~/bin/ai-memory.cmd`）和 PATH 入口都应执行安装副本。`self-update` 只替换 `~/.ai-memory-hook/ai-memory.py`。已有机器若入口仍指向仓库启动器，`install-cli` 不会改它，hook 会继续跑仓库那份脚本。改入口前先备份；改完用 `ai-memory doctor` 看 `cli` 行是否已是安装副本。
- **Windows**：正式入口是 `%USERPROFILE%\bin\ai-memory.cmd`，执行 `%USERPROFILE%\.ai-memory-hook\ai-memory.py`。也可把 `cli/windows/ai-memory.cmd` 复制到 PATH 目录，命名为 `ai-memory.cmd`，但这份仓库启动器仍从自身位置找 `cli/ai-memory.py`，只供开发使用。
- **Linux / Git Bash**：开发机可继续把 `cli/linux/ai-memory` 放到 `~/bin/ai-memory`。这时 hook 跑的是工作区脚本，`self-update` 改不到它；要分别核对仓库脚本和安装副本。正式客户端应让入口执行 `~/.ai-memory-hook/ai-memory.py`。

配置仍只写一份 `~/.ai-memory-hook/config.json`，两个平台共享；CA 默认值按平台区分，
也不写进启动器。

写配置 `~/.ai-memory-hook/config.json`（权限按密钥对待，不要提交）：

```json
{
  "url": "https://<memory-host>:8765/mcp",
  "token": "<AI_MEMORY_ACCESS_TOKEN>",
  "ca": "<path-to>/ai-memory-ca.crt",
  "pin_sha256": "<叶证书 SHA-256，无冒号大写>",
  "timeout": 8,
  "absorb_global": false
}
```

优先级：环境变量 `AI_MEMORY_MCP_URL` / `AI_MEMORY_TOKEN` / `AI_MEMORY_CA` / `AI_MEMORY_PIN` / `AI_MEMORY_TIMEOUT` / `AI_MEMORY_ABSORB_GLOBAL` / `AI_MEMORY_AUTO_UPDATE`
> 配置文件 > 内置默认。机器 ID 另由 `AI_MEMORY_HOST_TAG` 指定，不进配置文件。`auto_update` 默认 true；设为 false 或把 `AI_MEMORY_AUTO_UPDATE` 设为 `0` / `false` 可关闭自动检查，手动 `self-update` 仍可用。`absorb_global` 默认 false；设为 true 且当前目录解析出 project 时，收尾抽取会同时写项目 scope 和 global scope；没有 project 时只写 global，不受该开关影响。配置文件只放 `~/.ai-memory-hook/config.json`，不要复用其他客户端的配置目录。

## TLS

内部 CA 不在系统根证书库，所以分两层：

- 有 `ca` 文件 → `create_default_context(cafile=...)`，走严格校验（含 SAN 主机名校验）。
- 没有 CA 文件 → 必须提供叶证书 `pin_sha256`。指纹为空或与叶证书不一致都直接断开，不会静默跳过校验。

两层都比「`rejectUnauthorized:false` 一关到底」严：换证书一定会被发现。推荐把服务端签发 CA（如正式环境 `<app-dir>/certs/ai-memory-ca.crt`）拷到本机并填入 `ca`，同时保留 `pin_sha256` 作双保险；这样严格链校验生效，服务端换叶证书时只要还由同一 CA 签发就不用改 pin。只有确实拿不到 CA 时才退回 pin-only。

## 命令

```bash
ai-memory health
ai-memory doctor                              # 本机自检：解释器 / 配置 / 机器 ID / 服务 / 各客户端 hook（含包装脚本可执行性与 SessionStart 探针）
ai-memory brief   [--project P] [--limit 6] [--offset 0]
ai-memory search  "关键词" [--project P] [--limit 8] [--as-of YYYY-MM-DD] [--category …] [--tag …] [--mode …]
ai-memory add     "原文" [--project P] [--category gotcha] [--tag …] [--secret-ref …] [--supersedes ID] [--valid-from …]
ai-memory update  <id> "新原文" [--secret-ref …] [--tag … | --clear-tags]
ai-memory get     <id>
ai-memory pin     get [who|where|task] | set <slot> "正文"（空串=清空）
ai-memory call    <任意工具> [--args '{…}']   # 没封装的后门，@file 读 JSON
ai-memory archive [--file PATH] [--project P] # 把对话抽成暂存事实；省略 --file 则读 stdin
ai-memory review                              # 终端逐条审核
ai-memory review list|diff|approve|reject|edit [--dry-run]
ai-memory outbox-flush                        # 重放本机 outbox；空队列立即返回，失败仍退出 0
ai-memory hook    <client> [--event E]        # hook 总入口，读 stdin，按 hook_event_name 分流
ai-memory install-hooks [clients…] [--dry-run] [--config PATH] [--events A,B]
                                          # 把注册表里的事件装到本机所有客户端，幂等
ai-memory install-cli [--dry-run] [--force]
                                          # 安装到 ~/.ai-memory-hook/ai-memory.py
ai-memory self-update [--dry-run] [--force]
                                          # 手动检查并更新已安装的 CLI
```

任何子命令加 `--json` 出原始结构。退出码：`0` 成功、`1` `doctor` 发现阻塞问题、`2` 服务端拒绝或参数错、`3` 连不上 / TLS 失败 / 鉴权失败。

## CLI 自更新

服务端 MCP 工具 `memory_cli_bootstrap` 读取已部署的 `cli/ai-memory.py`。默认只返回 `version` 和 `sha256`；`include_body=true` 才返回正文。分权 `read` / `write` 令牌不能调用该工具。

- **版本号递增约定**：任何修改 `cli/ai-memory.py` 内容的改动都必须递增文件内的 `CLI_VERSION`（格式 `YYYY.MM.DD.N` 日期戳，同一天多次改动递增末段，例如 `2027.01.01.1` → `2027.01.01.2`）。`self-update` 和节点管理都按版本号数值比较；内容改了但版本号不变时，客户端会认为已是同一版本而跳过更新，节点页也会把旧内容当成最新版本。

- 手动：`ai-memory self-update` 立即检查，不受 24 小时窗口限制。`--dry-run` 只显示当前版本、远端版本和是否需要更新。远端更高才替换 `~/.ai-memory-hook/ai-memory.py`，并保留一份 `ai-memory.py.bak`。本地文件被改过，或要把版本降回去，需加 `--force`。手动失败返回非零。
- 自动：非 hook 命令在距上次检查超过 24 小时后检查一次。`hook` 不检查。失败不打断当前命令。当前脚本位于 git 工作区内时跳过自动更新。
- Windows 自动更新先写 `ai-memory.py.next`，下次启动再替换。手动更新若文件被占用，保留原文件并报错。
- 关闭自动更新：配置 `auto_update: false`，或环境变量 `AI_MEMORY_AUTO_UPDATE=false`。

## 节点上报

已升级的 CLI 在每次 MCP 请求上附带 `X-AI-Memory-Node`（当前 `local_host()` 解析出的机器 ID）和 `X-AI-Memory-CLI-Version`（本脚本的 `CLI_VERSION`），不单独增加上报请求，hook 触发的调用也复用同一份请求头。机器 ID 或版本缺失、超长、非法时该次上报被服务端丢弃；上报失败、被拒绝或本地解析异常都不改变当前命令的退出码和主要输出，hook 召回也不受本地/服务端上报失败影响。从 git 工作区直接运行仓库脚本时同样会上报，便于本机核对。管理员在「运行监控 → 节点管理」（`/nodes`）看到机器 ID、CLI 版本、可下发版本、是否落后和最近上报时间；旧版 CLI 不带上报头时仍按原方式工作。

## hook 入口（`ai-memory hook <client>`）

所有客户端共用**一个**入口，包装脚本只负责转发，事件由 payload 里的 `hook_event_name` 决定。
客户端差异（配置路径、事件名、payload 字段）集中在 `cli/ai-memory.py` 的 `CLIENTS` 注册表里。

```sh
ai-memory install-hooks             # 装到全部已登记客户端，幂等，保留 rtk / orca 的 hook
ai-memory install-hooks --dry-run   # 只看会改什么
ai-memory install-hooks claude trae # 只装指定的
ai-memory install-hooks --config ~/.windsurf/hooks.json --events SessionStart
```

`install-hooks` 干四件事：写出 `~/.ai-memory-hook/ai-memory-brief-<client>.{cmd,sh}`；按注册表把事件
合进对应配置（已有 ai-memory hook 就原地改写，不叠第二条）；备份原配置为
`*.bak-ai-memoryhook-<时间戳>`；把该客户端**不支持的事件**上之前装错的 ai-memory hook 摘掉（只摘自己写的）。

| 客户端 | hooks 配置 | 事件 |
|---|---|---|
| Claude Code | `~/.claude/settings.json` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| CodeBuddy | `~/.codebuddy/settings.json` | SessionStart、UserPromptSubmit、Stop、PreCompact |
| WorkBuddy | `%WORKBUDDY_DATA%/settings.json`（默认 `C:\WorkBuddyData\.workbuddy`） | SessionStart、SessionEnd |
| Codex | `~/.codex/hooks.json` | SessionStart、UserPromptSubmit、Stop、PreCompact（需信任 hook） |
| Trae CN | `~/.trae/hooks.json` | SessionStart、Stop |
| Grok | `~/.grok/hooks/ai-memory.json` | SessionStart、Stop、PreCompact（SessionStart 输出顶层 systemMessage；UserPromptSubmit 当前无法注入） |
| Cursor | `~/.cursor/hooks.json`（扁平条目，camelCase 事件键） | sessionStart、stop、preCompact |
| Qoder | `~/.qoder/settings.json` | SessionStart、UserPromptSubmit、Stop、PreCompact |

`ai-memory hook` 读 stdin payload，按事件分流：

- **SessionStart**：git remote > SVN 仓库根地址解析 `project`（都取不到回退目录 slug，纯版本号目录名折叠成
  `workbuddy`）→ `memory_core_get` 取 global + 项目的 who/where/task → 只注入这三槽（约 600–700
  字符）。按 `session_id` 24h 去重（state 在 `~/.ai-memory-hook/state`）。
- **UserPromptSubmit**：取 `prompt` 前 500 字做 `memory_search(mode=hybrid, limit=5)`，只注入
  分数不低于 0.35 的前 5 条；同一 prompt 90 秒内重复提交会跳过，检索失败或没有命中就不输出。
  命中显式偏好/决策时用 `memory_add` 保守写入（`source` 带 `host:<tag>`）。Claude Code、
  CodeBuddy、Codex 与 Qoder 默认注册；Grok 允许输出会被丢弃，不注册。
- **Stop / SessionEnd**：从 payload 取 `transcript_path`（兼容 `session_file` / `rollout_path`
  等 10 个字段名），读尾部 512KB 拼出 `role: text`，截 12000 字符发给服务端
  `memory_absorb`，由模型抽 3–6 条跨会话事实以 `kind=fact` 入库；原始 transcript 不落库。
  同一 session 里，送给 absorb 的尾部正文和上次成功入队时相同就跳过；尾部变了再抽。
  成功日志带 `queued=`；响应里有 `reason` 时一并写出。
  开启 `absorb_global` 后会再发一次不带 project 的 `memory_absorb`，把同一段对话抽出的稳定事实同时写进 global scope；两路失败各自进 outbox。
  payload 没有 transcript 或正文不足 120 字符时静默跳过。连不上、超时或服务端拒绝时，
  把这次 `memory_absorb` 的原始参数追加到 `~/.ai-memory-hook/outbox.jsonl`（权限 `0600`，
  最多 20 条，保留 24 小时）。下一次 hook 连上后按原参数重放，成功才删掉；
  `UserPromptSubmit` 因重复提问或检索失败早退时也会尝试重放。也可手动或自行挂定时任务执行
  `ai-memory outbox-flush`（建议间隔 ≥120 秒）；空队列立即返回，失败仍退出 0。
  Linux 新电脑在仓库根目录执行 `scripts/install-outbox-flush-cron.sh`，挂到当前用户 crontab；是否已挂上用 `scripts/check-outbox-flush-schedule.sh` 检查。步骤见 [Linux 集成方案](client-integration-linux.md) 的「本机 outbox 定时重放」。
  超时后的 120 秒内不重放同一条，避免服务端还在抽事实时再送一遍。
  不回假 id，不在本地做嵌入，也不缓存模型自己调用的 `memory_add`。
- **PreCompact**：和 Stop 一样把 transcript 尾部交给 `memory_absorb`，去重键是 `precompact:<session>`，所以同一次压缩不会和稍后的 Stop 互相挡住。尾部正文变了会再抽。服务端仍然看不到客户端的 token 预算，只在客户端自己发出这个事件时才跑。`ai-memory archive` 是同一条写入路径，给没有 PreCompact 事件的客户端用。写入者是 `hook`，事实进 staging，并按审核范围进审核队列。正文不足 120 字不调用模型。

`ai-memory review` 不带子命令时在终端里逐条看待审：`a 1` 采纳，`r 1` 拒绝，`d 1` 看版本链，`e 1 新正文` 改正文，`A` 采纳本页，`q` 退出。`review list` 列出短摘录。`review diff <id>` 走 `memory_history`。`review approve` / `reject` 可以一次带多个 id；加上 `--dry-run` 只列出将处理的条目，不改状态。`review edit` 走 `memory_update`，不自动采纳。检索仍用 `ai-memory search`。

服务端治理脚本不走这条 CLI：`scripts/eval-recall.py affected|remap|validate|rollback` 同步题面 gold，`scripts/scope-govern.py` 默认只盘点伪项目，`scripts/conflict-batch.py` 默认只列出冲突建议。后两个写入正式库都要同时给 `--apply` 和 `--confirm`。

SessionStart / UserPromptSubmit 一般输出 `{"hookSpecificOutput":{"additionalContext":…}}`；Grok 的 SessionStart 输出顶层 `{"systemMessage":…}`；Cursor 的 sessionStart 输出顶层 `{"additional_context":…}`；Stop 不输出任何内容。异常一律静默 `exit 0`，绝不弄坏客户端。
机器标签来自 `local_host()`：合法的 `AI_MEMORY_HOST_TAG` 优先，否则读 `~/.ai-memory-hook/host-id`，再否则按发行版和主机名推断 `ws-…`。
合法 ID 为 `win|linux|wsl|vm-win|vm-linux` 加标准小写 UUID；非法值回落下一来源，并在 stderr、`hook.log` 和 `doctor` 里提示。
他机条目标注 `[他机:…]` 并限量；存量 `srv-` 远程服务器标注 `[远程主机:…]` 但保留。
`ai-memory doctor` 的 `host` 行显示当前机器 ID 及来源（环境变量、本机文件或自动推断）。
生成或复用本机 ID：Linux / WSL 用 `scripts/ensure-host-tag.sh`，原生 Windows 用 `scripts/ensure-host-tag.ps1`。bash 脚本不能在 Windows 命令行里跑。日志 `~/.ai-memory-hook/hook.log`（>256KB 自截断），
trace `~/.ai-memory-hook/hook-trace.log`（超过 256KB 轮转到 `hook-trace.log.1`），prompt 缓存 `~/.ai-memory-hook/hook-cache.json`。两者都是 `0600`，不记录原始 payload。

`cli/windows/hooks/installed/` 与 `cli/linux/hooks/installed/` 提供脱敏示例副本；真实 token 与运行时日志 / state 只留在 `~/.ai-memory-hook/`，不入库。

参考耗时：单次 hook 端到端约 0.5–0.9s（含解释器启动）；SessionStart 只注入 core 三槽，约 0.7k 字符；Stop/SessionEnd 走 `memory_absorb`，耗时 3–6s。

通道分工、逐客户端配置与坑位按系统分开写：[Windows](client-integration-windows.md)、[Linux](client-integration-linux.md)。这里只讲命令本身。
