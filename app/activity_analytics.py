"""Optional read-only DuckDB queries over the JSONL activity journal.

The writer stays in `app.activity.ActivityLog`; this module never writes to
the journal or to a database file. It exposes a DuckDB view over `*.jsonl`
and a small set of typed queries. Importing this module is cheap; the DuckDB
connection is created on first use, so deployments without DuckDB keep working.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_VIEW = "activity_events"
_LOG = logging.getLogger("ai-memory-mcp")

# Explicit schema: `read_json_auto` guesses types from a sample, and an event
# with a differently typed field can change the whole view between runs.
_COLUMNS: dict[str, str] = {
    "at": "VARCHAR",
    "tool": "VARCHAR",
    "ok": "BOOLEAN",
    "mode": "VARCHAR",
    "scope": "VARCHAR",
    "project": "VARCHAR",
    "project_kind": "VARCHAR",
    "category": "VARCHAR",
    "count": "BIGINT",
    "added": "BIGINT",
    "deduped": "BIGINT",
    "lessons": "BIGINT",
    "cited": "BIGINT",
    "rejected_cites": "BIGINT",
    "elapsed_ms": "DOUBLE",
    "error": "VARCHAR",
    "superseded": "BOOLEAN",
    "supersede_error": "VARCHAR",
    "note": "VARCHAR",
    "verdict": "VARCHAR",
    "score": "DOUBLE",
    "stored": "BIGINT",
    "imported": "BIGINT",
    "failed": "BIGINT",
    "moved": "BIGINT",
    "folded": "BIGINT",
    "source": "VARCHAR",
    "target": "VARCHAR",
    "day": "VARCHAR",
    "detail": "VARCHAR",
    "skipped_reasons": "JSON",
    "redacted": "BOOLEAN",
    "redactions": "JSON",
}
_FIELDS = ", ".join(f'"{name}"' for name in _COLUMNS)


class ActivityAnalyticsUnavailable(RuntimeError):
    """DuckDB is missing or the JSONL view could not be created."""


def available() -> bool:
    try:
        import duckdb  # noqa: F401
    except ImportError:
        return False
    return True


class ActivityAnalytics:
    """Read-only analytics on top of an activity JSONL directory.

    One connection per instance. The view is created lazily on first query and
    picks up new files through the glob, so the writer never needs a lock.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._connection: Any = None
        self._view_ready = False
        self._unavailable: str | None = None

    @staticmethod
    def version() -> str | None:
        try:
            import duckdb
        except ImportError:
            return None
        return duckdb.__version__

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
                self._view_ready = False

    def _files(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob("*.jsonl"))

    def _connect(self) -> Any:
        with self._lock:
            if self._connection is not None:
                return self._connection
            if self._unavailable is not None:
                raise ActivityAnalyticsUnavailable(self._unavailable)
            try:
                import duckdb

                self._connection = duckdb.connect(database=":memory:")
            except Exception as exc:  # pragma: no cover - platform specific
                self._unavailable = f"duckdb unavailable: {exc}"
                _LOG.debug("duckdb connect failed", exc_info=True)
                raise ActivityAnalyticsUnavailable(self._unavailable) from exc
            return self._connection

    def _view(self) -> Any:
        connection = self._connect()
        with self._lock:
            if self._view_ready:
                return connection
            if not self._files():
                raise ActivityAnalyticsUnavailable("no activity JSONL files")
            pattern = str(self.directory.resolve() / "*.jsonl").replace("'", "''")
            columns = repr(_COLUMNS)
            sql = (
                f"CREATE OR REPLACE VIEW {_VIEW} AS "
                "SELECT *, row_number() OVER () AS seq, "
                "regexp_extract(filename, '([0-9]{4}-[0-9]{2}-[0-9]{2})[.]jsonl$', 1) "
                f"AS event_day FROM read_json('{pattern}', "
                "format = 'newline_delimited', columns = " + columns + ", "
                "filename = true, auto_detect = false)"
            )
            try:
                # nosemgrep
                connection.execute(sql)
            except Exception as exc:
                self._unavailable = f"cannot read activity JSONL: {exc}"
                _LOG.debug("duckdb view failed", exc_info=True)
                raise ActivityAnalyticsUnavailable(self._unavailable) from exc
            self._view_ready = True
            return connection

    def _rows(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        connection = self._view()
        with self._lock:
            cursor = connection.execute(sql, list(params))
            names = [item[0] for item in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    @staticmethod
    def _event(row: Mapping[str, Any]) -> dict[str, Any]:
        event: dict[str, Any] = {}
        for key, value in row.items():
            if key in {"event_day", "seq", "filename"} or value is None:
                continue
            if key in {"skipped_reasons", "redactions"}:
                try:
                    event[key] = json.loads(value) if isinstance(value, str) else value
                except (TypeError, json.JSONDecodeError):
                    continue
            else:
                event[key] = value
        return event

    def read_day(self, day: date) -> list[dict[str, Any]]:
        """Same row shape as `ActivityLog.read_day`, but sourced through DuckDB."""
        if not self._files():
            return []
        rows = self._rows(
            f"SELECT {_FIELDS} FROM {_VIEW} WHERE event_day = ? ORDER BY seq",
            [day.isoformat()],
        )
        return [self._event(row) for row in rows]

    def trend(
        self,
        days: int = 7,
        *,
        end: date | None = None,
        tool: str = "all",
    ) -> dict[str, Any]:
        """Per-day totals for a calendar window, newest day last."""
        if not 1 <= int(days) <= 90:
            raise ValueError("days must be between 1 and 90")
        last = end or datetime.now().astimezone().date()
        first = last - timedelta(days=int(days) - 1)
        join_filter = " AND tool = ?" if tool and tool != "all" else ""
        params: list[Any] = [first.isoformat(), last.isoformat()]
        if tool and tool != "all":
            params.append(tool)
        rows = self._rows(
            "WITH calendar AS ("
            "  SELECT CAST(d AS DATE)::VARCHAR AS day "
            "  FROM generate_series(CAST(? AS DATE), CAST(? AS DATE), INTERVAL 1 DAY) t(d)"
            ") "
            f"SELECT calendar.day AS day, count({_VIEW}.event_day) AS total, "
            f"count(*) FILTER (WHERE {_VIEW}.ok IS TRUE) AS ok, "
            f"count(*) FILTER (WHERE {_VIEW}.event_day IS NOT NULL "
            f"AND {_VIEW}.ok IS NOT TRUE) AS failed "
            f"FROM calendar LEFT JOIN {_VIEW} ON {_VIEW}.event_day = calendar.day{join_filter} "
            "GROUP BY calendar.day ORDER BY calendar.day",
            params,
        )
        return {
            "engine": "duckdb",
            "days": int(days),
            "from": first.isoformat(),
            "to": last.isoformat(),
            "data": [dict(row) for row in rows],
        }

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """Ad-hoc read-only SQL against the `activity_events` view."""
        statement = sql.strip()
        head = statement.split(None, 1)[0].upper() if statement else ""
        if head not in {"SELECT", "WITH"} or ";" in statement.rstrip(";"):
            raise ValueError("only a single SELECT or WITH statement is allowed")
        return self._rows(statement, params)
