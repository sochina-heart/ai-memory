"""Manual entity aliases, merges, and orphan cleanup on the Graphiti graph.

Aliases live in the shared SQLite file. A merge moves RELATES_TO and MENTIONS
onto the kept entity, then deletes the source in the same transaction. The
retired projection graph is not touched.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from app import audit_log, graph_view
from app.ai_memory_runtime import BACKUP_HISTORY_DB

_FACT_CAP = 20
_NAME_CAP = 200

_READ_PAIR = """
MATCH (src:Entity {uuid: $src})
OPTIONAL MATCH (dst:Entity {uuid: $dst})
OPTIONAL MATCH (src)-[r:RELATES_TO]-()
RETURN src.name AS src_name, dst.uuid AS dst_uuid, dst.name AS dst_name,
       collect(DISTINCT r.fact)[0..20] AS facts
"""

_MOVE_OUT = """
MATCH (src:Entity {uuid: $src}), (dst:Entity {uuid: $dst})
WHERE src <> dst
MATCH (src)-[r:RELATES_TO]->(other)
WHERE other <> dst AND other <> src
CREATE (dst)-[nr:RELATES_TO]->(other)
SET nr = properties(r)
DELETE r
"""

_MOVE_IN = """
MATCH (src:Entity {uuid: $src}), (dst:Entity {uuid: $dst})
WHERE src <> dst
MATCH (other)-[r:RELATES_TO]->(src)
WHERE other <> dst AND other <> src
CREATE (other)-[nr:RELATES_TO]->(dst)
SET nr = properties(r)
DELETE r
"""

_MOVE_MENTIONS = """
MATCH (src:Entity {uuid: $src}), (dst:Entity {uuid: $dst})
WHERE src <> dst
MATCH (ep)-[m:MENTIONS]->(src)
MERGE (ep)-[:MENTIONS]->(dst)
DELETE m
"""

_DELETE_SOURCE = """
MATCH (src:Entity {uuid: $src}), (dst:Entity {uuid: $dst})
WHERE src <> dst
DETACH DELETE src
"""

_ORPHANS = """
MATCH (e:Entity)
WHERE NOT (e)-[:RELATES_TO]-() AND NOT ()-[:MENTIONS]->(e)
RETURN e.uuid AS uuid, e.name AS name
LIMIT $limit
"""

_DELETE_ORPHAN = """
MATCH (e:Entity {uuid: $uuid})
WHERE NOT (e)-[:RELATES_TO]-() AND NOT ()-[:MENTIONS]->(e)
WITH e
DETACH DELETE e
RETURN 1 AS removed
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    connection = audit_log.connect(BACKUP_HISTORY_DB)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_alias (
            alias TEXT PRIMARY KEY,
            canonical TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_merge (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            source_uuid TEXT NOT NULL,
            target_uuid TEXT NOT NULL,
            source_name TEXT NOT NULL,
            target_name TEXT NOT NULL,
            facts_json TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            action TEXT NOT NULL,
            alias TEXT NOT NULL,
            canonical TEXT NOT NULL,
            detail TEXT NOT NULL
        )
        """
    )
    return connection


def _clean_name(value: str, label: str) -> tuple[str | None, str | None]:
    text = " ".join((value or "").split())
    if not text:
        return None, f"{label} is required"
    if len(text) > _NAME_CAP:
        return None, f"{label} must be at most {_NAME_CAP} characters"
    return text, None


def _clean_uuid(value: str, label: str) -> tuple[str | None, str | None]:
    text = (value or "").strip()
    if not text or len(text) > 80:
        return None, f"{label} is required"
    if any(char.isspace() for char in text):
        return None, f"{label} is invalid"
    return text, None


def list_admin() -> dict[str, Any]:
    """Aliases, recent merges, and entities with no relationships."""
    orphans = graph_view.run_statements([{"statement": _ORPHANS, "parameters": {"limit": 50}}])
    rows: list[dict[str, str]] = []
    if orphans.get("ok") is True:
        results = orphans.get("results") or []
        data = results[0].get("data", []) if results else []
        for item in data:
            row = item.get("row") or []
            if len(row) >= 2 and row[0]:
                rows.append({"uuid": str(row[0]), "name": str(row[1] or row[0])})
    connection = _connect()
    try:
        aliases = [
            {
                "alias": str(row["alias"]),
                "canonical": str(row["canonical"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in connection.execute(
                """
                SELECT alias, canonical, updated_at FROM entity_alias
                ORDER BY updated_at DESC LIMIT 100
                """
            )
        ]
        merges = []
        for row in connection.execute(
            """
            SELECT id, created_at, source_uuid, target_uuid, source_name, target_name, facts_json
            FROM entity_merge ORDER BY id DESC LIMIT 20
            """
        ):
            try:
                facts = json.loads(row["facts_json"])
            except json.JSONDecodeError:
                facts = []
            merges.append(
                {
                    "id": int(row["id"]),
                    "created_at": str(row["created_at"]),
                    "source_uuid": str(row["source_uuid"]),
                    "target_uuid": str(row["target_uuid"]),
                    "source_name": str(row["source_name"]),
                    "target_name": str(row["target_name"]),
                    "facts": facts if isinstance(facts, list) else [],
                }
            )
    finally:
        connection.close()
    payload: dict[str, Any] = {
        "ok": True,
        "aliases": aliases,
        "merges": merges,
        "orphans": rows,
        "audits": list_audit(),
    }
    if orphans.get("ok") is not True:
        payload["note"] = orphans.get("note") or orphans.get("error")
    return payload


def aliases() -> dict[str, str]:
    """All saved alias -> canonical pairs."""
    connection = _connect()
    try:
        return {
            str(row["alias"]): str(row["canonical"])
            for row in connection.execute("SELECT alias, canonical FROM entity_alias")
        }
    finally:
        connection.close()


def record_audit(action: str, alias: str, canonical: str, detail: str = "") -> None:
    """Append one alias-related audit row. A database error must not fail the action."""
    try:
        connection = _connect()
        try:
            connection.execute(
                """
                INSERT INTO entity_audit (created_at, action, alias, canonical, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    datetime.now(UTC).isoformat(timespec="seconds"),
                    str(action or "")[:64],
                    str(alias or "")[:_NAME_CAP],
                    str(canonical or "")[:_NAME_CAP],
                    str(detail or "")[:400],
                ),
            )
        finally:
            connection.close()
    except sqlite3.Error:
        return


def list_audit(limit: int = 30) -> list[dict[str, Any]]:
    connection = _connect()
    try:
        rows = connection.execute(
            """
            SELECT id, created_at, action, alias, canonical, detail
            FROM entity_audit ORDER BY id DESC LIMIT ?
            """,
            (max(1, min(200, int(limit))),),
        ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "action": str(row["action"]),
                "alias": str(row["alias"]),
                "canonical": str(row["canonical"]),
                "detail": str(row["detail"]),
            }
            for row in rows
        ]
    finally:
        connection.close()


def delete_alias(alias: str) -> dict[str, Any]:
    """Remove one alias row. Used when revoking an accepted alignment."""
    left, error = _clean_name(alias, "alias")
    if error or left is None:
        return {"ok": False, "error": error or "alias is required"}
    connection = _connect()
    try:
        cursor = connection.execute("DELETE FROM entity_alias WHERE alias = ?", (left,))
    finally:
        connection.close()
    return {"ok": True, "alias": left, "deleted": cursor.rowcount > 0}


def save_alias(alias: str, canonical: str) -> dict[str, Any]:
    left, error = _clean_name(alias, "alias")
    if error or left is None:
        return {"ok": False, "error": error or "alias is required"}
    right, error = _clean_name(canonical, "canonical")
    if error or right is None:
        return {"ok": False, "error": error or "canonical is required"}
    if left.casefold() == right.casefold():
        return {"ok": False, "error": "alias and canonical are the same name"}
    connection = _connect()
    try:
        connection.execute(
            """
            INSERT INTO entity_alias (alias, canonical, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(alias) DO UPDATE SET
                canonical = excluded.canonical,
                updated_at = excluded.updated_at
            """,
            (left, right, _now()),
        )
    finally:
        connection.close()
    record_audit("entity_alias_saved", left, right)
    return {"ok": True, "alias": left, "canonical": right}


def merge_entities(source_uuid: str, target_uuid: str) -> dict[str, Any]:
    """Move the source entity's edges onto the target, then delete the source."""
    src, error = _clean_uuid(source_uuid, "source_uuid")
    if error or src is None:
        return {"ok": False, "error": error or "source_uuid is required"}
    dst, error = _clean_uuid(target_uuid, "target_uuid")
    if error or dst is None:
        return {"ok": False, "error": error or "target_uuid is required"}
    if src == dst:
        return {"ok": False, "error": "source and target are the same entity"}
    preview = graph_view.run_statements(
        [{"statement": _READ_PAIR, "parameters": {"src": src, "dst": dst}}]
    )
    if preview.get("ok") is not True:
        return preview
    results = preview.get("results") or []
    data = results[0].get("data", []) if results else []
    row = (data[0].get("row") if data else None) or []
    if len(row) < 3 or not row[1]:
        return {"ok": False, "error": "source or target entity was not found"}
    source_name = str(row[0] or src)
    target_name = str(row[2] or dst)
    facts = [str(item)[:240] for item in (row[3] or []) if item][:_FACT_CAP]
    params = {"src": src, "dst": dst}
    moved = graph_view.run_statements(
        [
            {"statement": _MOVE_OUT, "parameters": params},
            {"statement": _MOVE_IN, "parameters": params},
            {"statement": _MOVE_MENTIONS, "parameters": params},
            {"statement": _DELETE_SOURCE, "parameters": params},
        ]
    )
    if moved.get("ok") is not True:
        return moved
    if source_name.casefold() != target_name.casefold():
        save_alias(source_name, target_name)
    connection = _connect()
    try:
        connection.execute(
            """
            INSERT INTO entity_merge (
                created_at, source_uuid, target_uuid, source_name, target_name, facts_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _now(),
                src,
                dst,
                source_name[:_NAME_CAP],
                target_name[:_NAME_CAP],
                json.dumps(facts, ensure_ascii=False),
            ),
        )
    finally:
        connection.close()
    return {
        "ok": True,
        "source_uuid": src,
        "target_uuid": dst,
        "source_name": source_name,
        "target_name": target_name,
        "facts": facts,
    }


def delete_orphan(entity_uuid: str) -> dict[str, Any]:
    """Delete one entity that still has no RELATES_TO and no MENTIONS."""
    wanted, error = _clean_uuid(entity_uuid, "uuid")
    if error or wanted is None:
        return {"ok": False, "error": error or "uuid is required"}
    result = graph_view.run_statements(
        [{"statement": _DELETE_ORPHAN, "parameters": {"uuid": wanted}}]
    )
    if result.get("ok") is not True:
        return result
    results = result.get("results") or []
    data = results[0].get("data", []) if results else []
    if not data:
        return {"ok": False, "error": "entity is not an orphan"}
    return {"ok": True, "uuid": wanted}
