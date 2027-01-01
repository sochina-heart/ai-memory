# 代码扫描与安全扫描报告（2027-01-01）

本次为只读扫描，未修改业务代码、配置或依赖，未连接数据库与服务。结论基于源码回读与实测工具输出；原始输出保存在仓库外 `/tmp/scan-report-20270101-214731/`。

## 结论先行

- **代码扫描**：1 项 Medium（CI 静态检查失败）、2 项 Low/Info；**安全扫描**：1 项 Medium（本地忽略文件中的明文凭据）、1 项 Low。无 Critical/High。
- **最紧急 3 项**：
  1. `ruff check` 1 错误 + `ruff format --check` 18 文件不通过，当前 HEAD 会直接导致 CI 失败（`app/ai_memory_mcp.py:146`）。
  2. 本地 `.env` 与两个 `.env.bak-*` 含真实形态凭据；未入库但留在工作树内，需移出仓库目录并评估轮换。
  3. `app/graphiti_backup.py` 远端路径校验仅靠 `startswith` + 允许 `..` 的正则，建议收紧纵深防御（当前无 MCP 可控触发路径）。
- **依赖漏洞**：uv.lock（79 包）、web/package-lock.json（92 包）、3 个 Cargo.lock 均为 0 漏洞。
- **上次报告（2026-12-27）的 H1/H2/M1–M6/L2/L4 已逐项核实修复**，详见文末。

## 扫描范围与工具版本

- 仓库：`/home/sochina/work/python/ai-memory`，分支 `dev`，工作树干净。
- 手写源码：`app/`、`cli/`、`scripts/`、`web/src/`、`native/*/src/`、`guard_service.py`、`scripts/container-entrypoint.py`。
- 部署与配置：`Dockerfile`、`docker-compose.yml`、`.github/workflows/ci.yml`、`.semgrep/rules.yml`、`pyproject.toml`、`web/package.json`、`web/vite.config.ts`。
- 依赖清单与锁文件（安全扫描只读）：`uv.lock`、`requirements.txt`、`web/package-lock.json`、`native/*/Cargo.lock`。
- 按项目规范跳过：`.venv/`、`node_modules/`、`dist/`、`native/*/target/`、`__pycache__/`、测试源码与测试文件、文档、AI 工具目录；大文件/模型权重仅由工具按默认策略略过。

| 工具 | 版本 | 用途 |
|---|---|---|
| ruff | 0.14.14 | `ruff check .`、`ruff format --check .`、补充 `--select S` |
| semgrep | 1.189.0 | 项目规则 `.semgrep/rules.yml` + 社区规则 `p/python p/javascript p/typescript` |
| gitleaks | build version | `gitleaks dir .`、`gitleaks git .`（332 commits） |
| trivy | 0.77.0 | `trivy fs --scanners vuln,secret,misconfig` |
| osv-scanner | 2.8.0 | `osv-scanner scan source -r .` |
| npm / node | 11.21.3 / 26.15.0 | `npm run lint`、`npm run build`、`npm audit` |
| cargo-audit | 0.23.0 | 3 个 `Cargo.lock`（RustSec 1726 条公告） |
| hadolint | 2.17.0 | `Dockerfile` |

## 自动工具结果

| 项目 | 命令 | 实测结果 |
|---|---|---|
| Python 静态检查 | `ruff check .` | **失败**：1 个 I001（`app/ai_memory_mcp.py:146`） |
| Python 格式 | `ruff format --check .` | **失败**：18 文件需重排，310 文件通过 |
| 项目安全规则 | `semgrep scan --config .semgrep/rules.yml --error --metrics=off app cli scripts guard_service.py` | 0 发现（146 文件，3 规则） |
| Semgrep 社区规则 | `semgrep scan --config p/python --config p/javascript --config p/typescript --severity=WARNING --metrics=off ...` | 9 发现，全部核实为误报（见下） |
| 补充安全规则 | `ruff check --select S ...` | 52 命中，抽样核实为固定标识符/白名单列 SQL、可控 URL 构造与 FTP/TLS 显式开关 |
| 前端静态与构建 | `npm run lint`、`npm run build`（`web/`） | 0 错误、74 条 React 规范警告；tsc + Vite 构建通过（575 kB chunk 警告） |
| 前端依赖审计 | `npm audit --json` | 0 漏洞 |
| Rust 依赖 | `cargo audit -f native/*/Cargo.lock` | 0 漏洞（3 个 crate） |
| 多生态依赖 | `osv-scanner scan source -r .` | 0 漏洞（uv.lock、package-lock、3 个 Cargo.lock） |
| 文件系统漏洞/密钥/配置 | `trivy fs --scanners vuln,secret,misconfig` | 1 CRITICAL 误配置（DS-0031，误报）+ `.pytest_cache` 2 条测试串命中；0 依赖漏洞 |
| Dockerfile | `hadolint Dockerfile` | 3 warning、1 info（apt 未钉版本、pipefail、ENV 名称误判、非数字 UID） |
| 密钥扫描 | `gitleaks dir .` / `gitleaks git .` | 工作目录 34 条（本地忽略文件 + 测试夹具/缓存），Git 历史 17 条（全部为测试夹具） |
| pip-audit | `pip-audit -r requirements.txt` | **执行失败**（隔离 venv 的 ensurepip 报错，环境限制）；Python SCA 已由 osv-scanner + trivy 覆盖 |

## 代码扫描明细

### Medium

**C1. 当前 HEAD 无法通过项目自带 CI 静态检查**

- 位置：`app/ai_memory_mcp.py:146`；格式失败另涉及 `app/ai_memory_background.py`、`app/ai_memory_runtime.py`、`app/backup.py`、`app/backup_gate.py`、`app/graphiti_backup.py`、`app/qdrant_backup.py`、`app/secret_store.py`、`app/skill_drafts.py`、`app/state_backup.py` 及 10 个 `tests/test_backup_*.py` 等共 18 文件。
- 证据：`ruff check .` 报 `I001 Import block is un-sorted or un-formatted`，`ruff check --diff` 显示 `from app.ai_memory_background import memory_backup_restore_all as _memory_backup_restore_all  # noqa: E402` 超过 100 字符行宽，需拆成括号形式；`.github/workflows/ci.yml:25-29` 的 `ruff check` 与 `ruff format --check` 会直接失败。新增导入来自提交 `13cf898`。
- 影响：PR/推送到主分支的 CI 门禁必失败，且掩盖后续真正的问题。
- 建议：在业务提交中同步执行 `ruff check` 与 `ruff format`（`--fix` 由用户确认后再执行，本次扫描未修改）。

### Low / Info

- **L1** `app/graphiti_backup.py:24,192,201,215`：`_ROOT = ^/[A-Za-z0-9._/-]+$` 允许 `..` 路径段，`upload()`/`download()`/`restore()` 仅用 `startswith(root + "/")` 判断包含关系。当前调用点由 `restore_root` + UTC 时间戳构造且 `store.owns(name)` 限定归档名，没有 MCP 可控的穿越路径；但作为 SSH 远端写文件的防御边界偏弱。建议用 `PurePosixPath` 归一化后校验 `is_relative_to(root)`，并拒绝 `..`。
- **L2** `app/ai_memory_background.py:135`、`app/ai_memory_runtime.py:2006`、`app/store.py:303,343`、`cli/ai-memory.py:1026,1039,1071`：8 处 MD5/SHA-1 仅用于精确文本指纹或本地缓存键（已有 `# nosemgrep: ai-memory-weak-hash`），项目规则已放行；但按项目规范可统一改用 `hashlib.new("md5"/"sha1", ..., usedforsecurity=False)`（`app/skill_drafts.py:221` 已如此），摘要值不变且可同时消除社区规则告警。

## 安全扫描明细

### Medium

**S1. 本地忽略文件中的明文凭据留存于工作树**

- 位置：`.env:5`、`MEM0_GRAPHITI_PASSWORD`；`.env.bak-20261205143443:1,7,11,15` 与 `.env.bak-20261205143446:1,7,11,15`（`MEM0_API_KEY`、`MEM0_EMBED_API_KEY`、`MEM0_QDRANT_API_KEY`、`MEM0_NEO4J_PASSWORD`）。
- 证据：gitleaks 命中 7 条 `generic-api-key`；脱敏检查确认值为非占位符的真实形态凭据，权限均为 `0600`。`git ls-files` 与 `gitleaks git` 确认这些文件被 `.gitignore` 忽略、未进入 Git 历史；`git log` 中的 17 条命中均为测试夹具假值。
- 影响：不是公开泄露，但仓库目录一旦被整体备份、同步或误打包，包含 API Key 与数据库口令的 `.env.bak-*` 会随之扩散。
- 建议：将 `.env.bak-*` 移出仓库工作目录到受控备份位置并评估轮换对应密钥；`.env` 保持忽略与 `0600`；如需保留历史备份，使用加密存储而非明文副本。

### Low

- **S2** `web/src/pages/GraphPage.tsx:31,47-59`：已补齐 SRI（`sha384-...`）与 `crossOrigin="anonymous"`，H2 的脚本篡改风险已消除；但仍依赖 `unpkg.com` 外部 CDN，断网或 CDN 下线会导致图谱页不可用。可考虑自托管 `vis-network` 静态资源。

## 已排除的误报与待确认项

- **Semgrep 社区规则 9 项**：8 项为上述非安全用途 MD5/SHA-1 指纹或缓存键，1 项为 `cli/ai-memory.py:630` 的 `os.chmod(HOOK_BASE, 0o700)`（收紧而非放宽权限，规则误判）。
- **Trivy DS-0031 CRITICAL（`Dockerfile:78`）**：告警称 `AI_MEMORY_SECRET_POLICY=regex` 为疑似密钥；回读确认它是脱敏策略名称（合法值 `regex`/`none` 等），不含任何凭据，判为误报。
- **gitleaks Git 历史 17 项**：逐条抽样核对 `tests/test_guard_live.py:20`、`tests/test_markdown_export.py:103`、`tests/test_policy.py:54` 等，均为固定假字符串（如 `AKIAABCDEFGHIJKLMNOP`、`ghp_abcdef...`），用于测试脱敏逻辑，非真实凭据。
- **Trivy `.pytest_cache/v/cache/nodeids` 2 项**：pytest 缓存的测试路径/字符串，同属测试夹具误报。
- **ruff `--select S` 52 项**：抽样核对 S608（`app/activity_analytics.py:134`、`app/dedupe_candidates.py:176`、`app/review_archive.py:122`、`app/review_queue.py:258`、`scripts/purge_test_data.py:57`）均为固定表名/白名单列配合绑定参数或转义路径；S310/S321/S323 为用户可配置的 URL/FTP/TLS 行为，默认启用证书校验与主机名校验。
- **待确认 / 未验证**：`pip-audit` 因本机隔离 venv 的 `ensurepip` 失败未能执行；容器镜像未指定，未运行 `trivy image`；Rust 未运行 `cargo clippy`/`cargo test`（`cargo audit` 已覆盖依赖漏洞）；未做动态/运行时测试。

## 上次报告（2026-12-27）问题复核

| 编号 | 状态 | 核实依据 |
|---|---|---|
| H1 FTPS 不校验证书 | 已修复 | `app/backup.py:788-791` 使用 `ssl.create_default_context()` 并支持 `ca_file`，`ftp.prot_p()` 已调用 |
| H2 无 SRI 的 CDN 脚本 | 已修复 | `web/src/pages/GraphPage.tsx:31,50-51` 已设置 `integrity` 与 `crossOrigin` |
| M1 Compose 无鉴权暴露 | 已修复 | `docker-compose.yml:34,41` 强制要求 `AI_MEMORY_ACCESS_TOKEN` 且 `AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK=true`；`app/ai_memory_runtime.py:172` 默认 `True` |
| M2 401 未清除 token | 已修复 | `web/src/session.tsx:47-49` 401 时调用 `writeToken('')` 并清空登录态 |
| M3 转录导入任意读 | 已修复 | `app/transcript_import.py` 增加 `AI_MEMORY_TRANSCRIPT_ROOTS` 与 `_within()` 校验 |
| M4 URL userinfo 入日志 | 已修复 | 新增 `app/url_display.py`，`app/backup.py:795` `public_url()` 剥离 userinfo/query/fragment |
| M5 运维脚本 TLS/注入 | 已修复 | `scripts/deploy-backend.sh` 使用 `shquote()`、`StrictHostKeyChecking=yes`、`--cacert` |
| M6 构建工具链未固定 | 已修复 | `Dockerfile:18,33-34,56` 固定 uv 镜像 digest、rustup 脚本 SHA-256 与工具链版本 `1.101.0` |
| L2 CI 未锁 digest | 已修复 | `.github/workflows/ci.yml:12,15,33-34` 锁定 action digest、semgrep 版本并覆盖 `web/src` |
| L4 Qdrant 默认 key | 已修复 | `docker-compose.yml:8` 改为 `${QDRANT_API_KEY:?set QDRANT_API_KEY}`，未发布宿主机端口 |

## 优先处理顺序

1. C1（恢复 ruff check / format 通过，解除 CI 失败）
2. S1（移出 `.env.bak-*` 明文副本并评估凭据轮换）
3. L1（收紧 Graphiti 远端路径校验）、L2（统一 `usedforsecurity=False`）、S2（视需要自托管 vis-network）
