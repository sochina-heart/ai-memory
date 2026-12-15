#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# ai-memory 前端部署脚本（部署目标：正式环境）
# 构建 → 备份远端旧版 → scp 上传（先 assets 再 index.html）→ 正式环境验证
# 用法：scripts/deploy-frontend.sh [--skip-build] [--skip-backup]
# 环境变量：DEPLOY_HOST DEPLOY_USER WEB_URL（必填）；DEPLOY_PORT WEB_ROOT SSH_KEY
# ---------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIST="$ROOT/dist"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

DEPLOY_HOST="${DEPLOY_HOST:-}"
DEPLOY_PORT="${DEPLOY_PORT:-22}"
DEPLOY_USER="${DEPLOY_USER:-}"
WEB_ROOT="${WEB_ROOT:-/opt/ai-memory-web}"
WEB_URL="${WEB_URL:-}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"

[ -n "$DEPLOY_HOST" ] || { echo "错误：请设置 DEPLOY_HOST（部署目标主机）"; exit 1; }
[ -n "$DEPLOY_USER" ] || { echo "错误：请设置 DEPLOY_USER（部署目标用户）"; exit 1; }
[ -n "$WEB_URL" ] || { echo "错误：请设置 WEB_URL（页面访问地址）"; exit 1; }

SSH_OPTS=(-p "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new)
SCP_OPTS=(-P "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=accept-new)
TARGET="${DEPLOY_USER}@${DEPLOY_HOST}"

SKIP_BUILD=0
SKIP_BACKUP=0
for arg in "$@"; do
    case "$arg" in
        --skip-build)   SKIP_BUILD=1 ;;
        --skip-backup)  SKIP_BACKUP=1 ;;
    esac
done

echo "=========================================="
echo " ai-memory 前端部署 → 正式环境"
echo " 时间: $TIMESTAMP"
echo " 目标: ${TARGET}:${WEB_ROOT}"
echo "=========================================="

# --- 0. SSH 连通性 ---
echo
echo "[0/5] 检查 SSH 连通性..."
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=10 "$TARGET" "test -d '$WEB_ROOT'" \
    || { echo "  错误：无法访问 $WEB_ROOT，检查 SSH_KEY"; exit 1; }
echo "  SSH OK"

# --- 1. 构建 ---
if [ "$SKIP_BUILD" -eq 0 ]; then
    echo
    echo "[1/5] 构建前端..."
    cd "$ROOT"
    command -v npm >/dev/null 2>&1 || {
        echo "  错误：未找到 npm。若用 mise 安装 node，先执行："
        echo "    export PATH=\"\$HOME/.local/share/mise/shims:\$PATH\""
        exit 1
    }
    [ -d node_modules ] || { echo "  node_modules 不存在，先 npm install..."; npm install; }
    rm -rf "$DIST"
    npm run build 2>&1 | tail -20
    [ -f "$DIST/index.html" ] || { echo "  错误：构建产物缺失"; exit 1; }
else
    echo
    echo "[1/5] 跳过构建 (--skip-build)"
    [ -f "$DIST/index.html" ] || { echo "  错误：dist/ 不存在，无法跳过构建"; exit 1; }
fi

# --- 2. 备份远端旧版 ---
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo
    echo "[2/5] 备份远端旧版..."
    BK_PATH="${WEB_ROOT}.bak-${TIMESTAMP}"
    ssh "${SSH_OPTS[@]}" "$TARGET" "cp -a '$WEB_ROOT' '$BK_PATH' && echo 备份完成: $BK_PATH"
else
    echo
    echo "[2/5] 跳过备份 (--skip-backup)"
fi

# --- 3. 上传（先 assets，再入口，避免旧页面引用新资源 404） ---
echo
echo "[3/5] 上传静态文件..."
ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p '$WEB_ROOT/assets'"
if [ -d "$DIST/assets" ]; then
    echo "  上传 assets/ ..."
    scp "${SCP_OPTS[@]}" "$DIST/assets/"* "$TARGET:$WEB_ROOT/assets/"
fi
echo "  上传 index.html + favicon.svg ..."
scp "${SCP_OPTS[@]}" "$DIST/index.html" "$DIST/favicon.svg" "$TARGET:$WEB_ROOT/"
echo "  上传完成"

# --- 4. 正式环境验证 ---
echo
echo "[4/5] 正式环境验证..."
INDEX_CODE=$(curl -sk -o /dev/null -w '%{http_code}' "${WEB_URL}/" 2>/dev/null || echo "000")
echo "  index.html : HTTP $INDEX_CODE"
API_CODE=$(curl -sk -o /dev/null -w '%{http_code}' "${WEB_URL}/dashboard/summary" 2>/dev/null || echo "000")
echo "  /dashboard/summary : HTTP $API_CODE （401=未带令牌，属正常）"
[ "$INDEX_CODE" = "200" ] || echo "  警告：入口返回 $INDEX_CODE"

# --- 5. 产物摘要 ---
echo
echo "[5/5] 产物摘要"
echo "  assets:"
ls "$DIST/assets/" 2>/dev/null | sed 's/^/    /'

echo
echo "=========================================="
echo " 前端部署完成 ✅"
echo " 访问: ${WEB_URL}/"
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo " 备份: ${BK_PATH}"
fi
echo "=========================================="
