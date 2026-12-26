#!/usr/bin/env python3
"""Quality evaluation for memory_brief compression.

Builds one brief page from the live collection, forces the compression path,
and reports compression ratio plus key-token retention. Report goes under
`data/brief-compress/`; nothing here changes a memory or default path.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import brief_eval  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="memory_brief 压缩质量评测")
    parser.add_argument("--project", default="")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--budget", type=int, default=1)
    parser.add_argument("--timeout-ms", type=int, default=0)
    parser.add_argument("--report", type=Path, default=None)
    args = parser.parse_args(argv)
    result = brief_eval.run(
        project=args.project.strip() or None,
        limit=max(1, min(30, args.limit)),
        budget=max(1, args.budget),
        timeout_ms=args.timeout_ms if args.timeout_ms > 0 else None,
        report_path=args.report,
    )
    if not result.get("ok"):
        print(str(result.get("error") or "简报压缩评测失败"), file=sys.stderr)
        return 1
    summary = result.get("summary") or {}
    print(
        f"条目 {summary.get('items')} · 压缩 {summary.get('compressed_items')} 条"
        f" · 字数比 {summary.get('compression_ratio')}"
        f"（{summary.get('total_before_chars')} → {summary.get('total_after_chars')}）"
    )
    print(
        f"关键标识保留 {summary.get('key_tokens_kept')}/{summary.get('key_tokens_total')}"
        f" = {summary.get('key_retention')}"
        f" · 核心槽未变 {summary.get('core_unchanged')}"
        f" · 回退 {summary.get('fallback')}"
        f" · 耗时 {summary.get('elapsed_ms')}ms"
    )
    print(f"报告已写入 {result.get('report') or '未写入'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
