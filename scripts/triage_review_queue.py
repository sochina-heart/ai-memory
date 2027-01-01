"""Triage the pending review queue from a shell. Same pass the background runs.

Dry run by default: it prints counts and writes a report under `data/triage/`,
deciding nothing. `--apply` feeds the chosen buckets through the dashboard path.

    python scripts/triage_review_queue.py                   # report only
    python scripts/triage_review_queue.py --apply           # reject + accept
    python scripts/triage_review_queue.py --apply suggest --limit 5
    python scripts/triage_review_queue.py --sample 2         # dump payload keys

Rules and buckets live in `app/review_triage.py`; the pass itself is
`app/review_triage_job.run`.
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
from app import review_triage as triage  # noqa: E402
from app import review_triage_job as job  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bucket the pending review queue")
    parser.add_argument(
        "--apply",
        nargs="*",
        choices=triage.BUCKETS,
        metavar="bucket",
        help="decide these buckets (default: report only)",
    )
    parser.add_argument("--limit", type=int, default=0, help="cap decisions per bucket")
    parser.add_argument("--out", default="", help="report directory, default data/triage")
    parser.add_argument("--sample", type=int, default=0, help="dump N payloads and exit")
    args = parser.parse_args(argv)

    # Import stays socket-free; open Qdrant here so a missing client is loud
    # instead of surfacing as bogus `point_missing` verdicts.
    if rt.QDRANT_CLIENT is None:
        rt._open_qdrant()
    if rt.QDRANT_CLIENT is None:
        print("Qdrant 未初始化，放弃", file=sys.stderr)
        return 2

    rows = job.pending_rows(rt.BACKUP_HISTORY_DB)
    if not rows:
        print("队列已空")
        return 0
    if args.sample:
        points = rt._load_points([str(row["memory_id"]) for row in rows[: args.sample]])
        for memory_id, point in points.items():
            print(
                json.dumps({"id": memory_id, "payload": point.payload}, ensure_ascii=False)[:2000]
            )
        return 0

    if args.apply is not None:
        try:
            backup_gate.require(
                rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
            )
        except backup_gate.BackupGateError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    dry_run = args.apply is None
    buckets = tuple(job.APPLY_ORDER if args.apply is None else args.apply)
    result = job.run(
        buckets=buckets,
        limit=max(0, args.limit),
        dry_run=dry_run,
        directory=Path(args.out) if args.out else None,
    )
    counts = result["counts"]
    print(
        f"待审 {result['pending']} 条 → "
        + "，".join(f"{bucket} {counts.get(bucket, 0)}" for bucket in triage.BUCKETS)
    )
    if result["report"]:
        print(f"报告：{result['report']}")
    if dry_run:
        print("未改动任何行（加 --apply 才执行）")
        return 0
    applied = result["applied"]
    print(f"采纳 {applied['accepted']}，驳回 {applied['rejected']}，失败 {applied['failed']}")
    return 0 if applied["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
