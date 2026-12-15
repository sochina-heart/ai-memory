"""Compare the JSONL reader with the optional DuckDB reader.

Run from the project root:
    .venv/bin/python scripts/bench_activity_duckdb.py --repeat 20 --synthetic 20000
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.activity import ActivityLog
from app.activity_analytics import ActivityAnalytics


def _bench(label: str, fn: Callable[[], Any], repeat: int) -> dict[str, Any]:
    fn()
    samples: list[float] = []
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    return {
        "case": label,
        "median_ms": round(statistics.median(samples), 3),
        "min_ms": round(min(samples), 3),
        "max_ms": round(max(samples), 3),
    }


def _rows(results: list[dict[str, Any]]) -> None:
    width = max(len(row["case"]) for row in results)
    print(f"{'case':<{width}}  median      min      max (ms)")
    for row in results:
        print(
            f"{row['case']:<{width}}  "
            f"{row['median_ms']:>7.3f}  {row['min_ms']:>7.3f}  {row['max_ms']:>7.3f}"
        )


def _seed_synthetic(directory: Path, per_day: int, days: int) -> date:
    base = date(2026, 12, 1)
    tools = ("memory_health", "memory_search", "memory_add", "memory_list")
    for offset in range(days):
        day = base + timedelta(days=offset)
        lines: list[str] = []
        for index in range(per_day):
            event = {
                "at": f"{day.isoformat()}T{(index % 24):02d}:{(index // 24) % 60:02d}:00+08:00",
                "tool": tools[index % len(tools)],
                "ok": index % 17 != 0,
                "count": index % 5,
                "elapsed_ms": float(index % 100),
                "detail": "完成",
            }
            lines.append(json.dumps(event, ensure_ascii=False, separators=(",", ":")))
        (directory / f"{day.isoformat()}.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    return base + timedelta(days=days - 1)


def _trend_jsonl(journal: ActivityLog, days: int, end: date) -> int:
    total = 0
    for offset in range(days - 1, -1, -1):
        total += len(journal.read_day(end - timedelta(days=offset)))
    return total


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=Path("data/activity"))
    parser.add_argument("--repeat", type=int, default=20)
    parser.add_argument("--synthetic", type=int, default=0, help="events per synthetic day")
    parser.add_argument("--synthetic-days", type=int, default=5)
    args = parser.parse_args()

    if not args.data_dir.is_dir():
        parser.error(f"missing data directory: {args.data_dir}")

    start = time.perf_counter()
    subprocess.run([sys.executable, "-c", "import duckdb"], check=True)
    print(f"cold python import duckdb: {(time.perf_counter() - start) * 1000:.1f} ms")
    print(f"duckdb version: {ActivityAnalytics.version()}\n")

    journal = ActivityLog(args.data_dir)
    days = journal.list_days()
    if not days:
        parser.error(f"no JSONL files in {args.data_dir}")
    day = datetime.strptime(days[0], "%Y-%m-%d").date()
    event_count = sum(
        len(journal.read_day(datetime.strptime(item, "%Y-%m-%d").date())) for item in days
    )
    print(f"real data: {args.data_dir}, {len(days)} days, {event_count} events, day={day}")

    analytics = ActivityAnalytics(args.data_dir)
    duck_journal = ActivityLog(args.data_dir, reader=analytics.read_day)
    results = [
        _bench("real jsonl  report", lambda: journal.report(day), args.repeat),
        _bench("real duckdb report", lambda: duck_journal.report(day), args.repeat),
        _bench(
            "real duckdb cold",
            lambda: ActivityLog(
                args.data_dir, reader=ActivityAnalytics(args.data_dir).read_day
            ).report(day),
            args.repeat,
        ),
    ]
    end = datetime.strptime(days[0], "%Y-%m-%d").date()
    window = min(7, len(days))
    results += [
        _bench(
            "real jsonl  trend",
            lambda: _trend_jsonl(journal, window, end),
            args.repeat,
        ),
        _bench(
            "real duckdb trend",
            lambda: analytics.trend(window, end=end),
            args.repeat,
        ),
    ]
    _rows(results)
    analytics.close()

    if args.synthetic > 0:
        with tempfile.TemporaryDirectory(prefix="activity-bench-") as tmp:
            directory = Path(tmp)
            end = _seed_synthetic(directory, args.synthetic, args.synthetic_days)
            json_journal = ActivityLog(directory)
            duck = ActivityAnalytics(directory)
            duck_journal = ActivityLog(directory, reader=duck.read_day)
            print(
                f"\nsynthetic: {args.synthetic} events/day x {args.synthetic_days} days "
                f"({sum(p.stat().st_size for p in directory.glob('*.jsonl')) / 1024:.0f} KiB)"
            )
            results = [
                _bench("syn  jsonl  report", lambda: json_journal.report(end), args.repeat),
                _bench("syn  duckdb report", lambda: duck_journal.report(end), args.repeat),
                _bench(
                    "syn  jsonl  trend",
                    lambda: _trend_jsonl(json_journal, args.synthetic_days, end),
                    args.repeat,
                ),
                _bench(
                    "syn  duckdb trend",
                    lambda: duck.trend(args.synthetic_days, end=end),
                    args.repeat,
                ),
            ]
            _rows(results)
            duck.close()


if __name__ == "__main__":
    main()
