#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# ai-memory 前端部署脚本（部署目标：NAS 正式环境）
# 构建 web/ → 备份远端旧版 → scp 上传（先 assets 再 index.html）→ 线上验证
# 两个目标同步更新：8765 后端 StaticSite serve 的 web/dist；8443 独立 nginx serve 的
# ai-memory-web 目录（用户实际访问的地址）。只更新其中一处会导致看到的页面不是新版。
# 用法：scripts/deploy-frontend.sh [--skip-build] [--skip-backup]
# 环境变量（均有默认值，可覆盖）：
#   DEPLOY_HOST DEPLOY_PORT DEPLOY_USER SSH_KEY
#   WEB_ROOT WEB_URL                     8765 的目录与访问地址
#   WEB_ROOT_8443 WEB_URL_8443           8443 的目录与访问地址
# ---------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WEB_DIR="$ROOT/web"
DIST="$WEB_DIR/dist"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

DEPLOY_HOST="${DEPLOY_HOST:-10.147.17.23}"
DEPLOY_PORT="${DEPLOY_PORT:-53201}"
DEPLOY_USER="${DEPLOY_USER:-18574262289}"
WEB_ROOT="${WEB_ROOT:-/tmp/zfsv3/sata11/18574262289/data/document/ai-memory/web/dist}"
WEB_URL="${WEB_URL:-https://10.147.17.23:8765}"
WEB_ROOT_8443="${WEB_ROOT_8443:-/tmp/zfsv3/sata11/18574262289/data/document/ai-memory-web}"
WEB_URL_8443="${WEB_URL_8443:-https://10.147.17.23:8443}"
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
echo " 目标: ${TARGET}"
echo "   8765: ${WEB_ROOT}"
echo "   8443: ${WEB_ROOT_8443}"
echo "=========================================="

# --- 0. SSH 连通性 ---
echo
echo "[0/5] 检查 SSH 连通性与两个目标目录..."
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=10 "$TARGET" \
    "test -d '$WEB_ROOT' && test -d '$WEB_ROOT_8443'" \
    || { echo "  错误：无法访问远端目录（$WEB_ROOT / $WEB_ROOT_8443），检查 SSH_KEY 或路径"; exit 1; }
echo "  SSH OK"

# --- 1. 构建 ---
if [ "$SKIP_BUILD" -eq 0 ]; then
    echo
    echo "[1/5] 构建前端..."
    cd "$WEB_DIR"
    if ! command -v npm >/dev/null 2>&1; then
        MISE_SHIMS="$HOME/.local/share/mise/shims"
        WORKBUDDY_NODE="/opt/WorkBuddy/resources/runtime/node/bin"
        if [ -x "$MISE_SHIMS/npm" ]; then
            export PATH="$MISE_SHIMS:$PATH"
        elif [ -x "$WORKBUDDY_NODE/npm" ]; then
            export PATH="$WORKBUDDY_NODE:$PATH"
        else
            echo "  错误：未找到 npm（mise shims 和 WorkBuddy node 里都没有）。请安装 node 或配置 PATH。"
            exit 1
        fi
    fi
    [ -d node_modules ] || { echo "  node_modules 不存在，先 npm install..."; npm install; }
    rm -rf "$DIST"
    npm run build 2>&1 | tail -20
    [ -f "$DIST/index.html" ] || { echo "  错误：构建产物缺失"; exit 1; }
else
    echo
    echo "[1/5] 跳过构建 (--skip-build)"
    [ -f "$DIST/index.html" ] || { echo "  错误：dist/ 不存在，无法跳过构建"; exit 1; }
fi

# 备份单个目标：优先整目录备份；8443 的父目录属主是 root，只能在目录内备份入口文件
backup_root() {
    local root="$1"
    local whole="${root}.bak-${TIMESTAMP}"
    if ssh "${SSH_OPTS[@]}" "$TARGET" "cp -a '$root' '$whole' 2>/dev/null"; then
        echo "    备份: $whole"
    else
        local only_index="$root/index.html.bak-${TIMESTAMP}"
        ssh "${SSH_OPTS[@]}" "$TARGET" "cp '$root/index.html' '$only_index'"
        echo "    备份: $only_index"
    fi
}

# 上传单个目标（先 assets，再入口，避免旧页面引用新资源 404）
upload_root() {
    local root="$1"
    ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p '$root/assets'"
    if [ -d "$DIST/assets" ]; then
        scp "${SCP_OPTS[@]}" "$DIST/assets/"* "$TARGET:$root/assets/"
    fi
    scp "${SCP_OPTS[@]}" "$DIST/index.html" "$DIST/favicon.svg" "$TARGET:$root/"
}

# --- 2. 备份远端旧版 ---
echo
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo "[2/5] 备份远端旧版..."
    backup_root "$WEB_ROOT"
    backup_root "$WEB_ROOT_8443"
else
    echo "[2/5] 跳过备份 (--skip-backup)"
fi

# --- 3. 上传（先 assets，再入口，避免旧页面引用新资源 404） ---
echo
echo "[3/5] 上传静态文件..."
echo "  → 8765 ($WEB_ROOT)"
upload_root "$WEB_ROOT"
echo "  → 8443 ($WEB_ROOT_8443)"
upload_root "$WEB_ROOT_8443"
echo "  上传完成"

# --- 4. 正式环境验证 ---
echo
echo "[4/5] 正式环境验证..."
for site in "$WEB_URL" "$WEB_URL_8443"; do
    INDEX_CODE=$(curl -sk -o /dev/null -w '%{http_code}' "${site}/" 2>/dev/null || echo "000")
    API_CODE=$(curl -sk -o /dev/null -w '%{http_code}' "${site}/dashboard/summary" 2>/dev/null || echo "000")
    echo "  $site"
    echo "    index.html : HTTP $INDEX_CODE"
    echo "    /dashboard/summary : HTTP $API_CODE （401=未带令牌，属正常）"
    [ "$INDEX_CODE" = "200" ] || echo "    警告：入口返回 $INDEX_CODE"
done

# --- 5. 产物摘要 ---
echo
echo "[5/5] 产物摘要"
echo "  assets:"
ls "$DIST/assets/" 2>/dev/null | sed 's/^/    /'

echo
echo "=========================================="
echo " 前端部署完成 ✅"
echo " 访问:"
echo "   8765: ${WEB_URL}/"
echo "   8443: ${WEB_URL_8443}/"
echo "=========================================="
