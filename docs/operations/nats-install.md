# NATS 安装

NATS 用作事实整理队列（JetStream 持久工作队列）。可选部署为独立服务，示例目录 `/opt/nats`，监听 `127.0.0.1:4222`，监控 `127.0.0.1:8222`。

## 安装步骤

下载对应架构的 `nats-server` 二进制（推荐 2.15.3 或当前稳定版）并安装到 `/opt/nats`：

```bash
mkdir -p /opt/nats/bin /opt/nats/data
# 将 nats-server 放到 /opt/nats/bin/nats-server 并赋予执行权限
chmod 755 /opt/nats/bin/nats-server
/opt/nats/bin/nats-server --version
```

生成 bcrypt 密码哈希（明文只放在 `/opt/nats/client.env`，两份文件权限均为 `600`）：

```bash
nats-server --bcrypt PASSWORD
```

写入 `/opt/nats/nats-server.conf`：

```text
host: 127.0.0.1
port: 4222
http_port: 8222

authorization {
  users = [
    { user: "ai-memory", password: "$2a$11$REPLACE_WITH_BCRYPT_HASH" }
  ]
}

jetstream {
  store_dir: "/opt/nats/data"
}
```

注意：服务版本只认 `http_port`，写 `http_host` 会启动失败；`host: 127.0.0.1` 会同时把监控端口绑在本机，域名或公网地址不可达。

创建 systemd 服务，例如 `/etc/systemd/system/nats-server.service`：

```ini
[Unit]
Description=NATS Server
After=network.target

[Service]
User=ai-memory
WorkingDirectory=/opt/nats
ExecStart=/usr/bin/nats-server -c /opt/nats/nats-server.conf
Restart=always

[Install]
WantedBy=multi-user.target
```

用户级服务需要留在后台时执行 `loginctl enable-linger <user>`。启动并验证：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nats-server
curl -fsS http://127.0.0.1:8222/healthz           # {"status":"ok"}
curl -fsS http://127.0.0.1:8222/jsz
```

## 配置到记忆服务

在配置页的队列配置档案里选择 `nats`，或在 `.env` 写：

```env
AI_MEMORY_DISTILL_BACKEND=nats
AI_MEMORY_NATS_URL=nats://ai-memory:PASSWORD@127.0.0.1:4222
```

密码里的 `@`、`:`、`/` 需要百分号编码。另可设置 `AI_MEMORY_NATS_STREAM`（默认 `ai-memory-distill`）、`AI_MEMORY_NATS_SUBJECT`（默认 `ai-memory.distill`）、`AI_MEMORY_NATS_DURABLE`（默认 `ai-memory-distill`）；这些字段存在 `data/secrets.sqlite` 时优先使用。连不上或未配置时退回内存队列。

## 常见问题

- 2.10 系列配置里写 `http_host` 会启动失败，只认 `http_port`。
- 默认端口 `6379` 是 Redis 的，不要把 NATS 配到同端口；`4222` 是客户端端口，`8222` 是监控端口。
- `authorization` 只保护 `4222`；`8222` 的 `/healthz`、`/varz`、`/jsz` 不鉴权，必须保持 `host: 127.0.0.1` 仅本机监听。
- 无密码连接会被拒绝（`Authorization Violation`）；连接串 `nats://ai-memory:PASSWORD@127.0.0.1:4222` 可用。
- JetStream work queue 流默认最多 256 条，满了拒绝新消息；消费端取走并确认后条数才下降。
- `stream_info` 在确认返回当下可能暂时还是旧条数，稍等再查。
