#!/usr/bin/env python3
"""List conflict suggestions and decide them after an explicit confirm.

Default is dry-run. `--apply` also needs `--confirm`. Reuses
`conflict_review.decide`. Does not delete memories or directories.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import (  # noqa: E402
    backup_gate,
    conflict_review,
    eval_gold,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="冲突建议 dry-run 与确认后批处理")
    parser.add_argument("--action", default="", help="只看 duplicate / conflict / stale 等")
    parser.add_argument("--ids", default="", help="逗号分隔的 suggestion_id")
    parser.add_argument("--decision", default="", help="accepted 或 dismissed")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("data/conflict-batch.json"))
    args = parser.parse_args(argv)

    rt._connect_memory()
    if not args.ids:
        result = conflict_review.list_pending(args.action or None)
    else:
        ids = [item.strip() for item in args.ids.split(",") if item.strip()]
        if args.apply and not args.confirm:
            print("写入决定需要同时给 --apply 和 --confirm", file=sys.stderr)
            return 1
        if args.apply:
            try:
                backup_gate.require(
                    rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
                )
            except backup_gate.BackupGateError as exc:
                print(str(exc), file=sys.stderr)
                return 1
        result = conflict_review.decide_many(
            ids, args.decision, confirm=bool(args.apply and args.confirm)
        )
    eval_gold.atomic_write(args.out, result)
    summary = {key: result[key] for key in result if key not in {"items", "results"}}
    print(json.dumps(summary, ensure_ascii=False))
    print(f"清单已写入 {args.out}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
