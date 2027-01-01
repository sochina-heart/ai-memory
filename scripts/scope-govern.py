#!/usr/bin/env python3
"""Inventory and, after confirmation, move leftover pseudo-project scopes.

Default is dry-run. `--apply` also needs `--confirm` and `--map-file`.
Rollback restores scope metadata from a manifest. Nothing here deletes
directories or disks.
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
    eval_gold,
    scope_govern,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="伪项目 scope 治理，默认只盘点")
    parser.add_argument("--sources", default="workdir,demo,soft", help="逗号分隔的来源 slug")
    parser.add_argument("--category", default="", help="只看这一类")
    parser.add_argument("--map-file", type=Path, help="确认后的来源到目标映射")
    parser.add_argument("--out", type=Path, default=Path("data/scope-govern.json"))
    parser.add_argument("--manifest", type=Path, default=Path("data/scope-govern-manifest.json"))
    parser.add_argument("--apply", action="store_true", help="按映射迁移；还要同时给 --confirm")
    parser.add_argument("--confirm", action="store_true", help="确认写入正式库")
    parser.add_argument("--rollback", type=Path, help="按 manifest 回滚 scope")
    args = parser.parse_args(argv)

    rt._connect_memory()
    sources = [item.strip() for item in args.sources.split(",") if item.strip()]
    try:
        mapping = scope_govern.load_mapping(args.map_file) if args.map_file else {}
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.rollback:
        if args.confirm:
            try:
                backup_gate.require(
                    rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
                )
            except backup_gate.BackupGateError as exc:
                print(str(exc), file=sys.stderr)
                return 1
        result = scope_govern.rollback(args.rollback, confirm=args.confirm)
        eval_gold.atomic_write(args.out, result)
        print(json.dumps({k: result[k] for k in result if k != "items"}, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if args.apply:
        if not args.confirm:
            print("写入正式库需要同时给 --apply 和 --confirm", file=sys.stderr)
            return 1
        if not mapping:
            print("迁移需要 --map-file", file=sys.stderr)
            return 1
        try:
            backup_gate.require(
                rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
            )
        except backup_gate.BackupGateError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        result = scope_govern.apply(
            sources, mapping=mapping, confirm=True, manifest_path=args.manifest
        )
    else:
        result = scope_govern.inventory(sources, mapping=mapping, category=args.category or None)
        result["applied"] = False
    eval_gold.atomic_write(args.out, result)
    print(
        f"盘点 {len(result.get('items') or [])} 条，"
        f"可迁移 {result.get('movable', result.get('moved', 0))}，"
        f"只报告 {result.get('held', 0)}"
    )
    print(f"清单已写入 {args.out}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
