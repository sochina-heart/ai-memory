#!/usr/bin/env python3
"""Rename memory payload `user_id` to `scope_id`. Default is dry-run.

`--apply` also needs `--confirm`. Values are copied unchanged. Points whose
two fields disagree are reported and left untouched. SQLite columns are
renamed by opening the state database through `sqlite_store.connect`.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import scope_field, sqlite_store  # noqa: E402


def _classify(payload: dict[str, Any]) -> str:
    current = str(payload.get(scope_field.FIELD) or "").strip()
    legacy = str(payload.get(scope_field.LEGACY) or "").strip()
    if current and legacy and current != legacy:
        return "conflict"
    if current and legacy:
        return "both"
    if current:
        return "scope_only"
    if legacy:
        return "legacy_only"
    return "missing"


def _scroll() -> list[Any]:
    if rt.QDRANT_CLIENT is None:
        raise SystemExit("Qdrant is not connected")
    rows: list[Any] = []
    offset = None
    while True:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        rows.extend(points or [])
        if offset is None:
            return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把记忆作用域字段从 user_id 改名为 scope_id")
    parser.add_argument("--apply", action="store_true", help="写入新字段并删除旧字段")
    parser.add_argument("--confirm", action="store_true", help="确认写入")
    parser.add_argument("--sqlite", type=Path, default=None, help="状态库路径，默认用运行配置")
    args = parser.parse_args(argv)
    if args.apply and not args.confirm:
        print("拒绝写入：--apply 必须同时给 --confirm")
        return 2

    rt._connect_memory()
    counts = {"legacy_only": 0, "scope_only": 0, "both": 0, "conflict": 0, "missing": 0}
    conflicts: list[str] = []
    pending: list[tuple[str, str]] = []
    for point in _scroll():
        payload = dict(point.payload or {})
        kind = _classify(payload)
        counts[kind] += 1
        point_id = str(point.id)
        if kind == "conflict":
            conflicts.append(point_id)
            continue
        if kind in {"legacy_only", "both"}:
            pending.append((point_id, scope_field.payload_scope(payload)))

    print(
        "points",
        sum(counts.values()),
        "legacy_only",
        counts["legacy_only"],
        "scope_only",
        counts["scope_only"],
        "both",
        counts["both"],
        "conflict",
        counts["conflict"],
        "missing",
        counts["missing"],
    )
    if conflicts:
        print("conflict_ids", ",".join(conflicts[:20]))
    if not args.apply:
        print("dry-run: no points or tables changed")
        return 1 if conflicts else 0

    if not rt._acquire_write_lock("rename_scope_id"):
        print("memory store is busy, retry shortly")
        return 3
    changed = 0
    failed = 0
    try:
        for point_id, scope in pending:
            try:
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={scope_field.FIELD: scope},
                    points=[point_id],
                    wait=True,
                )
                rt.QDRANT_CLIENT.delete_payload(
                    collection_name=rt.COLLECTION,
                    keys=[scope_field.LEGACY],
                    points=[point_id],
                    wait=True,
                )
                changed += 1
            except Exception as exc:  # noqa: BLE001 - keep going and report the id
                failed += 1
                print("failed", point_id, type(exc).__name__)
    finally:
        rt.WRITE_LOCK.release()

    sqlite_path = args.sqlite or Path(rt.BACKUP_HISTORY_DB)
    connection = sqlite_store.connect(str(sqlite_path))
    connection.close()
    print("changed", changed, "failed", failed, "sqlite", sqlite_path)
    return 1 if failed or conflicts else 0


if __name__ == "__main__":
    raise SystemExit(main())
