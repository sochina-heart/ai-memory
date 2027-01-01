"""Find stored near-duplicates and optionally queue them for review.

Dry run by default: it writes a report under `data/dedupe/` and does not insert
rows or change any memory. `--write` inserts pending pairs. Merge and dismiss
are explicit. `--limit 0` (the default) walks the collection, up to 20000
visible points.

    python scripts/dedupe_backfill.py
    python scripts/dedupe_backfill.py --write
    python scripts/dedupe_backfill.py --project ai-memory
    python scripts/dedupe_backfill.py --limit 200
    python scripts/dedupe_backfill.py --merge 4 --keep <memory-id>
    python scripts/dedupe_backfill.py --dismiss 4

The report contains short excerpts. The candidate table does not.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import backup_gate  # noqa: E402
from app import dedupe_backfill as job  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Queue stored near-duplicate pairs")
    parser.add_argument("--write", action="store_true", help="insert pending pairs")
    parser.add_argument("--project", default="", help="limit the scan to one project")
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="points to examine; 0 scans the collection (cap 20000)",
    )
    parser.add_argument("--out", default="", help="report directory, default data/dedupe")
    parser.add_argument("--merge", type=int, default=0, help="candidate id to merge")
    parser.add_argument("--keep", default="", help="memory id that stays visible")
    parser.add_argument("--dismiss", type=int, default=0, help="candidate id to dismiss")
    args = parser.parse_args(argv)

    if args.merge and args.dismiss:
        print("merge 和 dismiss 只能选一个", file=sys.stderr)
        return 2
    if rt.QDRANT_CLIENT is None:
        rt._open_qdrant()
    if args.merge or args.dismiss or args.write:
        try:
            backup_gate.require(
                rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
            )
        except backup_gate.BackupGateError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if args.merge or args.dismiss:
        if rt.QDRANT_CLIENT is None and args.merge:
            print("Qdrant 未初始化，放弃", file=sys.stderr)
            return 2
        result = job.merge(args.merge, args.keep) if args.merge else job.dismiss(args.dismiss)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if rt.QDRANT_CLIENT is None:
        print("Qdrant 未初始化，放弃", file=sys.stderr)
        return 2
    result = job.run(
        project=args.project or None,
        limit=None if args.limit <= 0 else args.limit,
        write_rows=args.write,
        directory=Path(args.out) if args.out else None,
    )
    if not result.get("ok"):
        print(result.get("error") or "scan failed", file=sys.stderr)
        return 1
    print(
        f"扫描 {result['examined']} 条，失败 {result['failures']} 次，"
        f"候选 {result['pairs']} 对"
        + (f"，写入 {result['stored']}" if args.write else "（dry-run，未写入）")
        + ("，未扫完整库" if result.get("truncated") else "")
    )
    if result.get("report"):
        print(f"报告：{result['report']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
