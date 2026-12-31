#!/usr/bin/env bash
# 确保本机有稳定的 AI_MEMORY_HOST_TAG。
# 已有合法值就复用；没有则按已确认机器映射取值，未知机器再生成新 UUID。
# 写入 ~/.ai-memory-hook/host-id，并同步到用户环境变量。
set -euo pipefail

HOST_ID_RE='^(win|linux|wsl|vm-win|vm-linux)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
HOOK_DIR="${HOME}/.ai-memory-hook"
HOST_FILE="${HOOK_DIR}/host-id"
ENV_DIR="${HOME}/.config/environment.d"
ENV_FILE="${ENV_DIR}/ai-memory-host.conf"
MARKER="ai-memory-host-tag"

valid_id() {
    printf '%s' "$1" | tr 'A-Z' 'a-z' | grep -Eq "$HOST_ID_RE"
}

normalize_id() {
    printf '%s' "$1" | tr 'A-Z' 'a-z' | tr -d '[:space:]'
}

infer_legacy_tag() {
    local dist="" ver="" host=""
    if [ -f /etc/os-release ]; then
        dist="$(awk -F= '$1=="ID"{gsub(/"/,"",$2); print tolower($2)}' /etc/os-release)"
        ver="$(awk -F= '$1=="VERSION_ID"{gsub(/"/,"",$2); split($2,a,"."); print a[1]}' /etc/os-release)"
    fi
    host="$(hostname -s 2>/dev/null || hostname || echo host)"
    host="${host%%.*}"
    host="${host:0:12}"
    if [ -n "$dist" ]; then
        printf 'ws-%s%s-%s\n' "$dist" "$ver" "$host" | tr 'A-Z' 'a-z'
    else
        printf 'ws-%s\n' "$host" | tr 'A-Z' 'a-z'
    fi
}

mapped_id() {
    case "$1" in
        ws-debian13-sochina|ws-sochina|ws-debian13)
            echo "linux-f1c8217e-22db-43f1-ac36-1b6e80ceed73"
            ;;
        ws-ubuntu24-wrathfist)
            echo "wsl-09fb6ea9-b9d7-4e28-ac32-4d27e87ad36a"
            ;;
        *)
            return 1
            ;;
    esac
}

detect_prefix() {
    if grep -qiE 'microsoft|wsl' /proc/version 2>/dev/null || [ -n "${WSL_DISTRO_NAME:-}" ]; then
        echo "wsl"
        return
    fi
    local virt="none"
    if command -v systemd-detect-virt >/dev/null 2>&1; then
        virt="$(systemd-detect-virt 2>/dev/null || echo none)"
    fi
    if [ "$virt" != "none" ]; then
        echo "vm-linux"
    else
        echo "linux"
    fi
}

new_uuid() {
    if [ -r /proc/sys/kernel/random/uuid ]; then
        cat /proc/sys/kernel/random/uuid
    elif command -v uuidgen >/dev/null 2>&1; then
        uuidgen | tr 'A-Z' 'a-z'
    else
        python3 -c 'import uuid; print(uuid.uuid4())'
    fi
}

read_existing() {
    local candidate=""
    if [ -n "${AI_MEMORY_HOST_TAG:-}" ] && valid_id "${AI_MEMORY_HOST_TAG}"; then
        normalize_id "${AI_MEMORY_HOST_TAG}"
        return 0
    fi
    if [ -f "$HOST_FILE" ]; then
        candidate="$(normalize_id "$(cat "$HOST_FILE")")"
        if valid_id "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    fi
    if [ -f "$ENV_FILE" ]; then
        candidate="$(awk -F= '$1=="AI_MEMORY_HOST_TAG"{print $2}' "$ENV_FILE" | tail -n 1)"
        candidate="$(normalize_id "$candidate")"
        if valid_id "$candidate"; then
            printf '%s\n' "$candidate"
            return 0
        fi
    fi
    return 1
}

upsert_export() {
    local file="$1" id="$2"
    local line="export AI_MEMORY_HOST_TAG=${id}  # ${MARKER}"
    mkdir -p "$(dirname "$file")"
    touch "$file"
    if grep -Fq "$MARKER" "$file"; then
        local tmp
        tmp="$(mktemp)"
        awk -v marker="$MARKER" -v line="$line" '
            index($0, marker) {
                if (!done) { print line; done=1 }
                next
            }
            { print }
        ' "$file" > "$tmp"
        mv "$tmp" "$file"
    else
        printf '\n%s\n' "$line" >> "$file"
    fi
}

legacy="$(infer_legacy_tag)"
action="reuse"
if id="$(read_existing)"; then
    action="reuse"
else
    if id="$(mapped_id "$legacy")"; then
        action="mapped"
    else
        id="$(detect_prefix)-$(new_uuid)"
        action="generated"
    fi
fi
id="$(normalize_id "$id")"
if ! valid_id "$id"; then
    echo "机器 ID 非法：$id" >&2
    exit 1
fi

mkdir -p "$HOOK_DIR"
chmod 700 "$HOOK_DIR"
printf '%s\n' "$id" > "$HOST_FILE"
chmod 600 "$HOST_FILE"

mkdir -p "$ENV_DIR"
printf 'AI_MEMORY_HOST_TAG=%s\n' "$id" > "$ENV_FILE"
chmod 600 "$ENV_FILE"

for rc in "${HOME}/.profile" "${HOME}/.bashrc"; do
    if [ -f "$rc" ]; then
        backup="${HOOK_DIR}/$(basename "$rc").bak-host-tag-$(date +%Y%m%d-%H%M%S)"
        cp -p "$rc" "$backup"
        chmod 600 "$backup"
    fi
    upsert_export "$rc" "$id"
done

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user set-environment "AI_MEMORY_HOST_TAG=${id}" >/dev/null 2>&1 || true
fi

echo "AI_MEMORY_HOST_TAG=${id}"
echo "action=${action}"
echo "legacy=${legacy}"
echo "file=${HOST_FILE}"
echo "env=${ENV_FILE}"
