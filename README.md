# 共享记忆服务

给 Codex / Claude Code 等编码智能体用的**自托管长期记忆服务**：走 MCP，正文和向量落在自己的 Qdrant，事实抽取、反思和总结走 OpenAI 兼容端点。单实例、少项目、长期运行，不是多租户 SaaS。

- Python 3.14（`uv.lock` 锁定依赖）；直接读写 Qdrant。
- 服务端提供 MCP（`/mcp`，Streamable HTTP）和同源 `/dashboard/*` 管理接口。
- 仓库里的 `ai-memory` 是**客户端 CLI**、薄封装 MCP；服务端代码在同仓库 `app/`。

编码智能体跨会话要记住三件事：项目里做过的决定、环境和工具事实、用户稳定的偏好。写入落原文，检索挑当前有效的内容，旧决定留版本链而不是抹掉。和其他记忆方案的差别见 [docs/design/memory-approaches.md](docs/design/memory-approaches.md)。

## 核心能力

- **写入即入库**：`memory_add` 原样保存，不经 LLM 改写；后台再抽事实、补核心槽、写实体关系，路径和命令不交给模型。
- **scope 与机器无关**：`project` 传 git remote、SVN 地址或稳定 slug，换机器、换系统都落同一份记忆；旧路径 scope 用 `memory_migrate_project` 迁走。
- **混合检索**：dense + 同进程扩展 `ai_memory_retrieval` 里的 BM25 + 可选 Graphiti 实体通道，加权 RRF + MMR 去近重；低分整页拒答（`no_relevant_match`），检索缺口记入 `GET /dashboard/search-gaps`。
- **核心记忆三槽**：每个 scope 一块 `who` / `where` / `task`（合计默认 2000 字），`memory_brief` 每次带上；替换留旧版，可 `memory_core_restore` 回退。
- **时间与版本**：`valid_from` / `invalid_at` / `as_of`、`expiration_date`、`supersedes`；`memory_get` 看过期和被取代条目，`memory_history` 展开版本链。
- **衰减与冷藏**：命中改排序权重，长期未用的非核心记忆标 `cold`（默认检索跳过，命中回热），不物理删除。
- **凭证脱敏**：正则 + 本地 ONNX 模型把密钥换成 `[REDACTED:种类]`，客户端用 `secret_ref` 保存真实值位置；缺指针明确标记。档位只能服务端设。
- **本地小模型选项**：可在配置页增加本地小模型档案（`provider=onnx` 直接跑 100–200MB 级 int8 ONNX 模型，或 `provider=openai` 接本地 OpenAI 兼容服务），后台任务按任务名和比例分流，失败默认回退主模型；默认关闭，不替换现网嵌入。
- **审核与持续整理**：`staging` 默认不进检索，审核页可采纳 / 拒绝，待审超时归档；「可合并」处理存量近重，可运行「AI 预审」让当前对话模型逐对给出合并 / 忽略 / 需人工建议与理由（也可在定时任务里按间隔自动预审），确认后才合并；后台 distill / evolve / 日终 summary / 核心补写，嵌入锁外算、写锁内落库、图库锁外投影。
- **运维与备份**：仪表盘管理运行时开关、配置档案、审核队列、检索缺口、图视图、活动趋势、备份与定时任务（含服务健康检查、负反馈回归和存量近重的独立频率与立即运行；任务按优先级错峰，间隔可在页面热改）；每日本地归档，可选 FTP / S3 / WebDAV，`memory_export` / `memory_import` 换集合或换模型。
- **召回测评**：在定时任务里按间隔重跑现网题面，`recall@5` / `top1` 只作前后对比的回归标尺；每次造题和跑分都归档题面与报告到 `data/questions/`、`data/reports/`，执行情况看「执行记录」，结果从 `/dashboard/eval-recall` 接口读。题面由记忆正文反推，只留服务器 `data/`，不进仓库。
- **评测与后台观测**：仪表盘「智能诊断」共 15 页，提供答案评测、诊断明细、缺口聚类、缺口提问、冲突建议、跨项目迁移、AI 决策汇总、标签建议、事实校验、参数调优、注入标记、重排评测、注入评测、改写评测和简报压缩；定时结果还可经置信度门槛做 LLM 复核、按类自动应用和统一 AI 决策汇总（代码默认关，NAS 正式环境已开启，可审计可回滚）；召回、答案级、查询改写、简报压缩评测完成后会与上一份报告或基线对比，超阈值写入健康报告并触发告警；后台 LLM 调用按任务统一记录结果、耗时、可用 token 和回退。

完整工具表和字段约定见 [docs/guides/usage.md](docs/guides/usage.md)。

## 架构

```text
Codex / Claude Code / 其他 MCP 客户端
        │
        ├── MCP  /mcp  ──┐
        └── CLI  ai-memory  ──┤
                         ▼
                 共享记忆服务（Granian，单 worker）
                         │
        ┌────────────────┼─────────────────┐
        ▼                ▼                 ▼
     Qdrant          OpenAI 兼容        Graphiti（可选）
   正文/向量/索引     embed / LLM         实体关系
        │
 Garnet / NATS / SQLite（可选缓存与异步队列）
```

客户端 CLI 把一次调用翻成 `tools/call`，省掉每个会话加载全部工具 schema 的开销，见 [docs/guides/cli.md](docs/guides/cli.md)。

## 快速开始

需要 Python 3.14、`uv`、一个 Qdrant 实例、OpenAI 兼容 LLM 与 embedding 端点；用默认脱敏档 `both` / `model` / `reject` 时还要本地 AstrLink Guard int8 模型目录（`model_int8.onnx`、`tokenizer.json`、`labels.json`）。工具链版本固定在 `.mise.toml`（Python 3.14.10 / uv 0.10.6 / Node 26.15.0 / npm 11.21.3 / Rust 1.100.1），可用 `mise install` 对齐；可选本地 ONNX 重排、注入检测和事实校验 NLI 模型说明见 [docs/operations/operations.md](docs/operations/operations.md)。分词和 BM25 在扩展 `ai_memory_retrieval` 里，文档切块在 `ai_memory_document` 里，旧密钥库的 SM3 / SM4 在 `ai_memory_gm` 里。容器镜像构建时会编进这三个扩展。裸机要自备 Rust 工具链并编进虚拟环境，否则导入 `app.retrieval`、`app.document_parser` 或 `app.gm_cipher` 会失败。

**容器**（带本地 Qdrant，在 `.env` 填好 `AI_MEMORY_ACCESS_TOKEN` 和 `QDRANT_API_KEY` 后起服务，其余配置在页面填；见 [docs/guides/docker.md](docs/guides/docker.md)）：

```bash
docker compose up -d --build
```

**裸机**：

```bash
git clone <your-fork-url> ai-memory && cd ai-memory
uv sync --frozen
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
cp .env.example .env    # 至少填 LLM、embedding、Qdrant，变量说明见 .env.example
uv run ai-memory-mcp         # 监听 127.0.0.1:8765，MCP 端点 /mcp
```

密钥可以留在 `.env`，也可以先 `uv run python -m app.migrate_secrets --dry-run` 核对，再去掉 `--dry-run` 迁到 `data/secrets.sqlite`，迁移后 `.env` 只留非敏感项。

本机以外访问必须设置 `AI_MEMORY_ACCESS_TOKEN` 并配 TLS 证书，不要关掉 `AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK`。`memory_health` 可看模型、缓存、队列、备份和图库配置状态；调用失败会在日志记一行短码。

接客户端（CLI 最快；Windows / Linux 启动器、hook 与逐客户端配置见 [docs/guides/cli.md](docs/guides/cli.md) 和 [docs/guides/client-integration.md](docs/guides/client-integration.md)）：

```bash
python cli/ai-memory.py health
python cli/ai-memory.py brief
python cli/ai-memory.py add "项目决定用 git remote 做 scope" --project github.com/org/repo
```

有 CA 文件时 CLI 走严格链校验（含 SAN 主机名校验），并可同时配置 `pin_sha256` 作双保险；没有 CA 文件时必须配置叶证书 `pin_sha256`（或环境变量 `AI_MEMORY_PIN`），为空则拒绝连接。

直接挂 MCP 的客户端指向 `/mcp`，带 `Authorization: Bearer <token>`；改过工具签名后要完全重启客户端。

## 日常使用约定

```text
memory_brief（开场）
  → 干活；缺上下文再 memory_search
  → 用户给出可复用的偏好 / 决策 / 命令 / 坑 → memory_add
  → 仅当任务失败或结果意外时，收尾再 memory_reflect
```

不要成功路径也 `reflect`，不要把同一句话同时 `add` 和 `reflect`。正文含凭证时必须同时传 `secret_ref`。项目记忆传 git remote、SVN 地址或 slug，全局偏好不传 `project`。

## 管理界面

浏览器通过同源 `/activity`、`/dashboard` 读写，不直接调 `/mcp`。React 19 + TypeScript + Vite，构建产物由后端在 `8765` 同端口托管，入口 `/`；没有 `web/dist` 时 MCP 和 API 照常，只是没有页面。

导航分四组共 10 个入口，支持三种布局：**左侧**（分组侧栏）、**顶部**（模块栏，悬停或点击模块展开页面下拉）、**左侧 + 顶部**（顶部模块 + 左侧当前分组的页面）。左下角或顶栏右侧的布局按钮可切换，选择保存在 `localStorage`；窄屏统一收成抽屉。

- **运行监控**：全局概览、请求记录（按日期 / 工具 / 结果筛选，分页看失败原因）。
- **记忆与检索**：记忆管理（列表 / 核心记忆三槽 / 记忆健康）、审核（待审队列 / 可合并（含 AI 预审）/ 已归档 / 技能草稿的确认与发布）、检索与图谱（智能检索 / 知识图谱 / 演化时间线）、智能诊断（答案评测 / 诊断明细 / 缺口聚类 / 缺口提问 / 冲突建议 / 跨项目迁移 / AI 决策汇总 / 标签建议 / 事实校验 / 参数调优 / 注入标记 / 重排评测 / 注入评测 / 改写评测 / 简报压缩）。
- **历史与维护**：数据维护（备份与恢复 / 项目维护的迁移和清空 / 保留策略）。
- **服务配置**：模型与存储（模型、向量、Graphiti、对象存储、缓存、队列）、文档解析（配置 / 记录）、系统设置（加密、字典、定时任务、应用配置、配置前缀对照）。

「登录」在左侧栏底部（顶部布局时在顶栏右侧），填入 `AI_MEMORY_ACCESS_TOKEN`；令牌只存 `sessionStorage`，不进 URL、不写 `.env`。私密记忆默认不列出，删除、迁移等写操作要二次确认。请求记录只从开启活动日志后的新调用开始，不补旧日志。

列表默认单行展示，超长内容省略，行右侧「查看」打开完整详情；时间统一为 `YYYY-MM-DD HH:mm`。导航支持主题切换：深空极光（默认）、苹果清透、海洋蓝调、翡翠轻商务、护眼豆沙绿、GitHub 浅色、暗夜霓虹共 7 套，每套主题的底色、文字、强调色、状态色、导航壳、圆角与阴影均走语义 CSS 变量（`html[data-theme]`），选择持久化到 `localStorage` 的 `ai-memory.theme`；入口在导航栏的主题选择器（顶栏布局在顶栏右侧，侧栏布局在侧栏底部）。标题区、指标卡、表格、按钮、输入框与下拉框按统一的尺寸与宽度节奏排版，暗夜主题使用深色控件与高对比焦点态。界面文案保持精简，字段说明与「可留空」提示放在输入框占位符中，合并标签页共用同一套标签条与内容间距；「备份与恢复」四张操作卡紧凑排列并把上次成功备份并入备份卡，「知识图谱」页的实体别名与合并面板默认收起。标签、徽章、按钮、禁用态与次要文字均跟随主题语义变量，暗色主题下不会出现写死的浅色块。主题清单来自 `web/themes/index.json`，每套主题是 `web/themes/<id>.css` 中用 `html[data-theme='<id>']` 声明变量的文件；按 [web/themes/README.md](web/themes/README.md) 复制一份主题、改主题标识并追加清单条目即可新增自定义主题，刷新页面即可切换，无需重新构建。

开发（先让服务监听本机 `8765`；Vite 把 `/activity`、`/dashboard` 代理到 `VITE_API_PROXY`，默认 `http://127.0.0.1:8765`）：

```bash
cd web
cp .env.example .env
npm ci && npm run dev      # 另有 lint / build / preview
```

服务端默认放行 `http://localhost:5173` 和 `http://127.0.0.1:5173`。生产构建 `cd web && npm run build` 产出 `web/dist`（`VITE_API_BASE` 留空走同源），容器构建会自动执行；独立域名直连时把 `VITE_API_BASE` 设为服务源重新构建，并把页面来源加入 `AI_MEMORY_ACTIVITY_ORIGINS`，HTTPS 证书需被浏览器信任。临时让本地页面连远程后端时，把 `VITE_API_PROXY` 指到远程的 HTTPS 源（如 `VITE_API_PROXY=https://host:8443 npm run dev`）。

## 部署

systemd 单元、TLS、证书、缓存与队列后端、备份、迁移和排障见 [docs/operations/operations.md](docs/operations/operations.md)。版本发布用 `scripts/release.py`，只在 `master` 上打 tag；前端单独发布用 `scripts/deploy-frontend.sh`，目标主机、端口和页面目录可用 `DEPLOY_HOST`、`DEPLOY_PORT`、`WEB_ROOT` 覆盖，本机系统 ssh_config 异常时可用 `SSH_CONFIG=/dev/null` 绕过。

生产默认用 Garnet 做嵌入缓存、NATS 做异步整理队列、Graphiti 单独跑图库；缺这些服务时缓存和队列退回进程内存，图能力关闭，Qdrant 读写照常。部署前备份 `app/`、`data/` 和配置；只同步代码与配置，不要上传 `docs/`、`tests/` 或虚拟环境。目标机器要用它自己的 Python 3.14 再编一次 `ai_memory_retrieval`、`ai_memory_document` 和 `ai_memory_gm`。扩展在虚拟环境里，不会跟着 `app/` 过去。只拷 `app/` 时，目标环境还要已安装 `defusedxml`（`uv sync --frozen` 会装），备份用它解析远端 XML。Qdrant 主机名校验默认开启；设 `AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME=false` 后，同 CA 签发的其他名字也会被接受，启动日志会打 warning。

## 开发

```bash
uv sync --frozen --group dev
uv pip install 'maturin>=1.8,<2'
.venv/bin/maturin develop --release --manifest-path native/ai_memory_retrieval/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_document/Cargo.toml
.venv/bin/maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml
uv run ruff check && uv run ruff format --check
uvx semgrep scan --config .semgrep/rules.yml --error --metrics=off app cli scripts guard_service.py
uv run pytest
```

集成测试默认跳过，打专用集合时设 `AI_MEMORY_INTEGRATION=1`。检索评测分两套：`tests/eval_set.py` 固定小语料做 CI 回归；`scripts/eval-recall.py` 跑现网自造题标尺，**题面由记忆正文反向生成，数字偏高，只用于前后对比，不是对外质量分**。记录见 [docs/testing/eval-history.md](docs/testing/eval-history.md)。

代码只允许 Python 3 通用写法：异常捕获写 `except (A, B):`，不用 3.14 专属的无括号形式（PEP 758）。`[tool.ruff] target-version` 固定 `py313`，否则 `ruff format` 会把括号剥回去；hook 由 3.13 解释器执行，无括号写法会直接 SyntaxError。

## 边界与取舍

- 没有多租户 / owner 隔离：一把 token，scope 为 global、project，以及项目可绑定的共享组（group）。
- 不管客户端上下文窗口（滑动和挤出留给客户端）；没有会话记忆层。
- 不做端到端加密，远程备份可用 AES-GCM 加密。
- 图是可选附加层，Qdrant 始终是正文的真相源。
- 没有可对外比较的公开基准（见 [docs/design/open-questions.md](docs/design/open-questions.md)）；明确不做与暂不排期的项见 [docs/plans/remaining.md](docs/plans/remaining.md)。

## 文档

- [工具、scope、写入与检索](docs/guides/usage.md)
- [客户端 CLI 与 hook](docs/guides/cli.md)
- [Windows 客户端接入](docs/guides/client-integration-windows.md) / [Linux 客户端接入](docs/guides/client-integration-linux.md)
- [容器运行](docs/guides/docker.md)
- [部署与运维](docs/operations/operations.md)
- [常见记忆做法对照](docs/design/memory-approaches.md)
- [评测记录](docs/testing/eval-history.md)
- [测试跑法与数据清理](docs/testing/tests.md)
- [性能测量](docs/design/performance.md)
- [设计取舍与未决问题](docs/design/open-questions.md)
- [可以拆成扩展的计算](docs/design/native-extensions.md)

## 许可证

MIT，见 [LICENSE](LICENSE)。
