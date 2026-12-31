#!/usr/bin/env bash
# 把 outbox-flush 挂到当前用户 crontab。幂等：已存在则不重复写入。
# 间隔默认每 3 分钟，可用 OUTBOX_FLUSH_CRON 覆盖，例如 OUTBOX_FLUSH_CRON='*/2 * * * *'。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
JOB="${ROOT}/scripts/outbox-flush-cron.sh"
SCHEDULE="${OUTBOX_FLUSH_CRON:-*/3 * * * *}"
MARKER="ai-memory-outbox-flush"
LINE="${SCHEDULE} ${JOB} # ${MARKER}"

if [ ! -x "$JOB" ]; then
    chmod +x "$JOB"
fi

if ! command -v crontab >/dev/null 2>&1; then
    echo "没有 crontab 命令" >&2
    exit 1
fi

current="$(crontab -l 2>/dev/null || true)"
if printf '%s\n' "$current" | grep -F -- "$MARKER" >/dev/null 2>&1; then
    echo "已注册，未改 crontab："
    printf '%s\n' "$current" | grep -F -- "$MARKER"
    exit 0
fi

backup="${HOME}/.ai-memory-hook/crontab.bak.$(date +%Y%m%d-%H%M%S)"
mkdir -p "${HOME}/.ai-memory-hook"
if [ -n "$current" ]; then
    printf '%s\n' "$current" > "$backup"
else
    printf '%s\n' "# empty crontab before ai-memory outbox-flush" > "$backup"
fi
chmod 600 "$backup"

{
    if [ -n "$current" ]; then
        printf '%s\n' "$current"
    fi
    printf '%s\n' "$LINE"
} | crontab -

echo "已写入 crontab："
crontab -l | grep -F -- "$MARKER"
echo "备份: $backup"
