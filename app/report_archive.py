"""Rolling append-only archives for periodic reports.

Instead of one file per pass, each pass appends one JSON record to the current
rolling ``.jsonl`` file. A new file is started when the roll policy triggers:
age in days for daily tasks, record count or byte size for high-frequency ones.
Nothing is ever deleted here, so the full history is kept while the file count
stays small. ``latest.json`` remains the caller's fast current copy.

Records carry an ``_archive`` block with a stable ``id`` (the pass stamp) so a
caller can still select one historical report by name. Legacy one-file-per-pass
archives can be folded in with ``migrate_legacy``.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt

_LOCK = threading.Lock()
_STAMP = "%Y%m%dT%H%M%SZ"


def _stamp_now() -> str:
    return datetime.now(UTC).strftime(_STAMP)


def _rolling_files(directory: Path, prefix: str) -> list[Path]:
    """Rolling files, oldest first.

    Names are ``<prefix>-<stamp>-<NN>.jsonl`` with a zero-padded sequence, so a
    plain name sort is chronological even when several rolls share one second.
    """
    try:
        paths = [p for p in directory.glob(f"{prefix}-*.jsonl") if p.is_file()]
    except OSError:
        return []
    return sorted(paths, key=lambda p: p.name)


def _next_file(directory: Path, prefix: str) -> Path:
    """A fresh rolling file name: current stamp plus the next sequence number."""
    stamp = _stamp_now()
    seq = 1
    for path in _rolling_files(directory, prefix):
        stem = path.name[len(prefix) + 1 : -len(".jsonl")]
        parts = stem.rsplit("-", 1)
        if parts[0] == stamp and len(parts) == 2 and parts[1].isdigit():
            seq = max(seq, int(parts[1]) + 1)
    return directory / f"{prefix}-{stamp}-{seq:02d}.jsonl"


def _opened_stamp(path: Path, prefix: str) -> datetime | None:
    stem = path.name[len(prefix) + 1 : -len(".jsonl")]
    try:
        return datetime.strptime(stem.rsplit("-", 1)[0], _STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def _line_count(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8") as stream:
            return sum(1 for _ in stream)
    except OSError:
        return 0


def _should_roll(
    path: Path,
    prefix: str,
    *,
    max_age_days: float | None,
    max_records: int | None,
    max_bytes: int | None,
) -> bool:
    if max_age_days is not None:
        opened = _opened_stamp(path, prefix)
        if opened is not None:
            age_days = (datetime.now(UTC) - opened).total_seconds() / 86400.0
            if age_days >= max_age_days:
                return True
    if max_records is not None and _line_count(path) >= max_records:
        return True
    if max_bytes is not None:
        try:
            if path.stat().st_size >= max_bytes:
                return True
        except OSError:
            return True
    return False


def _unique_id(directory: Path, prefix: str, base: str) -> str:
    """A record id not already present in the newest rolling file."""
    files = _rolling_files(directory, prefix)
    if not files:
        return base
    taken = {rec.get("_archive", {}).get("id") for rec in _read_file(files[-1])}
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


def _read_file(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return records
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            body = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(body, dict):
            records.append(body)
    return records


def append(
    directory: Path,
    prefix: str,
    body: dict[str, Any],
    *,
    max_age_days: float | None = None,
    max_records: int | None = None,
    max_bytes: int | None = None,
    record_id: str | None = None,
) -> str | None:
    """Append one report record to the rolling archive; return its id.

    Rolls to a new file when any supplied policy limit is reached. ``record_id``
    lets a migration preserve the original pass stamp. Returns None on a write
    failure (the caller keeps its own latest copy regardless).
    """
    try:
        with _LOCK:
            directory.mkdir(parents=True, exist_ok=True)
            files = _rolling_files(directory, prefix)
            current = files[-1] if files else None
            if current is None or _should_roll(
                current,
                prefix,
                max_age_days=max_age_days,
                max_records=max_records,
                max_bytes=max_bytes,
            ):
                current = _next_file(directory, prefix)
            base = record_id or _stamp_now()
            rid = _unique_id(directory, prefix, base)
            record = dict(body)
            record["_archive"] = {
                "id": rid,
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            with current.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            return rid
    except OSError:
        rt.logger.warning("report archive append failed dir=%s", directory, exc_info=True)
        return None


def records(directory: Path, prefix: str) -> list[dict[str, Any]]:
    """Every archived record, newest first."""
    chronological: list[dict[str, Any]] = []
    for path in _rolling_files(directory, prefix):
        chronological.extend(_read_file(path))
    chronological.reverse()
    return chronological


def get(directory: Path, prefix: str, record_id: str) -> dict[str, Any] | None:
    """One record by its archive id, or None."""
    wanted = (record_id or "").strip()
    if not wanted:
        return None
    for record in records(directory, prefix):
        if str(record.get("_archive", {}).get("id") or "") == wanted:
            return record
    return None


def report_list(directory: Path, prefix: str) -> list[dict[str, Any]]:
    """Lightweight newest-first index for a report picker: id plus ran_at."""
    rows: list[dict[str, Any]] = []
    for record in records(directory, prefix):
        archive = record.get("_archive", {})
        meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
        rows.append(
            {
                "name": str(archive.get("id") or ""),
                "ran_at": meta.get("ran_at") or archive.get("at"),
            }
        )
    return rows


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def read_report(directory: Path, prefix: str, name: str | None) -> dict[str, Any]:
    """Read the current report or one archived report by its id.

    ``None`` / ``""`` / ``"latest.json"`` read the live latest copy; any other
    name selects an archived record. The ``_archive`` block is stripped so the
    result matches the shape callers used to get from a per-pass file.
    """
    wanted = (name or "").strip()
    if not wanted or wanted == "latest.json":
        return _read_json_file(directory / "latest.json")
    record = get(directory, prefix, wanted)
    if record is None:
        # Older dashboard links carried the legacy per-pass filename.
        legacy = wanted
        if legacy.startswith(f"{prefix}-"):
            legacy = legacy[len(prefix) + 1 :]
        for suffix in (".json", ".md"):
            if legacy.endswith(suffix):
                legacy = legacy[: -len(suffix)]
                break
        record = get(directory, prefix, legacy)
    if record is None:
        return {}
    body = dict(record)
    body.pop("_archive", None)
    return body


def report_rows(directory: Path, prefix: str, items_key: str) -> list[dict[str, Any]]:
    """Report-picker rows: the live latest copy first, then archived records.

    Mirrors the old per-file ``reports()`` shape (name / ran_at / item count /
    latest) so dashboards keep working while storage moves to rolling files.
    """
    rows: list[dict[str, Any]] = []
    latest = _read_json_file(directory / "latest.json")
    if latest:
        meta = latest.get("meta") if isinstance(latest.get("meta"), dict) else {}
        items = latest.get(items_key)
        rows.append(
            {
                "name": "latest.json",
                "ran_at": meta.get("ran_at"),
                items_key: len(items) if isinstance(items, list) else 0,
                "latest": True,
            }
        )
    for record in records(directory, prefix):
        archive = record.get("_archive", {})
        meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
        items = record.get(items_key)
        rows.append(
            {
                "name": str(archive.get("id") or ""),
                "ran_at": meta.get("ran_at") or archive.get("at"),
                items_key: len(items) if isinstance(items, list) else 0,
                "latest": False,
            }
        )
    return rows


def migrate_legacy(
    directory: Path,
    prefix: str,
    *,
    max_age_days: float | None = None,
    max_records: int | None = None,
    max_bytes: int | None = None,
    remove: bool = True,
) -> int:
    """Fold legacy one-file-per-pass ``<prefix>-*.json`` into the rolling archive.

    Oldest first, preserving each pass stamp as the record id. A source file is
    removed only after its record is safely appended. ``latest.json`` is left
    untouched. Returns the number of files folded.
    """
    try:
        legacy = sorted(
            p
            for p in directory.glob(f"{prefix}-*.json")
            if p.is_file() and p.name not in {"latest.json", f"{prefix}-latest.json"}
        )
    except OSError:
        return 0
    folded = 0
    for path in legacy:
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(body, dict):
            continue
        stamp = path.name[len(prefix) + 1 : -len(".json")]
        rid = append(
            directory,
            prefix,
            body,
            max_age_days=max_age_days,
            max_records=max_records,
            max_bytes=max_bytes,
            record_id=stamp,
        )
        if rid is None:
            continue
        folded += 1
        if remove:
            try:
                path.unlink()
            except OSError:
                rt.logger.warning("legacy report removal failed %s", path, exc_info=True)
    return folded
