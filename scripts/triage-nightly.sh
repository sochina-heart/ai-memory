#!/usr/bin/env bash
# Nightly triage for the review queue. Safe buckets only.
#
#   accept  daily summaries (never enter ranked search)
#   reject  missing / hidden points, command lines, too short, duplicates
#
# `suggest` is deliberately absent: accepting one clears `staging` and puts the
# memory into ranked search, so that stays a human click. To drain it in bounded
# batches, add `--limit N suggest` below and watch the report for a few nights.
#
# 调度已在服务内部（AI_MEMORY_TRIAGE + AI_MEMORY_TRIAGE_AT），不再需要系统 crontab。
# 这个脚本只作为手动兜底：需要立刻跑一次就用它，别再往 crontab 里挂。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.runtime/venv/bin/python"
LOG="$ROOT/logs/triage.log"

cd "$ROOT"
{
    echo "=== $(date -Is) triage start"
    "$PY" scripts/triage_review_queue.py --apply reject accept
    echo "=== $(date -Is) triage done"
} >>"$LOG" 2>&1
