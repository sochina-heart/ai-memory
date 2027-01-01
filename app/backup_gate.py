"""Fresh-backup gate for migrations and other batch writes.

A migration may start only when every required backup kind has a recent
successful row, a local artifact, a matching SHA-256 sidecar, and a finish
time later than the newest recorded memory change.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import file_sha256

DEFAULT_KINDS = ("memory", "qdrant", "state", "graphiti")
_KIND_SPECS = {
    "memory": ("", ".tar.gz", ""),
    "qdrant": ("qdrant", ".snapshot.gz", "qdrant"),
    "state": ("state", ".tar.gz", "state"),
    "graphiti": ("graphiti", ".tar", "graphiti"),
}


class BackupGateError(Exception):
    """One required backup kind is missing, stale, or damaged."""


def _owned(name: str, prefix: str, kind: str) -> bool:
    marker, suffix, _directory = _KIND_SPECS[kind]
    if kind == "memory":
        label = (prefix or "ai-memory").strip("/") or "ai-memory"
        return re.fullmatch(rf"{re.escape(label)}-\d{{8}}T\d{{6}}Z\.tar\.gz", name) is not None
    return backup_lib.owned_archive_name(name, prefix, kind=marker, suffix=suffix)


def _artifact_path(directory: Path, name: str, kind: str) -> Path:
    return directory / _KIND_SPECS[kind][2] / name


def _latest_change(connection: sqlite3.Connection) -> datetime | None:
    try:
        row = connection.execute("SELECT MAX(at) FROM memory_audit").fetchone()
    except sqlite3.OperationalError:
        return None
    return backup_lib.parse_iso(row[0]) if row and row[0] else None


def check(
    history_db: Path,
    backup_directory: Path,
    *,
    prefix: str = "ai-memory",
    kinds: Sequence[str] = DEFAULT_KINDS,
    now: datetime | None = None,
    max_age: timedelta = timedelta(hours=24),
    changed_after: datetime | None = None,
) -> dict[str, Any]:
    """Return the accepted backup set or raise BackupGateError with every problem."""
    moment = now or datetime.now(UTC)
    if not history_db.is_file():
        raise BackupGateError(f"找不到备份历史库：{history_db}")
    connection = sqlite3.connect(f"file:{history_db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT name, finished_at FROM backup_history "
            "WHERE ok = 1 ORDER BY id DESC"
        ).fetchall()
        newest_change = changed_after or _latest_change(connection)
    finally:
        connection.close()
    problems: list[str] = []
    accepted: dict[str, Any] = {}
    for kind in kinds:
        if kind not in _KIND_SPECS:
            problems.append(f"未知备份类型：{kind}")
            continue
        selected = next((row for row in rows if _owned(str(row[0] or ""), prefix, kind)), None)
        if selected is None:
            problems.append(f"{kind}：没有成功备份记录")
            continue
        name = str(selected[0])
        finished = backup_lib.parse_iso(selected[1])
        artifact = _artifact_path(backup_directory, name, kind)
        if finished is None:
            problems.append(f"{kind}：备份完成时间无效")
            continue
        if moment - finished > max_age:
            problems.append(f"{kind}：最近备份已超过 {max_age}")
        if newest_change is not None and finished < newest_change:
            problems.append(f"{kind}：备份早于最近一次数据变更")
        if not artifact.is_file():
            problems.append(f"{kind}：本地备份产物不存在")
            continue
        recorded = backup_lib.read_checksum(artifact.parent, artifact.name)
        if recorded is None:
            problems.append(f"{kind}：缺少 SHA-256 校验文件")
        elif recorded != file_sha256(artifact):
            problems.append(f"{kind}：SHA-256 校验不一致")
        accepted[kind] = {
            "name": name,
            "finished_at": finished.isoformat(),
            "local": str(artifact),
        }
    if problems:
        raise BackupGateError("；".join(problems))
    return {
        "ok": True,
        "checked_at": moment.isoformat(),
        "newest_change": None if newest_change is None else newest_change.isoformat(),
        "backups": accepted,
    }


def require(
    history_db: Path,
    backup_directory: Path,
    *,
    prefix: str = "ai-memory",
    kinds: Sequence[str] = DEFAULT_KINDS,
) -> dict[str, Any]:
    """Gate one write operation and print a concise refusal when it is blocked."""
    try:
        return check(history_db, backup_directory, prefix=prefix, kinds=kinds)
    except BackupGateError as exc:
        raise BackupGateError(
            f"迁移前备份门禁未通过：{exc}。先完成并校验四类备份，再重试。"
        ) from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查迁移前四类备份是否完整且最新")
    parser.add_argument("--history-db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--prefix", default="ai-memory")
    args = parser.parse_args(argv)
    try:
        result = check(args.history_db, args.backup_dir, prefix=args.prefix)
    except BackupGateError as exc:
        print(str(exc))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
