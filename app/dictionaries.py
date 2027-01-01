"""Code-defined dictionaries mirrored into SQLite for display and admin edits.

The specs below stay the source of truth for allowed values. Startup sync
inserts new code values, refreshes default labels, and marks removed values
inactive instead of deleting them. Operators may only change the display label,
sort order, and enabled flag; the value itself still comes from code.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import document_parser, policy, secret_store, sqlite_store

logger = logging.getLogger("ai-memory-mcp")

_MAX_LABEL = 80
_MAX_SORT = 1_000_000
_CACHE_TTL = 30.0
_CACHE_LOCK = threading.RLock()
_cache: dict[str, tuple[float, Any]] = {}
_synced: set[str] = set()
_revision = 0

_CACHE_LABELS = {
    "memory": "MEMORY",
    "redis": "REDIS",
    "garnet": "GARNET",
    "sqlite": "SQLITE",
}
_QUEUE_LABELS = {
    "memory": "MEMORY",
    "redis": "REDIS",
    "nats": "NATS",
    "sqlite": "SQLITE",
}
_POLICY_LABELS = {
    "both": "正则 + 本地模型",
    "regex": "仅正则",
    "model": "仅本地模型",
    "reject": "发现凭证就拒绝",
    "allow": "不脱敏",
}


@dataclass(frozen=True)
class ItemSpec:
    value: str
    label: str


@dataclass(frozen=True)
class TypeSpec:
    code: str
    name: str
    description: str
    items: tuple[ItemSpec, ...]


def _pairs(items: tuple[tuple[str, str], ...]) -> tuple[ItemSpec, ...]:
    return tuple(ItemSpec(value, label) for value, label in items)


def _from_choices(values: tuple[str, ...], labels: dict[str, str]) -> tuple[ItemSpec, ...]:
    return tuple(ItemSpec(value, labels.get(value, value)) for value in values)


def specs() -> tuple[TypeSpec, ...]:
    """Every namespace initialized from code. Add a new value here, not in the DB."""
    config_kinds = tuple(ItemSpec(kind, spec.label) for kind, spec in secret_store.KINDS.items())
    return (
        TypeSpec("config_kind", "配置种类", "服务配置里的配置类型", config_kinds),
        TypeSpec(
            "storage_provider",
            "存储实现",
            "对象存储的 provider",
            _pairs(secret_store._STORAGE_PROVIDERS),
        ),
        TypeSpec(
            "cache_backend",
            "缓存后端",
            "查询向量缓存可选的后端",
            _from_choices(secret_store._CACHE_BACKEND_CHOICES, _CACHE_LABELS),
        ),
        TypeSpec(
            "queue_backend",
            "队列后端",
            "整理队列可选的后端",
            _from_choices(secret_store._QUEUE_BACKEND_CHOICES, _QUEUE_LABELS),
        ),
        TypeSpec(
            "secret_policy",
            "脱敏策略",
            "写入前的凭证处理策略",
            _from_choices(policy.SECRET_POLICY_CHOICES, _POLICY_LABELS),
        ),
        TypeSpec(
            "backup_target",
            "备份目标",
            "备份归档的存放位置",
            _pairs(
                (
                    ("local", "本机"),
                    ("s3", "S3 / OSS"),
                    ("ftp", "FTP"),
                    ("webdav", "WebDAV"),
                )
            ),
        ),
        TypeSpec(
            "backup_reason",
            "备份触发方式",
            "备份历史里的触发来源",
            _pairs(
                (
                    ("manual", "手动"),
                    ("interval", "定时"),
                    ("first", "首次"),
                    ("overdue", "超期补备"),
                    ("daily", "每日"),
                    ("catch-up", "补备"),
                    ("qdrant", "Qdrant 快照"),
                    ("state", "状态与配置"),
                    ("graphiti", "Graphiti 图库"),
                )
            ),
        ),
        TypeSpec(
            "activity_outcome",
            "请求结果",
            "请求记录的处理结果",
            _pairs((("all", "全部"), ("ok", "成功"), ("failed", "失败"))),
        ),
        TypeSpec(
            "memory_status",
            "记忆状态",
            "记忆库的状态筛选",
            _pairs((("all", "全部"), ("active", "有效"), ("inactive", "失效"))),
        ),
        TypeSpec(
            "doc_parser",
            "文档解析策略",
            "把 Markdown 切成记忆块的策略",
            tuple(ItemSpec(value, label) for value, label in document_parser.STRATEGIES),
        ),
        TypeSpec(
            "doc_run",
            "文档执行策略",
            "文档解析什么时候扫描",
            tuple(ItemSpec(value, label) for value, label in document_parser.RUN_MODES),
        ),
        TypeSpec(
            "trust_tier",
            "默认信任",
            "没写写入者、或不在高低名单里时的信任档",
            _pairs((("high", "高"), ("normal", "普通"), ("low", "低"))),
        ),
    )


# (kind, field) -> dictionary namespace used to label and order its choices.
CHOICE_TYPES = {
    ("cache", "backend"): "cache_backend",
    ("queue", "backend"): "queue_backend",
    ("runtime", "secret_policy"): "secret_policy",
    ("runtime", "trust_default"): "trust_tier",
    ("parser", "strategy"): "doc_parser",
    ("parser", "run_mode"): "doc_run",
}


class DictionaryError(Exception):
    """A dictionary item could not be saved."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _open(path: Path) -> sqlite3.Connection:
    connection = sqlite_store.connect(str(path))
    connection.row_factory = sqlite3.Row
    return connection


def _cache_key(path: Path, name: str) -> str:
    return f"{path}:{name}"


def _cache_get(path: Path, name: str) -> Any | None:
    key = _cache_key(path, name)
    with _CACHE_LOCK:
        found = _cache.get(key)
        if found is None:
            return None
        expires, value = found
        if expires <= time.monotonic():
            _cache.pop(key, None)
            return None
        return value


def _cache_put(path: Path, name: str, value: Any) -> None:
    with _CACHE_LOCK:
        _cache[_cache_key(path, name)] = (time.monotonic() + _CACHE_TTL, value)


def _cache_clear(path: Path) -> None:
    prefix = f"{path}:"
    with _CACHE_LOCK:
        for key in [item for item in _cache if item.startswith(prefix)]:
            _cache.pop(key, None)


def revision() -> int:
    """Bumped whenever code sync or an operator edit changes dictionary rows."""
    with _CACHE_LOCK:
        return _revision


def _bump_revision() -> None:
    global _revision
    with _CACHE_LOCK:
        _revision += 1


def ensure_synced(path: Path) -> None:
    """Sync once per process path. Reads then stay cache-friendly."""
    key = str(path)
    with _CACHE_LOCK:
        if key in _synced:
            return
        sync(path)
        _synced.add(key)


def sync(path: Path) -> None:
    """Upsert the code specs. Operator-edited labels are preserved."""
    connection = _open(path)
    try:
        stamp = _now()
        connection.execute("BEGIN IMMEDIATE")
        try:
            for type_order, spec in enumerate(specs()):
                connection.execute(
                    """
                    INSERT INTO dict_type
                        (code, name, description, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (code) DO UPDATE SET
                        name = excluded.name,
                        description = excluded.description,
                        sort_order = excluded.sort_order,
                        updated_at = excluded.updated_at
                    """,
                    (spec.code, spec.name, spec.description, type_order, stamp, stamp),
                )
                existing = {
                    str(row["value"]): row
                    for row in connection.execute(
                        """
                        SELECT id, value, label, default_label
                        FROM dict_item WHERE type_code = ? AND builtin = 1
                        """,
                        (spec.code,),
                    )
                }
                for item_order, item in enumerate(spec.items):
                    old = existing.pop(item.value, None)
                    if old is None:
                        connection.execute(
                            """
                            INSERT INTO dict_item (
                                type_code, value, label, default_label, sort_order,
                                enabled, active, builtin, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
                            """,
                            (
                                spec.code,
                                item.value,
                                item.label,
                                item.label,
                                item_order,
                                stamp,
                                stamp,
                            ),
                        )
                        continue
                    label = str(old["label"] or "")
                    if not label or label == str(old["default_label"] or ""):
                        label = item.label
                    connection.execute(
                        """
                        UPDATE dict_item
                        SET label = ?, default_label = ?, active = 1,
                            builtin = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (label, item.label, stamp, old["id"]),
                    )
                for old in existing.values():
                    connection.execute(
                        "UPDATE dict_item SET active = 0, updated_at = ? WHERE id = ?",
                        (stamp, old["id"]),
                    )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    _cache_clear(path)
    _bump_revision()
    with _CACHE_LOCK:
        _synced.add(str(path))


def _item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "value": str(row["value"]),
        "label": str(row["label"]),
        "default_label": str(row["default_label"]),
        "sort_order": int(row["sort_order"]),
        "enabled": bool(row["enabled"]),
        "active": bool(row["active"]),
        "builtin": bool(row["builtin"]),
    }


def catalog(path: Path) -> list[dict[str, Any]]:
    with _CACHE_LOCK:
        cached = _cache_get(path, "catalog")
        if cached is not None:
            return cached
        connection = _open(path)
        try:
            types = connection.execute(
                """
                SELECT code, name, description, sort_order
                FROM dict_type ORDER BY sort_order, code
                """
            ).fetchall()
            items = connection.execute(
                """
                SELECT id, type_code, value, label, default_label, sort_order,
                       enabled, active, builtin
                FROM dict_item ORDER BY type_code, sort_order, id
                """
            ).fetchall()
        finally:
            connection.close()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in items:
            grouped.setdefault(str(row["type_code"]), []).append(_item(row))
        found = [
            {
                "code": str(row["code"]),
                "name": str(row["name"]),
                "description": str(row["description"]),
                "sort_order": int(row["sort_order"]),
                "items": grouped.get(str(row["code"]), []),
            }
            for row in types
        ]
        _cache_put(path, "catalog", found)
        return found


def entries(path: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Read-only label/order/flag map. A missing file returns an empty map."""
    with _CACHE_LOCK:
        if not path.is_file():
            return {}
        cached = _cache_get(path, "entries")
        if cached is not None:
            return cached
        try:
            connection = sqlite3.connect(path, timeout=2)
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    """
                    SELECT type_code, value, label, sort_order, enabled, active
                    FROM dict_item
                    """
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return {}
        found: dict[str, dict[str, dict[str, Any]]] = {}
        for row in rows:
            found.setdefault(str(row["type_code"]), {})[str(row["value"])] = {
                "label": str(row["label"]),
                "sort_order": int(row["sort_order"]),
                "enabled": bool(row["enabled"]),
                "active": bool(row["active"]),
            }
        _cache_put(path, "entries", found)
        return found


def update_item(
    path: Path,
    type_code: str,
    value: str,
    *,
    label: str | None = None,
    sort_order: int | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """Change the operator-editable fields of one built-in item."""
    if label is not None:
        if not isinstance(label, str):
            raise DictionaryError("显示名必须是字符串")
        label = label.strip()
        if not label or len(label) > _MAX_LABEL:
            raise DictionaryError(f"显示名要填写，且不超过 {_MAX_LABEL} 个字符")
    if sort_order is not None:
        if (
            isinstance(sort_order, bool)
            or not isinstance(sort_order, int)
            or not 0 <= sort_order <= _MAX_SORT
        ):
            raise DictionaryError(f"排序要是 0 到 {_MAX_SORT} 的整数")
    if enabled is not None and not isinstance(enabled, bool):
        raise DictionaryError("启用状态无效")
    updates: list[str] = []
    params: list[Any] = []
    if label is not None:
        updates.append("label = ?")
        params.append(label)
    if sort_order is not None:
        updates.append("sort_order = ?")
        params.append(sort_order)
    if enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if enabled else 0)
    if not updates:
        raise DictionaryError("没有要修改的内容")

    connection = _open(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute(
                "SELECT id FROM dict_item WHERE type_code = ? AND value = ?",
                (type_code, value),
            ).fetchone()
            if row is None:
                raise DictionaryError("没有这条字典项")
            updates.append("updated_at = ?")
            params.extend((_now(), row["id"]))
            # nosemgrep
            connection.execute(
                f"UPDATE dict_item SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )
            saved = connection.execute(
                """
                SELECT id, value, label, default_label, sort_order,
                       enabled, active, builtin
                FROM dict_item WHERE id = ?
                """,
                (row["id"],),
            ).fetchone()
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    if saved is None:
        raise DictionaryError("没有这条字典项")
    _cache_clear(path)
    _bump_revision()
    return _item(saved)
