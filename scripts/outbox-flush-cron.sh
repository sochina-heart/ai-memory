#!/usr/bin/env bash
# cron 入口：在当前用户上下文里重放本机 outbox。空队列立即返回。
# 由 scripts/install-outbox-flush-cron.sh 挂到 crontab，不要用系统级 cron.d。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCK="${HOME}/.ai-memory-hook/outbox-flush.cron.lock"
LOG="${HOME}/.ai-memory-hook/outbox-flush.cron.log"
PATH="${HOME}/.local/share/mise/shims:${HOME}/.local/bin:${HOME}/bin:/usr/bin:/bin"
export PATH

if [ -z "${AI_MEMORY_PY:-}" ] && [ -x "${HOME}/.local/share/mise/installs/python/latest/bin/python3" ]; then
    AI_MEMORY_PY="${HOME}/.local/share/mise/installs/python/latest/bin/python3"
    export AI_MEMORY_PY
fi

mkdir -p "${HOME}/.ai-memory-hook"
chmod 700 "${HOME}/.ai-memory-hook" 2>/dev/null || true

if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 262144 ]; then
    : > "$LOG"
fi

run_flush() {
    local bin=""
    if [ -x "${ROOT}/cli/linux/ai-memory" ]; then
        bin="${ROOT}/cli/linux/ai-memory"
    elif command -v ai-memory >/dev/null 2>&1; then
        bin="$(command -v ai-memory)"
    else
        echo "$(date -Is) ai-memory not found" >> "$LOG"
        return 1
    fi
    "$bin" outbox-flush
}

status=0
if command -v flock >/dev/null 2>&1; then
    exec 9>"$LOCK"
    if ! flock -n 9; then
        echo "$(date -Is) skip (already running)" >> "$LOG"
        exit 0
    fi
    run_flush || status=$?
else
    run_flush || status=$?
fi

echo "$(date -Is) exit=${status}" >> "$LOG"
chmod 600 "$LOG" "$LOCK" 2>/dev/null || true
exit "$status"
