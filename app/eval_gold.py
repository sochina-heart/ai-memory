"""Eval gold file helpers: backup, remap, validate, and rollback.

Question text and the abstain set stay frozen. Writes use a timestamped backup
and a temporary file plus replace. This module never deletes directories.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def load_questions(path: Path) -> dict[str, Any]:
    """Parse a question file. JSON errors raise ValueError."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"题面文件不存在：{path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"题面 JSON 损坏：{exc}") from exc
    if not isinstance(body, dict):
        raise ValueError("题面顶层必须是对象")
    items = body.get("items")
    if not isinstance(items, list):
        raise ValueError("题面缺少 items 列表")
    return body


def gold_ids(body: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for item in body.get("items") or []:
        if isinstance(item, dict):
            memory_id = str(item.get("id") or "").strip()
            if memory_id:
                found.add(memory_id)
    return found


def load_live_golds(path: Path | None = None) -> set[str]:
    """Read gold ids from the live question file. Missing file means no golds.

    A present but unreadable file raises, so callers can refuse to hide or move
    memories until the gold list can be checked.
    """
    from app import eval_recall

    target = path or eval_recall.questions_path()
    if not target.is_file():
        return set()
    return gold_ids(load_questions(target))


def affected(body: dict[str, Any], ids: set[str]) -> list[dict[str, Any]]:
    """Question rows whose gold id is in `ids`."""
    wanted = {item.strip() for item in ids if item and item.strip()}
    rows: list[dict[str, Any]] = []
    for item in body.get("items") or []:
        if not isinstance(item, dict):
            continue
        memory_id = str(item.get("id") or "").strip()
        if memory_id in wanted:
            rows.append(
                {
                    "id": memory_id,
                    "question": item.get("question"),
                    "project": item.get("project"),
                    "scope": item.get("scope"),
                    "category": item.get("category"),
                }
            )
    return rows


def parse_mapping(raw: Any) -> dict[str, str]:
    """Accept `{old: new}` or `{"maps": [{"old","new"}]}`. Ambiguous maps fail."""
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, dict) and isinstance(raw.get("maps"), list):
        for row in raw["maps"]:
            if not isinstance(row, dict):
                raise ValueError("maps 里每一项必须是对象")
            pairs.append((str(row.get("old") or "").strip(), str(row.get("new") or "").strip()))
    elif isinstance(raw, dict):
        for old, new in raw.items():
            if old in {"maps", "reason"}:
                continue
            pairs.append((str(old).strip(), str(new).strip()))
    elif isinstance(raw, list):
        for row in raw:
            if not isinstance(row, dict):
                raise ValueError("映射列表每一项必须是对象")
            pairs.append((str(row.get("old") or "").strip(), str(row.get("new") or "").strip()))
    else:
        raise ValueError("映射必须是对象或列表")
    mapping: dict[str, str] = {}
    for old, new in pairs:
        if not old or not new:
            raise ValueError("映射的 old / new 不能为空")
        previous = mapping.get(old)
        if previous and previous != new:
            raise ValueError(f"映射有歧义：{old} 同时指向 {previous} 和 {new}")
        mapping[old] = new
    return mapping


def plan_remap(body: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    """Dry-run remap. Does not write."""
    items = [item for item in body.get("items") or [] if isinstance(item, dict)]
    changes: list[dict[str, Any]] = []
    unused = sorted(set(mapping) - gold_ids(body))
    for item in items:
        old = str(item.get("id") or "").strip()
        new = mapping.get(old)
        if not new or new == old:
            continue
        changes.append(
            {
                "old_id": old,
                "new_id": new,
                "question": item.get("question"),
                "project": item.get("project"),
                "scope": item.get("scope"),
                "category": item.get("category"),
                "reason": "gold remap",
            }
        )
    return {
        "changed": len(changes),
        "unused_maps": unused,
        "changes": changes,
    }


def apply_mapping(body: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    clone = dict(body)
    items: list[Any] = []
    for item in body.get("items") or []:
        if not isinstance(item, dict):
            items.append(item)
            continue
        row = dict(item)
        old = str(row.get("id") or "").strip()
        new = mapping.get(old)
        if new:
            row["id"] = new
        items.append(row)
    clone["items"] = items
    return clone


def _item_keys(item: dict[str, Any]) -> tuple[str, ...]:
    return tuple(sorted(item))


def validate(
    body: dict[str, Any],
    *,
    original: dict[str, Any] | None = None,
    visible: set[str] | None = None,
    require_uuid: bool | None = None,
) -> list[str]:
    """Return human-readable problems. Empty list means the file is acceptable."""
    errors: list[str] = []
    items = body.get("items")
    if not isinstance(items, list):
        return ["题面缺少 items 列表"]
    if original is not None:
        missing = set(original) - set(body)
        extra = set(body) - set(original) - {"repaired_at", "repair"}
        if missing or extra:
            errors.append("顶层键集合与操作前不一致")
        original_items = [item for item in original.get("items") or [] if isinstance(item, dict)]
        if len(items) != len(original.get("items") or []):
            errors.append("items 条数与操作前不一致")
        if original.get("abstain") != body.get("abstain"):
            errors.append("弃答集被改动")
        if len(original_items) == len([item for item in items if isinstance(item, dict)]):
            after_items = [item for item in items if isinstance(item, dict)]
            for before, after in zip(original_items, after_items, strict=True):
                if before.get("question") != after.get("question"):
                    errors.append("问题正文被改动")
                    break
                if _item_keys(before) != _item_keys(after):
                    errors.append("题目键集合被改动")
                    break
    seen: set[str] = set()
    uuid_needed = require_uuid
    if uuid_needed is None:
        uuid_needed = all(
            bool(_UUID.fullmatch(str(item.get("id") or "")))
            for item in items
            if isinstance(item, dict) and item.get("question")
        )
    for item in items:
        if not isinstance(item, dict):
            errors.append("items 里有非对象条目")
            continue
        memory_id = str(item.get("id") or "").strip()
        if not memory_id:
            errors.append("存在空 gold id")
            continue
        if uuid_needed:
            try:
                UUID(memory_id)
            except ValueError:
                errors.append(f"gold id 不是 UUID：{memory_id}")
        if memory_id in seen:
            errors.append(f"gold id 重复：{memory_id}")
        seen.add(memory_id)
        if visible is not None and item.get("question") and memory_id not in visible:
            errors.append(f"gold 当前不可见：{memory_id}")
    return errors


def backup_questions(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    if backup.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, backup)
    return backup


def atomic_write(path: Path, body: dict[str, Any]) -> None:
    """Write JSON via a sibling temp file, keeping mode when the target exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(body, ensure_ascii=False, indent=2) + "\n"
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            current = path.stat()
            os.chmod(tmp, current.st_mode)
            try:
                os.chown(tmp, current.st_uid, current.st_gid)
            except (AttributeError, PermissionError, OSError):
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def rollback_questions(path: Path, backup: Path) -> None:
    if not backup.is_file():
        raise ValueError(f"备份不存在：{backup}")
    body = load_questions(backup)
    atomic_write(path, body)
