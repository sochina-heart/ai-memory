# Garnet 安装

Garnet 用作查询向量缓存。可选部署为独立服务，示例目录 `/opt/garnet`，监听 `127.0.0.1:3278`。正式环境的 Garnet 可以不和记忆服务同机；地址写进 `AI_MEMORY_GARNET_URL` 即可。

## 安装步骤

需要 Linux、systemd 和 .NET SDK 10：

```bash
# 安装 .NET SDK 10 到 /opt/garnet/dotnet（按官方脚本或发行版包安装均可）
dotnet tool install garnet-server --tool-path /opt/garnet/bin --version 2.2.14
/opt/garnet/bin/garnet-server --version
```

创建配置 `/opt/garnet/garnet.conf`（权限 `600`，里面是明文密码）：

```json
{
  "Port": 3278,
  "Address": "127.0.0.1",
  "AuthenticationMode": "Password",
  "Password": "PASSWORD",
  "CheckpointDir": "/opt/garnet/data"
}
```

`AuthenticationMode` 必须是字符串 `Password`；配置文件是严格 JSON，不能写注释。不要把端口设成 `6379`（Redis 默认端口）或监听所有地址。

创建 systemd 用户服务（或系统服务），例如 `garnet.service`：

```ini
[Unit]
Description=Garnet cache
After=network.target

[Service]
User=ai-memory
WorkingDirectory=/opt/garnet
Environment=DOTNET_ROOT=/opt/garnet/dotnet
Environment=PATH=/opt/garnet/dotnet:/usr/bin:/bin
Environment=DOTNET_CLI_TELEMETRY_OPTOUT=1
ExecStart=/opt/garnet/bin/garnet-server --config-import-path /opt/garnet/garnet.conf
Restart=always

[Install]
WantedBy=default.target
```

用户级服务需要留在后台时执行 `loginctl enable-linger <user>`。启动并确认：

```bash
systemctl --user daemon-reload
systemctl --user enable --now garnet.service
systemctl --user is-active garnet.service
```

## 配置到记忆服务

在配置页的缓存配置档案里选择 `garnet`，或在 `.env` 写：

```env
AI_MEMORY_EMBED_CACHE_BACKEND=garnet
AI_MEMORY_GARNET_URL=redis://:PASSWORD@127.0.0.1:3278/0
```

密码里的 `@`、`:`、`/` 需要百分号编码。`AI_MEMORY_GARNET_URL` 必须带密码，否则回退内存缓存。

## 常见问题

- Garnet 2.2.14 需要 .NET 10；先确认 `dotnet --version` 与运行目录。
- 第一次运行 `dotnet` 可能打印遥测说明并安装开发证书；设置 `DOTNET_CLI_TELEMETRY_OPTOUT=1` 可关闭遥测。
- `dotnet tool install` 会拉取依赖 `Microsoft.Garnet`，安装后确认 `garnet-server --version`。
- 默认配置监听所有地址、端口是 `6379` 且认证为 `NoAuth`；本指南用 `3278` + `127.0.0.1` + `Password`。
- `Address` 在配置文件中保持 `127.0.0.1`；客户端通过 SSH 隧道或同机连接访问，不要暴露到公网。
- 没写密码或密码错误时，记忆服务会退回内存缓存，`memory_health` 的 `embed_cache` 显示实际实现。
