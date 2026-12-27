# 容器运行

一条命令起服务、管理界面和 Qdrant。前端在 `web/`，构建阶段打进镜像，由后端在 `8765` 同端口托管。同一次构建把 `ai_memory_retrieval`、`ai_memory_document`、`ai_memory_gm` 编进镜像里的虚拟环境。服务**不需要预先填 LLM / 嵌入 / Qdrant 密钥**：缺配置时照常监听，记忆工具返回不可用；在页面填好并选中 profile 后生效。密钥写进 `data/secrets.sqlite`，挂卷后重启不丢。访问令牌 `AI_MEMORY_ACCESS_TOKEN` 必须显式设置，未设置时 compose 直接报错，容器也不会在无鉴权状态下对外监听。

## 起服务

```bash
cp .env.example .env
# 在 .env 里填 AI_MEMORY_ACCESS_TOKEN 和 QDRANT_API_KEY（例如各用 openssl rand -hex 32 生成）
docker compose up -d --build
docker compose ps
```

默认只绑定宿主机 `127.0.0.1:8765`。要改监听地址或端口，用 `.env`：

```dotenv
AI_MEMORY_BIND=0.0.0.0
AI_MEMORY_PORT=8765
QDRANT_API_KEY=换成一个随机值
AI_MEMORY_ACCESS_TOKEN=换成一个随机值
```

- 容器内监听 `0.0.0.0`，compose 保持 `AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK=true` 并强制设置 `AI_MEMORY_ACCESS_TOKEN`；暴露到局域网时前面仍要终止 TLS，必要时再用 `AI_MEMORY_IP_ALLOWLIST` 限制来源。容器自身只监听 HTTP。
- `QDRANT_API_KEY` 同时给 Qdrant 和服务，必填，没有默认值；healthcheck 从容器环境读取该值，不出现在命令行参数里。

页面入口 `http://127.0.0.1:8765/`，配置页 `http://127.0.0.1:8765/dashboard/config`。首次启动入口脚本生成 `data/secrets.key`（权限 600）；页面保存配置依赖这把密钥。MCP 端点仍是 `/mcp`。页面与 API 同源，浏览器不用配 CORS；没有 `web/dist` 时后端只提供 API。

## 反代 Basic Auth + TLS

容器只监听 HTTP。对局域网/公网提供服务时，前面放一层终止 TLS 的反向代理，并在代理上做 Basic Auth；应用自己的 `AI_MEMORY_ACCESS_TOKEN` 继续保留，两层不要互相替代。

### 代理层配置模板

**nginx**（`/etc/nginx/conf.d/ai-memory.conf`）：

```nginx
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name ai-memory.example.com;

    ssl_certificate     /etc/letsencrypt/live/ai-memory.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/ai-memory.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    # 与 AI_MEMORY_MAX_HTTP_CONTENT_LENGTH 对齐
    client_max_body_size 64k;

    # 应用层 IP 过滤看到的是反代地址，来源限制放在这里
    # allow 192.168.0.0/16;
    # deny all;

    auth_basic           "ai-memory";
    auth_basic_user_file /etc/nginx/.htpasswd-ai-memory;

    location / {
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        # Basic 校验通过后，把上游 Authorization 换成应用的 bearer。
        # 客户端只拿 Basic 凭据；这里必须和容器里的 AI_MEMORY_ACCESS_TOKEN 一致。
        proxy_set_header Authorization "Bearer 换掉这个和-AI_MEMORY_ACCESS_TOKEN-一致的值";
        proxy_buffering off;          # streamable HTTP / SSE 需要
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
```

**Caddy**（`Caddyfile`，2.8+）：

```caddyfile
ai-memory.example.com {
    tls /etc/caddy/certs/ai-memory.crt /etc/caddy/certs/ai-memory.key
    # 也可以删掉上一行，让 Caddy 自动签发 Let's Encrypt 证书

    basic_auth {
        ai-memory $2a$14$换掉这里用 caddy hash-password 生成的哈希
    }

    request_body {
        max_size 64KB
    }

    reverse_proxy 127.0.0.1:8765 {
        header_up Host {host}
        header_up Authorization "Bearer 换掉这个和-AI_MEMORY_ACCESS_TOKEN-一致的值"
        flush_interval -1
    }
}
```

要点：

- 证书：公网域名用 `certbot certonly --nginx -d ai-memory.example.com` 或让 Caddy 自动签发；只能内网用时可以用自签证书（`openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=ai-memory.lan" -keyout ai-memory.key -out ai-memory.crt`），客户端要信任这张证书。裸机部署也可以不靠反代，直接用 `AI_MEMORY_TLS_CERT` / `AI_MEMORY_TLS_KEY` 让服务监听 HTTPS，但 Basic Auth 仍要反代。
- 账号：`sudo htpasswd -Bc /etc/nginx/.htpasswd-ai-memory ai-memory`（Caddy 用 `caddy hash-password`），文件权限收到 `640`。
- Host / Origin：客户端访问的是 `https://ai-memory.example.com`，`.env` 里设 `AI_MEMORY_ALLOWED_HOSTS=ai-memory.example.com`，浏览器要调 `/dashboard` 或 `/activity` 时把 `AI_MEMORY_ALLOWED_ORIGINS=https://ai-memory.example.com` 一起写上；否则 MCP Host 保护会先拒掉。
- 只给网页加 Basic、MCP 客户端继续直连 Bearer：把 `auth_basic` 挪进 `/dashboard` 和 `/activity` 两个 location，`/mcp` 单独一个 location 加 `auth_basic off;` 并且不要覆盖 `Authorization`，客户端照旧带 `Authorization: Bearer <token>`。一个请求只能有一个 `Authorization` 头，Basic 和 Bearer 不能同时由客户端发送。
- 容器侧：`AI_MEMORY_BIND=127.0.0.1`（默认）即可，反代和容器同机直连 `http://127.0.0.1:8765`；compose 默认关掉了非 loopback 的 token 强制检查，不要因此删掉 `AI_MEMORY_ACCESS_TOKEN`。
- 代理后面的来源过滤写在反代上（`allow` / `deny` 或条件路由）。应用的 `AI_MEMORY_IP_ALLOWLIST` / `AI_MEMORY_IP_DENYLIST` 匹配 TCP 对端地址，不信任 `X-Forwarded-For`；放在反代后面时它看到的是反代地址。
- 令牌轮换：换 `AI_MEMORY_ACCESS_TOKEN` 时把旧值放到稍后的 `.env` 的 `AI_MEMORY_PREVIOUS_TOKEN`，可选 `AI_MEMORY_PREVIOUS_TOKEN_UNTIL`（ISO-8601；未设则从进程启动起 24 小时）。同时更新上面代理配置里注入的 Bearer 值，否则反代仍会送旧令牌。到期后旧令牌返回 401。

## 页面配置

在配置页填三项并选中：

| 种类 | 必填字段 |
|---|---|
| 语言模型 | 模型名、接口地址、密钥 |
| 嵌入 | 模型名、接口地址、维度、密钥 |
| Qdrant | 主机 `qdrant`、端口 `6333`、gRPC `6334`、HTTPS 关、密钥同 `QDRANT_API_KEY`、集合名 |

语言模型和嵌入保存后可热切换，不用重启。Qdrant 的密钥已经由 compose 环境变量给出，页面只是把它写进密钥库；换成外部 Qdrant 时在这里改地址和密钥。

## 数据卷

| 卷 | 挂载点 | 内容 |
|---|---|---|
| `ai-memory-data` | `/app/data` | `secrets.key`、`secrets.sqlite`、`embed.json`、SQLite 缓存与队列、导出、备份 |
| `ai-memory-logs` | `/app/logs` | 服务日志 |
| `qdrant-storage` | `/qdrant/storage` | Qdrant 正文与向量 |

升级：`git pull && docker compose up -d --build`。回滚镜像时数据卷不动；跨嵌入模型/维度切换前先 `memory_export`。

卸载：`docker compose down -v` 会删掉全部卷和记忆，不可逆。只停服务用 `docker compose down`（不带 `-v`）。

## 与裸机部署的差别

- 容器默认 `AI_MEMORY_SECRET_POLICY=regex`，正则脱敏不依赖本地 ONNX 模型。要用 `both` / `model`，把 Guard int8 模型目录挂进来并设 `AI_MEMORY_GUARD_DIR`。
- 容器默认不开 Garnet / NATS / Graphiti，缓存和队列退回进程内存，图能力关闭。
- 容器不管理 TLS 证书；对外暴露由反代负责。裸机的 systemd、证书和备份说明见 [operations.md](../operations/operations.md)。
- 容器镜像含 `web/dist` 前端；裸机要自己 `cd web && npm run build`，后端才会托管页面。
- 密钥解密密钥在卷里；重新建卷后必须重新配置，旧 `secrets.sqlite` 打不开。
