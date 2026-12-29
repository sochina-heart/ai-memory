# 代码扫描与安全扫描报告（2026-12-27）

本次为只读扫描，未修改业务代码，未连接数据库或服务。结论基于源码与实测验证。

## 扫描范围

- 手写源码：`app/`、`cli/`、`scripts/`、`web/src/`、`native/*/src/`、`guard_service.py`
- 部署与配置：`Dockerfile`、`docker-compose.yml`、`.github/workflows/ci.yml`、`.semgrep/rules.yml`、`.env.example`、`pyproject.toml`、`web/package.json`、`web/vite.config.ts`
- 按项目扫描规范跳过：`.venv/`、`node_modules/`、`dist/`、`native/*/target/`、测试目录与测试文件、文档、锁文件、大文件、AI 工具目录（`.workbuddy/` 等）

## 自动化扫描结果

| 项目 | 命令 | 结果 |
|---|---|---|
| Python 静态与格式 | `ruff check .`、`ruff format --check .` | 通过（328 文件） |
| 项目安全规则 | `semgrep scan --config .semgrep/rules.yml --error --metrics=off app cli scripts guard_service.py` | 0 发现（133 文件） |
| Semgrep 社区规则 | `semgrep scan --config p/python --config p/javascript --config p/typescript --severity=WARNING ...` | 8 发现，均为 MD5/SHA1 非安全指纹（`app/ai_memory_background.py:128`、`app/ai_memory_runtime.py:1996`、`app/store.py:303,342`、`cli/ai-memory.py:951,964,996`）与 `0o700` 目录权限误报（`cli/ai-memory.py:605`） |
| 前端静态与构建 | `npm run lint`、`npm run build`（`web/`） | 0 错误（71 条 React 规范警告）；TypeScript 与 Vite 构建通过 |
| Rust 依赖 | `cargo audit -f <crate>/Cargo.lock`（3 个 crate） | 0 漏洞 |

社区规则中 MD5/SHA1 命中项均已核实为带 `# nosemgrep: ai-memory-weak-hash` 注释的精确文本指纹/缓存键，不用于安全决策；`0o700` 为收紧 hook 目录权限，属规则误报。

## 高危

### H1. FTPS 备份不校验证书，FTP 凭据可被中间人窃取

- 位置：`app/backup.py:595`、`app/backup.py:145`、`app/backup.py:731-737`
- 证据：`ftp_client()` 返回 `ftplib.FTP_TLS()` 时未传 `context`；实测 Python 3.14 下 `ftplib.FTP_TLS.__init__` 在 `context is None` 时使用 `ssl._create_stdlib_context()`，其 `check_hostname=False`、`verify_mode=0 (CERT_NONE)`。`AI_MEMORY_BACKUP_TLS` 默认 `True`，`_connect_ftp()` 随后调用 `ftp.login(settings.ftp_user, settings.ftp_password)` 并上传归档。
- 影响：备份正文由 AES-GCM 加密（`app/backup.py:249-257`），但 FTP 账号密码在 TLS 握手中可被伪造证书的服务端获取。
- 建议：传入显式 `ssl.create_default_context()`；如目标为自签证书，提供受控 CA 或证书指纹校验选项，而非全局关闭校验。

### H2. 已登录仪表盘加载无 SRI 的第三方 CDN 脚本

- 位置：`web/src/pages/GraphPage.tsx:31,47-59`、`web/src/api.ts:30,60-66`
- 证据：`VIS_URL = 'https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js'`，`loadVis()` 动态创建 `<script>` 仅设置 `src`/`async`，无 `integrity` 与 `crossOrigin`。
- 影响：CDN 或包内容被篡改后可在应用同源执行任意 JS，读取 `sessionStorage['ai-memory-activity-token']` 并调用已鉴权的 `/dashboard/*` 接口。
- 建议：自托管/vendor 该静态资源，或为固定版本加上经校验的 `integrity`（SRI）与 `crossOrigin="anonymous"`。

## 中危

### M1. Compose 默认可暴露无鉴权服务

- 位置：`docker-compose.yml:24,26,34,41`、`Dockerfile:76`、`app/ai_memory_mcp.py:274-278`、`app/ai_memory_background.py:4620-4639`
- 证据：容器内监听 `0.0.0.0`、`AI_MEMORY_ACCESS_TOKEN` 默认空、`AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK=false` 关闭非回环启动自检；空 token 时 `BearerTokens.check` 放行 admin，未安装 `BearerAuthMiddleware`。
- 影响：默认仅发布到 `127.0.0.1`（`docker-compose.yml:24`），一旦设置 `AI_MEMORY_BIND=0.0.0.0` 即无凭据暴露 `/mcp`、`/dashboard/*`、`/activity/api`、`/metrics`。
- 建议：将 `AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK` 默认改为 `true` 或要求必须设置 `AI_MEMORY_ACCESS_TOKEN`，并在文档明确外绑前必须配置 token 与 IP 白名单。

### M2. 前端 token 存于 `sessionStorage`，401 后未清除

- 位置：`web/src/api.ts:30,60-66`、`web/src/session.tsx:35-49`、`web/src/components/LoginControl.tsx:25-29,41,46-47`、`web/src/App.tsx:821`
- 证据：token 持久化在脚本可读的 `sessionStorage['ai-memory-activity-token']`；401 时 `SessionProvider` 只设置 `healthError`，不删除 token，登录状态仅按 token 真值判断。
- 影响：配合 H2 可使窃取的 token 持续有效且 UI 误导用户仍处于已登录状态。
- 建议：401 时清除 token 并同步登录态；对高敏感部署改用 HttpOnly Cookie 或内存态 + 短有效期。

### M3. 转录导入可读取服务器任意文本文件

- 位置：`app/transcript_import.py:203-230`
- 证据：MCP `path` 参数仅做 `Path(raw).expanduser().resolve(strict=False)`，未限制在某个允许根目录内；`list_transcript_files` 筛选 `.jsonl/.json/.txt` 后最多读取 512 KiB 并送入 `memory_absorb`（LLM）。
- 缓解：工具为 admin-only（未列入 `access_tokens._WRITE`），无回写，日志仅记 basename。
- 建议：引入可配置导入根目录并做路径包含性校验，拒绝符号链接逃逸。

### M4. Webhook / 备份 URL 的 userinfo 进入日志与状态文件

- 位置：`app/audit_webhook.py:61`、`app/ai_memory_mcp.py:397`、`app/audit_webhook.py:159,164`、`app/backup.py:428,677,686`、`app/ai_memory_background.py:3728,3733-3735`
- 证据：`display_url = f"{parsed.scheme}://{parsed.netloc}"` 保留了 `user:pass@`，与上方「logs keep only scheme and host」注释不符；备份流程返回的完整 URL 会写入 `backup-state.json` 与 `memory_backup` 响应。
- 建议：日志与状态一律用 `parsed.scheme://{parsed.hostname}:{parsed.port}`，剥离 userinfo、路径与查询参数；或把凭据完全移出 URL。

### M5. 运维脚本关闭 TLS 校验且存在环境变量注入

- 位置：`scripts/cleanup_test_data.sh:40-46,91,126-134`、`scripts/deploy-backend.sh:25,78-90,112-123,131`、`scripts/deploy-frontend.sh:31-32,58-60,93-98,136-138`
- 证据：`QdrantClient(..., https=True, verify=False)` 携带 `AI_MEMORY_QDRANT_API_KEY`；Neo4j 回退使用 `bolt+ssc://`；`redis.Redis.from_url('$AI_MEMORY_GARNET_URL')` 等把环境变量直接拼进单引号 Python/远程 shell 字面量，含 `'` 可逃逸执行任意命令；健康检查使用 `curl -sk`，SSH 使用 `StrictHostKeyChecking=accept-new`。
- 建议：环境变量通过 `os.environ` / `shlex.quote` 传入而非字面量拼接；脚本使用受控 CA 而非 `verify=False`/`-k`；固定已知主机密钥。

### M6. 构建工具链未固定

- 位置：`Dockerfile:13-14,21,35-36,57`
- 证据：`curl https://sh.rustup.rs | sh` 搭配浮动 `--default-toolchain stable`，使用第三方镜像与可变标签 `ghcr.io/astral-sh/uv:0.9`，均无校验和或 digest 固定。
- 建议：固定 rustup/uv 版本与镜像 digest，校验安装脚本哈希；运行镜像已降为非 root（`Dockerfile:89`）。

## 低危

- **L1** `guard_service.py:28-32,278-282,397-399`：`GUARD_ACCESS_TOKEN` 未设置时 `_authorized()` 直接返回 `True`，`/v1/detect|redact|restore` 无鉴权失败限流；默认绑定 `127.0.0.1`，若改绑 `0.0.0.0` 将暴露无鉴权推理。
- **L2** `.github/workflows/ci.yml:12,15,33-34`：`actions/checkout@v4`、`astral-sh/setup-uv@v5` 与 `uvx semgrep` 未锁定 digest/版本；CI 的 Semgrep 只扫 Python，不覆盖 `web/`。
- **L3** `web/vite.config.ts:46,58,63`：`/activity` 与 `/dashboard` 开发代理 `secure: false`，代理 HTTPS 上的 `Authorization: Bearer` 可被 MITM。
- **L4** `docker-compose.yml:8,10,33`：Qdrant API key 默认 `local-dev-key` 并出现在 healthcheck 命令行；Qdrant 未发布宿主机端口且位于内网，影响范围受限。
- **L5** `pyproject.toml:21,35-37`：`cryptography>=43` 无上界，默认 PyPI 镜像为第三方源（由 `uv.lock` 与 `uv sync --frozen` 缓解）。

## 已核实无问题的防护项

- **注入类**：SQLite/DuckDB 使用 `?` 绑定参数（`app/sqlite_store.py`、`app/injection_guard.py:375-405,449-457`、`scripts/purge_test_data.py:55,112`）；Qdrant 过滤用 `models.MatchValue/MatchAny`；Cypher 用 `$` 参数；无 `shell=True`、`eval/exec/pickle/yaml.load`，`subprocess.run` 均为 argv 列表。
- **路径与解析**：静态站点 `app/static_site.py:44-59` 强制位于 `dist` 内；导出 `app/markdown_export.py:128`、文档解析 `app/document_parser.py:340-368`、摄入 `app/document_ingest.py:463-470` 均有路径限制；XML 使用 `defusedxml`（`app/backup.py:836`），tar 归档限制大小/数量且不落盘解压。
- **Web**：`web/src` 无 `dangerouslySetInnerHTML` 或 HTML/XSS 汇点；`web/src/route.tsx:85,132-141,195-202` 清理 `token`/`access_token`/`authorization`；API URL 由构建期 `VITE_API_BASE` 构造；`app/activity.py:573-581,730-732` 严格白名单校验 `Origin`；Bearer 认证无 Cookie，CSRF 不适用。
- **凭据与加密**：`git ls-files` 与 `.env.example` 复核未见真实入库凭据；新存储默认 X25519 + AES-256-GCM-SIV，临时密钥与 `os.urandom(12)` nonce（`app/cipher_suite.py:13`、`app/aead_cipher.py:47-80`）；SM4-CBC 使用新随机 IV、域分离 HMAC-SM3 KDF、encrypt-then-MAC 与常量时间比较（`app/gm_cipher.py:72-96`、`native/ai_memory_gm/src/lib.rs:272-328`）。
- **服务侧**：非回环鉴权 fail-fast、DNS-rebinding 防护（`app/ai_memory_background.py:4544-4548`）、SHA-256 哈希的 scoped token 与过期/宽限期、默认拒绝的工具与仪表盘白名单（`app/access_tokens.py:108-215,414-469`）、请求体上限与认证失败限流（`app/http_limits.py:354-507`）、无密钥日志路径（`app/policy.py:422-441`）。

## 优先处理顺序

1. H1（FTPS 证书校验）→ H2（CDN SRI/自托管）+ M2（401 清 token）
2. M1（Compose 鉴权默认值）→ M4（URL userinfo 脱敏）
3. M3（导入根目录限制）→ M5（运维脚本注入与 TLS）→ M6 / L1–L5
