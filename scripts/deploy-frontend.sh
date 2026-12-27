#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# ai-memory 前端部署脚本（部署目标：NAS 正式环境）
# 构建 web/ → 备份远端旧版 → scp 上传（先 assets 与 themes，再 index.html）→ 线上验证
# 只上传到 8443 nginx 的 ai-memory-web。8765 是 API，不托管页面。
# 主题样式在 web/themes/（index.json + <主题id>.css），支持页面动态加载与自定义主题。
# 用法：scripts/deploy-frontend.sh [--skip-build] [--skip-backup]
# 环境变量（均有默认值，可覆盖）：
#   DEPLOY_HOST DEPLOY_PORT DEPLOY_USER SSH_KEY
#   WEB_ROOT WEB_URL    8443 的目录与访问地址
#   WEB_CA_FILE         本机校验 8443 证书的 CA；默认 ~/.ai-memory-hook/ai-memory-ca.crt
#   SSH_CONFIG          可选，传给 ssh/scp 的 -F（如 /dev/null 绕过异常的系统 ssh_config）
# ---------------------------------------------------------------------------
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WEB_DIR="$ROOT/web"
DIST="$WEB_DIR/dist"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"

DEPLOY_HOST="${DEPLOY_HOST:-10.147.17.23}"
DEPLOY_PORT="${DEPLOY_PORT:-53201}"
DEPLOY_USER="${DEPLOY_USER:-18574262289}"
WEB_ROOT="${WEB_ROOT:-/tmp/zfsv3/sata11/18574262289/data/document/ai-memory-web}"
WEB_URL="${WEB_URL:-https://10.147.17.23:8443}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
WEB_CA_FILE="${WEB_CA_FILE-$HOME/.ai-memory-hook/ai-memory-ca.crt}"

shquote() {
    local escaped="${1//\'/\'\\\'\'}"
    printf "'%s'" "$escaped"
}

[ -n "$DEPLOY_HOST" ] || { echo "错误：请设置 DEPLOY_HOST（部署目标主机）"; exit 1; }
[ -n "$DEPLOY_USER" ] || { echo "错误：请设置 DEPLOY_USER（部署目标用户）"; exit 1; }
[ -n "$WEB_URL" ] || { echo "错误：请设置 WEB_URL（页面访问地址）"; exit 1; }
case "$WEB_ROOT" in
    *[!A-Za-z0-9._/@:+-]*) echo "错误：WEB_ROOT 含不安全字符"; exit 1 ;;
esac

SSH_OPTS=(-p "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=yes)
SCP_OPTS=(-P "$DEPLOY_PORT" -i "$SSH_KEY" -o StrictHostKeyChecking=yes)
if [ -n "${SSH_CONFIG:-}" ]; then
    SSH_OPTS+=(-F "$SSH_CONFIG")
    SCP_OPTS+=(-F "$SSH_CONFIG")
fi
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
echo " 页面: ${WEB_ROOT}"
echo "=========================================="

# --- 0. SSH 连通性 ---
echo
echo "[0/5] 检查 SSH 连通性与页面目录..."
ssh "${SSH_OPTS[@]}" -o ConnectTimeout=10 "$TARGET" \
    "test -d $(shquote "$WEB_ROOT")" \
    || { echo "  错误：无法访问远端目录（$WEB_ROOT），检查 SSH_KEY 或路径"; exit 1; }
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
    VITE_DEPLOY_BUILD=1 npm run build 2>&1 | tail -20
    [ -f "$DIST/index.html" ] || { echo "  错误：构建产物缺失"; exit 1; }
else
    echo
    echo "[1/5] 跳过构建 (--skip-build)"
    [ -f "$DIST/index.html" ] || { echo "  错误：dist/ 不存在，无法跳过构建"; exit 1; }
fi

# 8443 的父目录属主是 root，整目录备份会失败，退回只备份入口文件
backup_root() {
    local whole="${WEB_ROOT}.bak-${TIMESTAMP}"
    if ssh "${SSH_OPTS[@]}" "$TARGET" "cp -a $(shquote "$WEB_ROOT") $(shquote "$whole") 2>/dev/null"; then
        echo "    备份: $whole"
    else
        local only_index="$WEB_ROOT/index.html.bak-${TIMESTAMP}"
        local themes_bak="$WEB_ROOT/themes.bak-${TIMESTAMP}"
        ssh "${SSH_OPTS[@]}" "$TARGET" "cp $(shquote "$WEB_ROOT/index.html") $(shquote "$only_index"); if [ -d $(shquote "$WEB_ROOT/themes") ]; then cp -a $(shquote "$WEB_ROOT/themes") $(shquote "$themes_bak"); fi"
        echo "    备份: $only_index"
        echo "    主题备份: $themes_bak"
    fi
}

# 先 assets，再入口，避免旧页面引用新资源 404
upload_root() {
    ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p $(shquote "$WEB_ROOT/assets") $(shquote "$WEB_ROOT/themes")"
    if [ -d "$DIST/assets" ]; then
        scp "${SCP_OPTS[@]}" "$DIST/assets/"* "$TARGET:$WEB_ROOT/assets/"
    fi
    if [ -d "$WEB_DIR/themes" ]; then
        scp "${SCP_OPTS[@]}" "$WEB_DIR/themes/"*.css "$WEB_DIR/themes/index.json" "$TARGET:$WEB_ROOT/themes/"
    fi
    local favicon="$DIST/favicon.svg"
    [ -f "$favicon" ] || favicon="$WEB_DIR/public/favicon.svg"
    scp "${SCP_OPTS[@]}" "$DIST/index.html" "$favicon" "$TARGET:$WEB_ROOT/"
}

# --- 2. 备份远端旧版 ---
echo
if [ "$SKIP_BACKUP" -eq 0 ]; then
    echo "[2/5] 备份远端旧版..."
    backup_root
else
    echo "[2/5] 跳过备份 (--skip-backup)"
fi

# --- 3. 上传 ---
echo
echo "[3/5] 上传静态文件到 $WEB_ROOT ..."
upload_root
echo "  上传完成"

# --- 4. 正式环境验证 ---
echo
echo "[4/5] 正式环境验证..."
CURL_TLS=()
if [ -n "$WEB_CA_FILE" ] && [ -f "$WEB_CA_FILE" ]; then
    CURL_TLS=(--cacert "$WEB_CA_FILE")
fi
curl_code() {
    curl -sS "${CURL_TLS[@]}" -o /dev/null -w '%{http_code}' --max-time 5 "$1" 2>/dev/null || echo "000"
}
INDEX_CODE=$(curl_code "${WEB_URL}/")
API_CODE=$(curl_code "${WEB_URL}/dashboard/summary")
THEMES_CODE=$(curl_code "${WEB_URL}/themes/index.json")
echo "  $WEB_URL"
echo "    index.html : HTTP $INDEX_CODE"
echo "    /themes/index.json : HTTP $THEMES_CODE"
echo "    /dashboard/summary : HTTP $API_CODE （401=未带令牌，属正常）"
[ "$INDEX_CODE" = "200" ] || echo "    警告：入口返回 $INDEX_CODE"

# --- 5. 产物摘要 ---
echo
echo "[5/5] 产物摘要"
echo "  assets:"
ls "$DIST/assets/" 2>/dev/null | sed 's/^/    /'
echo "  themes:"
ls "$WEB_DIR/themes/" 2>/dev/null | sed 's/^/    /'

echo
echo "=========================================="
echo " 前端部署完成 ✅"
echo " 访问: ${WEB_URL}/"
echo "=========================================="
