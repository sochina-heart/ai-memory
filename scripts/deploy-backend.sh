#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# ai-memory 后端部署脚本（部署目标：NAS 正式环境）
# 远端备份 → 上传 app 代码 → 重启 ai-memory-mcp.service → 验证
# 默认不跑测试，直接部署；需要本地测试时显式加 --with-test。
# 用法：scripts/deploy-backend.sh [--with-test] [--skip-backup]
# 环境变量（均有默认值，可覆盖）：DEPLOY_HOST DEPLOY_PORT DEPLOY_USER REMOTE_ROOT SSH_KEY API_BASE SERVICE SSH_CONFIG
# ---------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/app"

DEPLOY_HOST="${DEPLOY_HOST:-10.147.17.23}"
DEPLOY_PORT="${DEPLOY_PORT:-53201}"
DEPLOY_USER="${DEPLOY_USER:-18574262289}"
REMOTE_ROOT="${REMOTE_ROOT:-/tmp/zfsv3/sata11/18574262289/data/document/ai-memory}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
API_BASE="${API_BASE:-https://127.0.0.1:8765}"
SERVICE="${SERVICE:-ai-memory-mcp.service}"

[ -n "$DEPLOY_HOST" ] || { echo "错误：请设置 DEPLOY_HOST（部署目标主机）"; exit 1; }
[ -n "$DEPLOY_USER" ] || { echo "错误：请设置 DEPLOY_USER（部署目标用户）"; exit 1; }

SSH_OPTS=(-p "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new)
if [ -n "${SSH_CONFIG:-}" ]; then
    SSH_OPTS+=(-F "$SSH_CONFIG")
fi
TARGET="${DEPLOY_USER}@${DEPLOY_HOST}"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

# 约定：部署不跑测试。测试属于开发流程，和上线动作解耦。
SKIP_TEST=1
SKIP_BACKUP=0
for arg in "$@"; do
    case "$arg" in
        --with-test)   SKIP_TEST=0 ;;
        --skip-test)   SKIP_TEST=1 ;;   # 兼容旧调用，实际已是默认值
        --skip-backup) SKIP_BACKUP=1 ;;
    esac
done

echo "=========================================="
echo " ai-memory 后端部署 → 正式环境"
echo " 时间: $TIMESTAMP"
echo " 目标: ${TARGET}:${REMOTE_ROOT}"
echo "=========================================="

# --- 0. SSH 连通性 ---
echo
echo "[0/5] 检查 SSH 连通性..."
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=10 "$TARGET" "test -d '$REMOTE_ROOT/app'" \
    || { echo "  错误：无法访问 $REMOTE_ROOT，检查 SSH_KEY 与 REMOTE_ROOT"; exit 1; }
echo "  SSH OK"

# --- 1. 本地测试 ---
if [ "$SKIP_TEST" -eq 0 ]; then
    echo
    echo "[1/5] 本地单元测试..."
    cd "$ROOT"
    set +e
    "$ROOT/.venv/bin/python" -m pytest -q 2>&1 | tail -8
    rc=${PIPESTATUS[0]}
    set -e
    [ "$rc" -ne 0 ] && { echo "  测试失败 ($rc)，停止部署。可加 --skip-test"; exit 1; }
    "$ROOT/.venv/bin/python" -m ruff check app/ >/dev/null 2>&1 \
        && echo "  测试通过 / ruff clean" \
        || echo "  测试通过（ruff 有告警，不阻塞）"
else
    echo
    echo "[1/5] 跳过测试（部署约定；--with-test 可显式开启）"
fi

# --- 2. 远端备份 ---
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo
    echo "[2/5] 备份远端代码与数据..."
    ssh "${SSH_OPTS[@]}" "$TARGET" "bash -s" <<REMOTE
set -e
cd '$REMOTE_ROOT'
cp -a app 'app.bak-$TIMESTAMP'
mkdir -p 'data.bak-$TIMESTAMP'
for f in data/secrets.sqlite data/secrets.key data/secrets.key.lock \
         data/backup-state.json data/history.db data/ai-memory.sqlite; do
    [ -f "\$f" ] && cp -a "\$f" 'data.bak-$TIMESTAMP/' || true
done
cp -a .env 'data.bak-$TIMESTAMP/env' 2>/dev/null || true
echo "  代码备份: $REMOTE_ROOT/app.bak-$TIMESTAMP"
echo "  数据备份: $REMOTE_ROOT/data.bak-$TIMESTAMP"
REMOTE
else
    echo
    echo "[2/5] 跳过备份 (--skip-backup)"
fi

# --- 3. 上传代码 ---
echo
echo "[3/5] 上传 app 代码..."
tar czf - -C "$ROOT" --exclude='__pycache__' app \
    | ssh "${SSH_OPTS[@]}" "$TARGET" "cd '$REMOTE_ROOT' && tar xzf -"
ssh "${SSH_OPTS[@]}" "$TARGET" \
    "find '$REMOTE_ROOT/app' -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true"
echo "  上传完成"

# --- 4. 重启服务 ---
echo
echo "[4/5] 重启 ${SERVICE}..."
ssh "${SSH_OPTS[@]}" "$TARGET" \
    "sudo -n systemctl restart '$SERVICE' && systemctl is-active '$SERVICE'"

echo "  等待服务就绪..."
ssh "${SSH_OPTS[@]}" "$TARGET" "bash -s" <<REMOTE
for i in \$(seq 1 30); do
    code=\$(curl -sk -o /dev/null -w '%{http_code}' --max-time 3 '${API_BASE}/dashboard/summary')
    if [ "\$code" != "000" ] && [ -n "\$code" ]; then
        echo "  服务就绪 (HTTP \$code, 第 \${i} 次探测)"
        exit 0
    fi
    sleep 2
done
echo "  错误：服务 60s 内未就绪"
exit 1
REMOTE

# --- 5. 部署后验证 ---
echo
echo "[5/5] 验证接口..."
fail=0
for path in summary dicts backups; do
    code=$(ssh "${SSH_OPTS[@]}" "$TARGET" \
        "curl -sk -o /dev/null -w '%{http_code}' --max-time 5 '${API_BASE}/dashboard/${path}'" 2>/dev/null || true)
    code=${code:-000}
    echo "  /dashboard/${path}: HTTP ${code}"
    case "$code" in
        2*|401) ;;
        *) fail=1 ;;
    esac
done

echo
echo "  最近日志:"
ssh "${SSH_OPTS[@]}" "$TARGET" \
    "grep -E 'dictionaries synced|Application startup|ERROR|Traceback' '$REMOTE_ROOT/logs/service.out.log' | tail -5"

echo
if [ "$fail" -ne 0 ]; then
    echo "=========================================="
    echo " 部署有问题：接口未返回预期状态 ❌"
    echo " 回滚：scripts/deploy-rollback 或手动"
    echo "   cp -a $REMOTE_ROOT/app.bak-$TIMESTAMP $REMOTE_ROOT/app 后重启服务"
    echo "=========================================="
    exit 1
fi

echo "=========================================="
echo " 后端部署完成 ✅"
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo " 代码备份: app.bak-$TIMESTAMP"
    echo " 数据备份: data.bak-$TIMESTAMP"
fi
echo "=========================================="
