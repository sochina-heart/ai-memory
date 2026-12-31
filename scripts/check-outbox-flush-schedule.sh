#!/usr/bin/env bash
# 只读检查：Linux 上是否已经挂了 ai-memory outbox-flush 定时任务，以及调度器是否在跑。
# 不安装、不修改 crontab / systemd。退出码：0 已挂且调度器在跑；1 未挂；2 已挂但调度器未运行。
set -euo pipefail

NEEDLE='outbox-flush'
HOOK_LOG="${HOME}/.ai-memory-hook/hook.log"
found_cron=0
found_timer=0
cron_running=0
timer_running=0

say() { printf '%s\n' "$*"; }

match_lines() {
    local src=$1
    shift
    local text
    text=$("$@" 2>/dev/null || true)
    if printf '%s\n' "$text" | grep -F -- "$NEEDLE" >/dev/null 2>&1; then
        found_cron=1
        say "  命中 ${src}:"
        printf '%s\n' "$text" | grep -F -- "$NEEDLE" | sed 's/^/    /'
    fi
}

say "用户: $(id -un)  主机: $(hostname)"
say "命令: ai-memory ${NEEDLE}"
if command -v ai-memory >/dev/null 2>&1; then
    say "PATH 中的 ai-memory: $(command -v ai-memory)"
else
    say "PATH 中的 ai-memory: 未找到"
fi

say
say "== cron 服务 =="
if command -v systemctl >/dev/null 2>&1; then
    for unit in cron crond; do
        if systemctl list-unit-files "${unit}.service" --no-legend 2>/dev/null | grep -q .; then
            active=$(systemctl is-active "${unit}.service" 2>/dev/null || true)
            enabled=$(systemctl is-enabled "${unit}.service" 2>/dev/null || true)
            say "  ${unit}.service  active=${active}  enabled=${enabled}"
            if [ "$active" = "active" ]; then
                cron_running=1
            fi
        fi
    done
fi
if [ "$cron_running" -eq 0 ]; then
    if pgrep -x cron >/dev/null 2>&1 || pgrep -x crond >/dev/null 2>&1; then
        cron_running=1
        say "  进程: cron/crond 在跑"
    else
        say "  cron/crond 未在运行"
    fi
fi

say
say "== cron 条目 =="
if command -v crontab >/dev/null 2>&1; then
    match_lines "当前用户 crontab" crontab -l
else
    say "  没有 crontab 命令"
fi
for path in /etc/crontab /etc/cron.d /etc/cron.hourly /etc/cron.daily \
    /var/spool/cron /var/spool/cron/crontabs; do
    if [ -e "$path" ]; then
        if [ -d "$path" ]; then
            match_lines "$path" grep -R -n -F -- "$NEEDLE" "$path"
        else
            match_lines "$path" grep -n -F -- "$NEEDLE" "$path"
        fi
    fi
done
if [ "$found_cron" -eq 0 ]; then
    say "  未找到包含 ${NEEDLE} 的 cron 条目"
fi

say
say "== systemd timer =="
if command -v systemctl >/dev/null 2>&1; then
    for scope in --user ""; do
        label="system"
        [ "$scope" = "--user" ] && label="user"
        units=$(systemctl $scope list-unit-files --type=timer --no-legend --no-pager 2>/dev/null || true)
        while read -r unit _; do
            [ -n "${unit:-}" ] || continue
            body=$(systemctl $scope cat "$unit" 2>/dev/null || true)
            svc=${unit%.timer}.service
            body+=$'\n'"$(systemctl $scope cat "$svc" 2>/dev/null || true)"
            if printf '%s\n' "$body" | grep -F -- "$NEEDLE" >/dev/null 2>&1; then
                found_timer=1
                active=$(systemctl $scope is-active "$unit" 2>/dev/null || true)
                enabled=$(systemctl $scope is-enabled "$unit" 2>/dev/null || true)
                say "  命中 ${label} ${unit}  active=${active}  enabled=${enabled}"
                if [ "$active" = "active" ]; then
                    timer_running=1
                fi
            fi
        done <<< "$units"
    done
    user_dir="${HOME}/.config/systemd/user"
    if [ -d "$user_dir" ]; then
        match_timer_files=$(grep -R -l -F -- "$NEEDLE" "$user_dir" 2>/dev/null || true)
        if [ -n "$match_timer_files" ]; then
            found_timer=1
            say "  用户 unit 文件:"
            printf '%s\n' "$match_timer_files" | sed 's/^/    /'
        fi
    fi
fi
if [ "$found_timer" -eq 0 ]; then
    say "  未找到包含 ${NEEDLE} 的 systemd timer"
fi

say
say "== 当前进程 =="
procs=$(pgrep -af -- "$NEEDLE" 2>/dev/null | grep -v -E 'check-outbox-flush-schedule.sh|install-outbox-flush-cron.sh' || true)
if [ -n "$procs" ]; then
    printf '%s\n' "$procs" | sed 's/^/  /'
else
    say "  当前没有 ${NEEDLE} 进程（定时任务平时本来就不会常驻）"
fi

say
say "== 最近日志 =="
if [ -f "$HOOK_LOG" ]; then
    if grep -F -- "[cli] outbox" "$HOOK_LOG" >/dev/null 2>&1; then
        grep -F -- "[cli] outbox" "$HOOK_LOG" | tail -n 5 | sed 's/^/  /'
    else
        say "  ${HOOK_LOG} 里还没有 [cli] outbox 记录"
    fi
else
    say "  没有 ${HOOK_LOG}"
fi
cron_log="${HOME}/.ai-memory-hook/outbox-flush.cron.log"
if [ -f "$cron_log" ]; then
    say "  cron 日志 ${cron_log}:"
    tail -n 5 "$cron_log" | sed 's/^/    /'
else
    say "  没有 ${cron_log}"
fi

say
scheduled=0
running=0
if [ "$found_cron" -eq 1 ] || [ "$found_timer" -eq 1 ]; then
    scheduled=1
fi
if [ "$found_cron" -eq 1 ] && [ "$cron_running" -eq 1 ]; then
    running=1
fi
if [ "$found_timer" -eq 1 ] && [ "$timer_running" -eq 1 ]; then
    running=1
fi

if [ "$scheduled" -eq 0 ]; then
    say "结论: 未启动。本机没有挂 ai-memory outbox-flush 的 cron 或 systemd timer。"
    exit 1
fi
if [ "$running" -eq 0 ]; then
    say "结论: 已配置，但对应的 cron 服务或 systemd timer 当前未运行。"
    exit 2
fi
say "结论: 已启动。找到 outbox-flush 定时任务，且对应调度器在运行。"
exit 0
