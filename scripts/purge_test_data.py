"""Find and remove the rows a test run left in a live database.

Read-only by default; it prints what carries the test mark and touches nothing.

    python scripts/purge_test_data.py                    # 只读盘点
    python scripts/purge_test_data.py --qdrant            # 连 Qdrant 一起盘点
    python scripts/purge_test_data.py --bad-ids           # 非 UUID 的 id 也算可疑
    python scripts/purge_test_data.py --apply             # 删除 SQLite 里的测试行
    python scripts/purge_test_data.py --qdrant --apply    # 连点一起删

Two marks say "a test wrote this": `origin = 'test'` on queue rows
(`app/data_origin.py`) and a `test:` user-id prefix (`tests/marks.py`). `--bad-ids`
adds a third, weaker signal: a memory id that is not a UUID cannot be a Qdrant
point either, which is exactly the shape of the `srv1` / `sum1` leftovers from
2026-12-13. It is opt-in because an old database may hold ids from a server that
accepted other formats.

Nothing is deleted without `--apply`, and every deletion is listed first.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import backup_gate, scope_field  # noqa: E402
from tests import marks  # noqa: E402

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# Table, the predicate that marks a row, and the columns worth printing.
TABLES: tuple[tuple[str, str, str], ...] = (
    ("review_item", "origin = 'test'", "id, memory_id, tool, status, scope_id, created_at"),
    ("review_archive", "origin = 'test'", "id, memory_id, tool, status, scope_id, archived_at"),
    ("distill_queue", "scope_id LIKE 'test:%'", "id, scope_id, memory_id"),
    ("retrieval_gap", "scope_id LIKE 'test:%'", "id, scope_id, query"),
)


def _rows(
    connection: sqlite3.Connection, table: str, predicate: str, columns: str
) -> list[dict[str, Any]]:
    try:
        # nosemgrep
        found = connection.execute(
            f"SELECT {columns} FROM {table} WHERE {predicate} ORDER BY 1"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return []
        raise
    return [dict(row) for row in found]


def _scan_sqlite(path: Path, *, bad_ids: bool) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        for table, predicate, columns in TABLES:
            found[table] = _rows(connection, table, predicate, columns)
        if bad_ids:
            for table, _predicate, columns in TABLES[:2]:
                extra = _rows(
                    connection,
                    table,
                    "memory_id NOT LIKE '%-%-%-%-%'",
                    columns,
                )
                known = {row["id"] for row in found[table]}
                found[table].extend(row for row in extra if row["id"] not in known)
    finally:
        connection.close()
    return found


def _print_sqlite(path: Path, found: dict[str, list[dict[str, Any]]]) -> int:
    total = 0
    for table, rows in found.items():
        if not rows:
            continue
        total += len(rows)
        print(f"\n{table}（{len(rows)} 行）")
        for row in rows:
            shown = "  ".join(f"{key}={value}" for key, value in row.items())
            print(f"  {shown[:180]}")
    if total == 0:
        print(f"{path}：没有带测试标记的行")
    return total


def _apply_sqlite(path: Path, found: dict[str, list[dict[str, Any]]]) -> int:
    removed = 0
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for table, rows in found.items():
            ids = [int(row["id"]) for row in rows if row.get("id") is not None]
            for start in range(0, len(ids), 200):
                chunk = ids[start : start + 200]
                marks = ",".join("?" * len(chunk))
                # nosemgrep
                connection.execute(f"DELETE FROM {table} WHERE id IN ({marks})", chunk)
                removed += len(chunk)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    return removed


def _qdrant_scan() -> list[Any]:
    """Points whose payload carries a test mark."""
    from app import ai_memory_runtime as rt

    if rt.QDRANT_CLIENT is None:
        rt._open_qdrant()
    if rt.QDRANT_CLIENT is None:
        raise SystemExit("Qdrant 未初始化，先确认 .env 与网络")

    client = rt.QDRANT_CLIENT
    hits: list[Any] = []
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=rt.COLLECTION,
            limit=256,
            offset=offset,
            with_payload=["scope_id", "user_id", "origin"],
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            user_id = scope_field.payload_scope(payload, default="")
            if user_id.startswith(marks.TEST_USER_PREFIX) or (
                str(payload.get("origin") or "") == marks.TEST_ORIGIN
            ):
                hits.append(point.id)
        if offset is None:
            break
    return hits


def _print_qdrant(hits: list[Any]) -> None:
    from app import ai_memory_runtime as rt

    if not hits:
        print(f"\nQdrant {rt.COLLECTION}：没有带测试标记的点")
        return
    print(f"\nQdrant {rt.COLLECTION}（{len(hits)} 个点）")
    for point_id in hits[:20]:
        print(f"  {point_id}")
    if len(hits) > 20:
        print(f"  …… 另有 {len(hits) - 20} 个")


def _qdrant_delete(hits: list[Any]) -> int:
    from app import ai_memory_runtime as rt

    if hits and rt.QDRANT_CLIENT is not None:
        rt.QDRANT_CLIENT.delete(collection_name=rt.COLLECTION, points_selector=hits)
        return len(hits)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Purge rows a test run left behind")
    parser.add_argument("--db", default="", help="SQLite 路径，默认 data/ai-memory.sqlite")
    parser.add_argument("--qdrant", action="store_true", help="同时扫描 Qdrant 点")
    parser.add_argument("--bad-ids", action="store_true", help="非 UUID 的 memory id 也算可疑")
    parser.add_argument("--apply", action="store_true", help="真的删除（默认只读）")
    args = parser.parse_args(argv)

    path = Path(args.db) if args.db else ROOT / "data" / "ai-memory.sqlite"
    if not path.exists():
        print(f"找不到 {path}", file=sys.stderr)
        return 2

    found = _scan_sqlite(path, bad_ids=args.bad_ids)
    total = _print_sqlite(path, found)
    hits = _qdrant_scan() if args.qdrant else []
    if args.qdrant:
        _print_qdrant(hits)
    if not args.apply:
        print(f"\n共 {total} 行、{len(hits)} 个点。未改动任何数据（加 --apply 才删除）")
        return 0
    try:
        backup_gate.require(
            rt.BACKUP_HISTORY_DB, Path(rt.BACKUP.directory), prefix=rt.BACKUP.prefix
        )
    except backup_gate.BackupGateError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    removed = _apply_sqlite(path, found)
    deleted = _qdrant_delete(hits)
    print(f"\n已删除 {removed} 行、{deleted} 个点")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
