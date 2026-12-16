# 2026-12-16 pending settings gates

页面配置：IP 黑白名单、告警 webhook、审计 webhook、访问令牌轮换。产品代码已在 `app/secret_store.py`、`app/http_limits.py`、`app/metrics.py`、`app/ai_memory_runtime.py`、`app/ai_memory_background.py`。只补测试，不要改产品代码。

## IP 名单

- 保存 `app` 时 `ip_allowlist=10.0.0.0/8`、`ip_denylist=10.1.2.3/32` 会规范化进 public，并经 `export_environ` 写成 `AI_MEMORY_IP_ALLOWLIST` / `AI_MEMORY_IP_DENYLIST`。
- `not-an-ip` 拒绝保存，错误里带设置名。
- `IPFilterMiddleware.blocked_reason("127.0.0.1")` 和 `"::1"` 在白名单非空时仍是 `None`。白名单不包含它们。
- 黑名单写了 `127.0.0.1/32` 时，`127.0.0.1` 是 `ip_denied`。
- `replace("192.0.2.0/24", "")` 之后旧网段不再放行，新网段放行。非法参数不改掉原来的名单。

## 告警和审计

- 保存 `alert`：`webhook_url=https://alerts.example/hook`，`search_ms=1000`，密钥 `webhook_secret`。导出含 `AI_MEMORY_ALERT_WEBHOOK_URL`、`AI_MEMORY_ALERT_SEARCH_MS`、`AI_MEMORY_ALERT_WEBHOOK_SECRET`。密钥不出现在 `catalog()` 的 public。
- `webhook_url=ftp://alerts.example/hook` 拒绝保存。
- `metrics.reload()` 在已有 alerter 时改 `search_ms`，并把空 URL 配成不再 `submit`。
- 保存 `audit` 的 https 地址和签名密钥会导出 `AI_MEMORY_AUDIT_WEBHOOK_URL` / `AI_MEMORY_AUDIT_WEBHOOK_SECRET`。
- `reload_audit_webhook()` 把 `ACTIVITY.sink` 指到新 webhook；URL 清空后 sink 是 `None`。

## 访问令牌

- 先存 token `old-token`，再存 `new-token`，`grace_hours=2`。secret 里 `previous_token` 是 `old-token`，public 里 `previous_until` 大约是现在加 2 小时。`catalog()` 的 secret_fields 不含 `previous_token`。
- 再次保存同一个 `new-token` 且不带 `previous_until`，旧的 `previous_token` 和 `previous_until` 还在。
- 不填 `grace_hours` 时存成 24。
- 导出含 `AI_MEMORY_ACCESS_TOKEN`、`AI_MEMORY_PREVIOUS_TOKEN`、`AI_MEMORY_PREVIOUS_TOKEN_UNTIL`。
