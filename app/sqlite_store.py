"""SQLite backing for the query-vector cache and the distill queue.

Both stores share one file. The cache keeps a bounded LRU of vectors. The queue
keeps episode ids in insertion order and removes a row when it is taken. A
restart leaves both in place. Storage errors on the cache are swallowed. A full
or failing queue put returns False.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("ai-memory-mcp")

_POLL_S = 0.05


def _add_column(connection: sqlite3.Connection, sql: str) -> bool:
    """Run one ADD COLUMN, tolerating a connection that won the same race.

    Two threads can open the same file during startup: each reads the column
    list, both see the column missing, and the loser's ALTER raises "duplicate
    column name". That is the intended end state, not a failure. Returns True
    when this call added the column, so the caller can skip its backfill (the
    winner has already run it).
    """
    try:
        connection.execute(sql)
    except sqlite3.OperationalError as exc:
        if "duplicate column name" not in str(exc):
            raise
        return False
    return True


_SCOPE_TABLES = (
    "distill_queue",
    "retrieval_gap",
    "review_item",
    "review_archive",
    "dedupe_candidate",
    "retention_rule",
)


def _rename_scope_columns(connection: sqlite3.Connection) -> None:
    """Rename the legacy scope column in place. Values stay unchanged."""
    for table in _SCOPE_TABLES:
        # Table names come from the fixed _SCOPE_TABLES allowlist.
        pragma = f"PRAGMA table_info({table})"  # nosemgrep: ai-memory-dynamic-sql
        columns = {str(row[1]) for row in connection.execute(pragma).fetchall()}
        if "user_id" in columns and "scope_id" not in columns:
            alter = f"ALTER TABLE {table} RENAME COLUMN user_id TO scope_id"  # nosemgrep
            connection.execute(alter)


def connect(path: str) -> sqlite3.Connection:
    """Open the file, create the tables, and keep the file readable only by this user."""
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(file, timeout=5, check_same_thread=False, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA busy_timeout=5000")
    _rename_scope_columns(connection)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS embed_cache (
            prefix TEXT NOT NULL,
            slot TEXT NOT NULL,
            payload TEXT NOT NULL,
            expires_at REAL NOT NULL,
            used_at REAL NOT NULL,
            PRIMARY KEY (prefix, slot)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS distill_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            slot TEXT NOT NULL DEFAULT 'ai-memory:distill'
        )
        """
    )
    columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(distill_queue)").fetchall()
    }
    if "slot" not in columns:
        _add_column(
            connection,
            "ALTER TABLE distill_queue ADD COLUMN slot TEXT NOT NULL DEFAULT 'ai-memory:distill'",
        )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS backup_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            reason TEXT NOT NULL,
            ok INTEGER NOT NULL,
            target TEXT NOT NULL,
            name TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            count INTEGER NOT NULL,
            local TEXT NOT NULL,
            remote TEXT NOT NULL,
            error TEXT NOT NULL
        )
        """
    )
    # Legacy: schedule runs now live in data/<job>/<id>.json. The table stays so
    # an upgraded database keeps its old rows and schema checks stay stable.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schedule_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job TEXT NOT NULL,
            at TEXT NOT NULL,
            ok INTEGER NOT NULL,
            text TEXT NOT NULL,
            stats TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS schedule_run_job
        ON schedule_run (job, id)
        """
    )
    # One row per question-generation. The questions themselves live in a file
    # named after this id; the row only keeps the path and the list columns.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS eval_question_set (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            path TEXT NOT NULL,
            count INTEGER NOT NULL,
            llm_model TEXT NOT NULL DEFAULT '',
            llm_profile TEXT NOT NULL DEFAULT '',
            overlap_violations INTEGER NOT NULL DEFAULT 0,
            collection TEXT NOT NULL DEFAULT '',
            points INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS eval_recall_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            path TEXT NOT NULL,
            question_set_id INTEGER,
            recall_at_5 REAL,
            top1 REAL,
            misses INTEGER,
            queries INTEGER,
            median_ms REAL,
            p99_ms REAL,
            abstain_empty INTEGER,
            abstain_queries INTEGER
        )
        """
    )
    # Wrong feedback that still has the search query. The query stays here;
    # the recall page only reads the count and the separate score.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS eval_feedback_case (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            query TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            query_hash TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS eval_feedback_case_pair
        ON eval_feedback_case (memory_id, query_hash)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS dict_type (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            sort_order INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS dict_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type_code TEXT NOT NULL,
            value TEXT NOT NULL,
            label TEXT NOT NULL,
            default_label TEXT NOT NULL,
            sort_order INTEGER NOT NULL,
            enabled INTEGER NOT NULL,
            active INTEGER NOT NULL,
            builtin INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (type_code, value)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS dict_item_type
        ON dict_item (type_code, sort_order, id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS doc_ingest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            ok INTEGER NOT NULL,
            strategy TEXT NOT NULL,
            doc_dir TEXT NOT NULL,
            project TEXT NOT NULL,
            files INTEGER NOT NULL,
            added INTEGER NOT NULL,
            updated INTEGER NOT NULL,
            skipped INTEGER NOT NULL,
            deleted INTEGER NOT NULL,
            rejected INTEGER NOT NULL,
            error TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'done',
            pending INTEGER NOT NULL DEFAULT 0,
            profile TEXT NOT NULL DEFAULT '',
            trigger TEXT NOT NULL DEFAULT ''
        )
        """
    )
    ingest_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(doc_ingest)").fetchall()
    }
    if "status" not in ingest_columns:
        _add_column(
            connection, "ALTER TABLE doc_ingest ADD COLUMN status TEXT NOT NULL DEFAULT 'done'"
        )
    if "pending" not in ingest_columns:
        _add_column(
            connection, "ALTER TABLE doc_ingest ADD COLUMN pending INTEGER NOT NULL DEFAULT 0"
        )
    if "profile" not in ingest_columns:
        _add_column(
            connection, "ALTER TABLE doc_ingest ADD COLUMN profile TEXT NOT NULL DEFAULT ''"
        )
    if "trigger" not in ingest_columns:
        _add_column(
            connection, "ALTER TABLE doc_ingest ADD COLUMN trigger TEXT NOT NULL DEFAULT ''"
        )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS doc_ingest_profile
        ON doc_ingest (profile, id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS parser_schedule_slot (
            profile TEXT PRIMARY KEY,
            run_at TEXT NOT NULL,
            slot_date TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS doc_ingest_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ingest_id INTEGER NOT NULL,
            document_path TEXT NOT NULL,
            ref TEXT NOT NULL,
            action TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            redacted INTEGER NOT NULL,
            error TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS doc_ingest_item_ingest
        ON doc_ingest_item (ingest_id, id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS doc_file_mtime (
            doc_dir TEXT NOT NULL,
            project TEXT NOT NULL,
            document_path TEXT NOT NULL,
            strategy TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (doc_dir, project, document_path)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS retrieval_gap (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            tool TEXT NOT NULL,
            kind TEXT NOT NULL,
            mode TEXT NOT NULL,
            query TEXT NOT NULL,
            scope TEXT NOT NULL,
            project TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            top_score REAL,
            score_key TEXT NOT NULL,
            threshold REAL,
            redacted INTEGER NOT NULL,
            query_state TEXT NOT NULL DEFAULT 'stored',
            query_len INTEGER NOT NULL DEFAULT 0,
            query_flags TEXT NOT NULL DEFAULT ''
        )
        """
    )
    gap_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(retrieval_gap)").fetchall()
    }
    if "query_state" not in gap_columns and _add_column(
        connection,
        "ALTER TABLE retrieval_gap ADD COLUMN query_state TEXT NOT NULL DEFAULT 'stored'",
    ):
        # Older rows only have the `redacted` flag. An empty query with that flag
        # set is a rejection; a kept text is a partial redaction.
        connection.execute(
            "UPDATE retrieval_gap SET query_state = 'rejected'"
            " WHERE redacted = 1 AND trim(query) = ''"
        )
        connection.execute(
            "UPDATE retrieval_gap SET query_state = 'redacted'"
            " WHERE redacted = 1 AND trim(query) <> ''"
        )
    if "query_len" not in gap_columns and _add_column(
        connection,
        "ALTER TABLE retrieval_gap ADD COLUMN query_len INTEGER NOT NULL DEFAULT 0",
    ):
        connection.execute("UPDATE retrieval_gap SET query_len = length(query)")
    if "query_flags" not in gap_columns:
        _add_column(
            connection,
            "ALTER TABLE retrieval_gap ADD COLUMN query_flags TEXT NOT NULL DEFAULT ''",
        )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS retrieval_gap_created
        ON retrieval_gap (created_at, id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS retrieval_gap_user
        ON retrieval_gap (scope_id, id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS review_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            tool TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            status TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            project TEXT NOT NULL,
            enters_search INTEGER NOT NULL DEFAULT 1,
            origin TEXT NOT NULL DEFAULT 'app'
        )
        """
    )
    review_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(review_item)").fetchall()
    }
    if "enters_search" not in review_columns and _add_column(
        connection,
        "ALTER TABLE review_item ADD COLUMN enters_search INTEGER NOT NULL DEFAULT 1",
    ):
        # Every `summary` row so far came from the daily-summary path, which never
        # enters ranked search. Backfill rather than claiming those rows can.
        connection.execute("UPDATE review_item SET enters_search = 0 WHERE tool = 'summary'")
    if "origin" not in review_columns:
        # Rows written before this column existed all came from the service itself;
        # 'app' is the right backfill, not a guess. A test run stamps 'test'.
        _add_column(
            connection,
            "ALTER TABLE review_item ADD COLUMN origin TEXT NOT NULL DEFAULT 'app'",
        )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS review_item_memory
        ON review_item (memory_id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS review_item_origin
        ON review_item (origin, id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS review_item_status
        ON review_item (status, updated_at, id)
        """
    )
    # Cold rows lifted out of review_item by the TTL sweep. Same file so one
    # backup and one permission story cover both; the live table stays small.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS review_archive (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            review_id INTEGER NOT NULL,
            memory_id TEXT NOT NULL,
            tool TEXT NOT NULL,
            status TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            project TEXT NOT NULL,
            enters_search INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived_at TEXT NOT NULL,
            reason TEXT NOT NULL,
            origin TEXT NOT NULL DEFAULT 'app'
        )
        """
    )
    archive_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(review_archive)").fetchall()
    }
    if "origin" not in archive_columns:
        _add_column(
            connection,
            "ALTER TABLE review_archive ADD COLUMN origin TEXT NOT NULL DEFAULT 'app'",
        )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS review_archive_time
        ON review_archive (archived_at, id)
        """
    )
    # Near-duplicate pairs for human review. Not review_item: a pending review
    # row is hidden from search while the gate is on, and these memories are
    # already live. The body stays in Qdrant.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS dedupe_candidate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            left_id TEXT NOT NULL,
            right_id TEXT NOT NULL,
            suggested_keep TEXT NOT NULL,
            cosine REAL NOT NULL,
            relation TEXT NOT NULL,
            status TEXT NOT NULL,
            origin TEXT NOT NULL DEFAULT 'app'
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS dedupe_candidate_pair
        ON dedupe_candidate (left_id, right_id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS dedupe_candidate_status
        ON dedupe_candidate (status, updated_at, id)
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS review_archive_memory
        ON review_archive (memory_id)
        """
    )
    # Per-scope retention. A blank project, scope_id, or category matches any
    # value. The singleton settings row is inserted on read, not here.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS retention_rule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            scope_id TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            ttl_days INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS retention_rule_scope
        ON retention_rule (project, scope_id, category)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS retention_setting (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL DEFAULT 0,
            interval_hours INTEGER NOT NULL DEFAULT 24,
            orphan_days INTEGER NOT NULL DEFAULT 0,
            last_run TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # Project key -> group slug. Retrieval reads project, then this group, then global.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS scope_group (
            project_key TEXT PRIMARY KEY,
            group_key TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS health_report (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            generated_at TEXT NOT NULL,
            body TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            action TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            machine TEXT NOT NULL,
            client TEXT NOT NULL,
            tool TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT '',
            project TEXT NOT NULL DEFAULT ''
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS memory_audit_memory
        ON memory_audit (memory_id, id)
        """
    )
    # Latest prompt-injection mark per memory and stage. Marking only; the
    # memory stays in search and its body is never stored here.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS injection_mark (
            memory_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            risk TEXT NOT NULL,
            score REAL NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            hits INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (memory_id, stage)
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS injection_mark_memory
        ON injection_mark (memory_id, stage)
        """
    )
    # Scoped bearers for this instance. The secret is stored as a hash.
    # The env access token is not a row here.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS access_token (
            id TEXT PRIMARY KEY,
            secret_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            scope_kind TEXT NOT NULL,
            scope_value TEXT NOT NULL DEFAULT '',
            label TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            grace_until TEXT NOT NULL DEFAULT '',
            revoked_at TEXT NOT NULL DEFAULT '',
            rotated_to TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    # Latest report from each client machine. The CLI sends its node id and
    # version on normal MCP calls. One row per machine, updated in place.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS client_node (
            node_id TEXT PRIMARY KEY,
            cli_version TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
        """
    )
    # Session-end fact extraction. The request inserts a row and returns; the
    # parent process runs the model later. A restart keeps the row.
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS absorb_job (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            transcript TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            max_facts INTEGER NOT NULL,
            provenance_writer TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            not_before REAL NOT NULL DEFAULT 0
        )
        """
    )
    _tighten(file)
    return connection


def _tighten(file: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        sibling = Path(f"{file}{suffix}")
        if sibling.exists():
            os.chmod(sibling, 0o600)


class SqliteEmbedCache:
    """Bounded LRU in `embed_cache`. `name` is what memory_health reports."""

    name = "sqlite"

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        maxsize: int,
        ttl: Callable[[], float],
        prefix: str = "ai-memory:embed",
    ) -> None:
        self._conn = connection
        self._maxsize = max(1, maxsize)
        self._ttl = ttl
        self._prefix = (prefix or "ai-memory:embed").rstrip(":") or "ai-memory:embed"
        self._lock = threading.Lock()

    def get(self, key: str) -> list[float] | None:
        if self._ttl() <= 0:
            return None
        slot = _slot(key)
        try:
            with self._lock:
                raw = self._read(slot)
        except sqlite3.Error:
            logger.warning("embed cache sqlite get failed", exc_info=True)
            return None
        return _parse_vector(raw)

    def put(self, key: str, vector: list[float]) -> None:
        ttl = self._ttl()
        if ttl <= 0 or not vector:
            return
        slot = _slot(key)
        payload = json.dumps([float(value) for value in vector], separators=(",", ":"))
        try:
            with self._lock:
                self._write(slot, payload, ttl)
        except sqlite3.Error:
            logger.warning("embed cache sqlite put failed", exc_info=True)

    def clear(self) -> None:
        try:
            with self._lock:
                self._run(lambda: self._delete_prefix())
        except sqlite3.Error:
            logger.warning("embed cache sqlite clear failed", exc_info=True)

    def _read(self, slot: str) -> str | None:
        def read() -> str | None:
            now = time.time()
            row = self._conn.execute(
                "SELECT payload, expires_at FROM embed_cache WHERE prefix = ? AND slot = ?",
                (self._prefix, slot),
            ).fetchone()
            if row is None:
                return None
            if float(row[1]) <= now:
                self._conn.execute(
                    "DELETE FROM embed_cache WHERE prefix = ? AND slot = ?",
                    (self._prefix, slot),
                )
                return None
            self._conn.execute(
                "UPDATE embed_cache SET used_at = ? WHERE prefix = ? AND slot = ?",
                (now, self._prefix, slot),
            )
            return str(row[0])

        return self._run(read)

    def _write(self, slot: str, payload: str, ttl: float) -> None:
        def write() -> None:
            now = time.time()
            self._conn.execute(
                """
                INSERT INTO embed_cache (prefix, slot, payload, expires_at, used_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (prefix, slot) DO UPDATE SET
                    payload = excluded.payload,
                    expires_at = excluded.expires_at,
                    used_at = excluded.used_at
                """,
                (self._prefix, slot, payload, now + ttl, now),
            )
            self._conn.execute(
                "DELETE FROM embed_cache WHERE prefix = ? AND expires_at <= ?",
                (self._prefix, now),
            )
            count = self._conn.execute(
                "SELECT COUNT(*) FROM embed_cache WHERE prefix = ?",
                (self._prefix,),
            ).fetchone()
            extra = int(count[0]) - self._maxsize
            if extra > 0:
                self._conn.execute(
                    """
                    DELETE FROM embed_cache
                    WHERE prefix = ? AND slot IN (
                        SELECT slot FROM embed_cache
                        WHERE prefix = ?
                        ORDER BY used_at ASC, slot ASC
                        LIMIT ?
                    )
                    """,
                    (self._prefix, self._prefix, extra),
                )

        self._run(write)

    def _delete_prefix(self) -> None:
        self._conn.execute("DELETE FROM embed_cache WHERE prefix = ?", (self._prefix,))

    def _run(self, work: Callable[[], Any]) -> Any:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = work()
        except Exception:
            _rollback(self._conn)
            raise
        self._conn.execute("COMMIT")
        return result

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


class SqliteDistillQueue:
    """Insertion-order queue. Taking a row deletes it, the same moment as BLPOP."""

    name = "sqlite"

    def __init__(
        self, connection: sqlite3.Connection, *, maxsize: int = 256, key: str = "ai-memory:distill"
    ) -> None:
        self._conn = connection
        self._maxsize = max(1, maxsize)
        self._key = key or "ai-memory:distill"
        self._lock = threading.Lock()

    def put(self, user_id: str, memory_id: str) -> bool:
        if not user_id or not memory_id:
            return False
        try:
            with self._lock:
                return bool(self._enqueue(user_id, memory_id))
        except sqlite3.Error:
            return False

    def get(self, timeout: float) -> tuple[str, str] | None:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._lock:
                item = self._take()
            if item is not None:
                return item
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(_POLL_S, remaining))

    def get_nowait(self) -> tuple[str, str] | None:
        return self.get(0)

    def depth(self) -> int | None:
        try:
            with self._lock:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM distill_queue WHERE slot = ?",
                    (self._key,),
                ).fetchone()
            return int(row[0])
        except sqlite3.Error:
            return None

    def _enqueue(self, user_id: str, memory_id: str) -> bool:
        def insert() -> bool:
            count = self._conn.execute(
                "SELECT COUNT(*) FROM distill_queue WHERE slot = ?",
                (self._key,),
            ).fetchone()
            if int(count[0]) >= self._maxsize:
                return False
            self._conn.execute(
                "INSERT INTO distill_queue (scope_id, memory_id, slot) VALUES (?, ?, ?)",
                (user_id, memory_id, self._key),
            )
            return True

        return bool(self._run(insert))

    def _take(self) -> tuple[str, str] | None:
        def take() -> tuple[str, str] | None:
            row = self._conn.execute(
                """
                SELECT id, scope_id, memory_id FROM distill_queue
                WHERE slot = ? ORDER BY id LIMIT 1
                """,
                (self._key,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM distill_queue WHERE id = ?", (row[0],))
            return str(row[1]), str(row[2])

        return self._run(take)

    def _run(self, work: Callable[[], Any]) -> Any:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = work()
        except Exception:
            _rollback(self._conn)
            raise
        self._conn.execute("COMMIT")
        return result

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass


def _slot(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _parse_vector(raw: str | None) -> list[float] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list) or not parsed:
        return None
    try:
        return [float(value) for value in parsed]
    except (TypeError, ValueError):
        return None


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass
