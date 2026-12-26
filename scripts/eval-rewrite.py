#!/usr/bin/env python3
"""CLI wrapper for the query-rewrite ablation evaluator.

Core logic lives in `app/rewrite_eval.py` so the scheduled task and the
diagnostics page share the same runner and report format.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import query_rewrite, rewrite_eval  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="查询改写离线评测与消融")
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--modes", default="rewrite,hyde,multi")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--timeout-ms", type=int, default=5000)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args(argv)
    modes = [
        item.strip().lower()
        for item in args.modes.split(",")
        if item.strip().lower() in query_rewrite.MODES
    ]
    if not modes:
        print("没有有效策略，可选 rewrite,hyde,multi", file=sys.stderr)
        return 1
    try:
        rt.load_secret_guard()
    except Exception as exc:  # noqa: BLE001 - report screening setup failure clearly
        print(f"脱敏模型加载失败：{exc}", file=sys.stderr)
        return 1
    result = rewrite_eval.run(
        args.questions,
        modes=modes,
        top_k=max(1, min(20, args.top_k)),
        count=max(2, min(5, args.count)),
        timeout_ms=max(100, min(60000, args.timeout_ms)),
        limit=args.limit if args.limit > 0 else None,
        report_path=args.report,
    )
    if not result.get("ok"):
        print(str(result.get("error") or "查询改写评测失败"), file=sys.stderr)
        return 1
    summary = result.get("summary") or {}
    baseline = summary.get("baseline") or {}
    print(f"题数 {summary.get('queries') or 0}")
    print(
        f"baseline recall@5 {float(baseline.get('recall_at_5') or 0):.3f} "
        f"top1 {float(baseline.get('top1') or 0):.3f}"
    )
    for mode, values in (summary.get("modes") or {}).items():
        if not isinstance(values, dict):
            continue
        print(
            f"{mode}: recall@5 {float(values.get('recall_at_5') or 0):.3f} "
            f"({float(values.get('recall_delta') or 0):+.3f}) "
            f"top1 {float(values.get('top1') or 0):.3f} "
            f"({float(values.get('top1_delta') or 0):+.3f}) "
            f"p50 {float(values.get('latency_p50_ms') or 0):.1f}ms "
            f"弃答误返回 {values.get('abstain_returned')}/{values.get('abstain_queries')} "
            f"回退 {values.get('rewrite_fallbacks')}"
        )
    print(f"报告已写入 {result.get('report') or '未写入'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
