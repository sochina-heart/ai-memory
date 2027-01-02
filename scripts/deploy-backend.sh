#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# ai-memory 后端部署脚本（部署目标：NAS 正式环境）
# 远端备份（默认仅 app 与 cli）→ 上传 app 代码与 cli/ai-memory.py → 重启 ai-memory-mcp.service → 验证
# 默认不跑测试，直接部署；需要本地测试时显式加 --with-test。
# 默认不备份数据；涉及数据/配置/迁移时显式加 --with-data-backup。
# 用法：scripts/deploy-backend.sh [--with-test] [--skip-backup] [--with-data-backup]
# 环境变量（均有默认值，可覆盖）：DEPLOY_HOST DEPLOY_PORT DEPLOY_USER REMOTE_ROOT SSH_KEY API_BASE API_CA_FILE SERVICE SSH_CONFIG
# API_CA_FILE 是远端主机上校验 API 证书的 CA 路径；留空则用远端系统信任库。
# ---------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/app"

DEPLOY_HOST="${DEPLOY_HOST:-10.147.17.23}"
DEPLOY_PORT="${DEPLOY_PORT:-53201}"
DEPLOY_USER="${DEPLOY_USER:-18574262289}"
REMOTE_ROOT="${REMOTE_ROOT:-/tmp/zfsv3/sata11/18574262289/data/document/ai-memory}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
API_BASE="${API_BASE:-https://localhost:8765}"
API_CA_FILE="${API_CA_FILE-$REMOTE_ROOT/certs/ai-memory-ca.crt}"
SERVICE="${SERVICE:-ai-memory-mcp.service}"

shquote() {
    local escaped="${1//\'/\'\\\'\'}"
    printf "'%s'" "$escaped"
}

[ -n "$DEPLOY_HOST" ] || { echo "错误：请设置 DEPLOY_HOST（部署目标主机）"; exit 1; }
[ -n "$DEPLOY_USER" ] || { echo "错误：请设置 DEPLOY_USER（部署目标用户）"; exit 1; }

SSH_OPTS=(-p "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=yes)
if [ -n "${SSH_CONFIG:-}" ]; then
    SSH_OPTS+=(-F "$SSH_CONFIG")
fi
TARGET="${DEPLOY_USER}@${DEPLOY_HOST}"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

# 约定：部署不跑测试。测试属于开发流程，和上线动作解耦。
SKIP_TEST=1
SKIP_BACKUP=0
BACKUP_DATA=0
for arg in "$@"; do
    case "$arg" in
        --with-test)        SKIP_TEST=0 ;;
        --skip-test)        SKIP_TEST=1 ;;   # 兼容旧调用，实际已是默认值
        --skip-backup)      SKIP_BACKUP=1 ;;
        --with-data-backup) BACKUP_DATA=1 ;;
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
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=10 "$TARGET" "test -d $(shquote "$REMOTE_ROOT/app")" \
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
    if [ "$BACKUP_DATA" -eq 1 ]; then
        echo "[2/5] 备份远端代码与数据..."
    else
        echo "[2/5] 备份远端代码（数据未备份，需要时加 --with-data-backup）..."
    fi
    ssh "${SSH_OPTS[@]}" "$TARGET" "bash -s -- $(shquote "$REMOTE_ROOT") $(shquote "$TIMESTAMP") $(shquote "$BACKUP_DATA")" <<'REMOTE'
set -e
cd "$1"
cp -a app "app.bak-$2"
if [ -f cli/ai-memory.py ]; then
    mkdir -p "cli.bak-$2"
    cp -a cli/ai-memory.py "cli.bak-$2/ai-memory.py"
fi
echo "  代码备份: $1/app.bak-$2"
echo "  CLI 备份: $1/cli.bak-$2/ai-memory.py"
if [ "$3" = "1" ]; then
    mkdir -p "data.bak-$2"
    for f in data/secrets.sqlite data/secrets.key data/secrets.key.lock \
             data/backup-state.json data/history.db data/ai-memory.sqlite; do
        [ -f "$f" ] && cp -a "$f" "data.bak-$2/" || true
    done
    cp -a .env "data.bak-$2/env" 2>/dev/null || true
    echo "  数据备份: $1/data.bak-$2"
fi
REMOTE
else
    echo
    echo "[2/5] 跳过备份 (--skip-backup)"
fi

# --- 3. 上传代码 ---
echo
echo "[3/5] 上传 app 代码与 cli/ai-memory.py..."
tar czf - -C "$ROOT" --exclude='__pycache__' app \
    | ssh "${SSH_OPTS[@]}" "$TARGET" "cd $(shquote "$REMOTE_ROOT") && tar xzf -"
ssh "${SSH_OPTS[@]}" "$TARGET" \
    "find $(shquote "$REMOTE_ROOT/app") -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true"
ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p $(shquote "$REMOTE_ROOT/cli")"
tar czf - -C "$ROOT" cli/ai-memory.py \
    | ssh "${SSH_OPTS[@]}" "$TARGET" "cd $(shquote "$REMOTE_ROOT") && tar xzf -"
echo "  上传完成"

# --- 4. 重启服务 ---
echo
echo "[4/5] 重启 ${SERVICE}..."
ssh "${SSH_OPTS[@]}" "$TARGET" \
    "sudo -n systemctl restart $(shquote "$SERVICE") && systemctl is-active $(shquote "$SERVICE")"

echo "  等待服务就绪..."
ssh "${SSH_OPTS[@]}" "$TARGET" "bash -s -- $(shquote "$API_BASE") $(shquote "$API_CA_FILE")" <<'REMOTE'
curl_args=(--silent --show-error --output /dev/null --write-out '%{http_code}' --max-time 3)
if [ -n "$2" ] && [ -f "$2" ]; then
    curl_args+=(--cacert "$2")
fi
for i in $(seq 1 30); do
    code=$(curl "${curl_args[@]}" "$1/dashboard/summary" 2>/dev/null)
    if [ "$code" != "000" ] && [ -n "$code" ]; then
        echo "  服务就绪 (HTTP $code, 第 ${i} 次探测)"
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
        "bash -s -- $(shquote "$API_BASE") $(shquote "$API_CA_FILE") $(shquote "/dashboard/${path}")" <<'REMOTE' 2>/dev/null || true
curl_args=(--silent --show-error --output /dev/null --write-out '%{http_code}' --max-time 5)
if [ -n "$2" ] && [ -f "$2" ]; then
    curl_args+=(--cacert "$2")
fi
curl "${curl_args[@]}" "$1$3"
REMOTE
)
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
    "grep -E 'dictionaries synced|Application startup|ERROR|Traceback' $(shquote "$REMOTE_ROOT/logs/service.out.log") | tail -5"

echo
if [ "$fail" -ne 0 ]; then
    echo "=========================================="
    echo " 部署有问题：接口未返回预期状态 ❌"
    echo " 回滚：scripts/deploy-rollback 或手动"
    echo "   cp -a $REMOTE_ROOT/app.bak-$TIMESTAMP $REMOTE_ROOT/app 后重启服务"
    echo "   如有 $REMOTE_ROOT/cli.bak-$TIMESTAMP/ai-memory.py，再覆盖回 $REMOTE_ROOT/cli/ai-memory.py"
    echo "=========================================="
    exit 1
fi

echo "=========================================="
echo " 后端部署完成 ✅"
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo " 代码备份: app.bak-$TIMESTAMP"
    echo " CLI 备份: cli.bak-$TIMESTAMP/ai-memory.py"
    if [ "$BACKUP_DATA" -eq 1 ]; then
        echo " 数据备份: data.bak-$TIMESTAMP"
    fi
fi
echo "=========================================="
