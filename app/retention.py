"""Scope and category retention. Preview lists; apply only hides.

A rule matches a point when every non-blank field equals the payload. The
most specific rule wins. Equal specificity keeps the lower id. Protected and
core points are never selected. Apply writes `invalid_at` for TTL and orphan
hits and does not delete the point. Already-expired points are listed so an
operator can see them; the existing purge job is what deletes those.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import audit_log, policy, scope_field

logger = logging.getLogger("ai-memory-mcp")

_EXAMINE_CAP = 5000
_RETURN_CAP = 100
_APPLY_CAP = 50
_EXCERPT = 160
_REASONS = ("ttl", "orphan", "expired")
# Where the next scheduled or manual apply resumes. Preview always starts over.
_APPLY_OFFSET: Any = None


def age_days(payload: dict[str, Any], now: datetime) -> float | None:
    """Days since `updated_at`, else `created_at`. Missing stamps have no age."""
    stamp = policy.parse_ts(payload.get("updated_at")) or policy.parse_ts(payload.get("created_at"))
    if stamp is None:
        return None
    return max(0.0, (now - stamp).total_seconds() / 86400.0)


def is_orphan(payload: dict[str, Any]) -> bool:
    """A fact with no episode and no provenance ref. Documents are not orphans."""
    if str(payload.get("source") or "") == "document":
        return False
    if policy.is_summary_layer(payload) or policy.is_core(payload):
        return False
    category = str(payload.get("category") or "").strip().lower()
    kind = str(payload.get("kind") or "").strip().lower()
    source = str(payload.get("source") or "")
    fact = (
        category == "fact" or kind == policy.FACT_LAYER_KIND or source == policy.FACT_LAYER_SOURCE
    )
    if not fact:
        return False
    if str(payload.get("episode_id") or "").strip():
        return False
    if str(payload.get("provenance_ref") or "").strip():
        return False
    episodes = payload.get("episode_ids")
    if isinstance(episodes, list) and any(str(item).strip() for item in episodes):
        return False
    return True


def matching_rule(payload: dict[str, Any], rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Most specific rule. Specificity is how many of project, user, category are set."""
    project = str(payload.get("project") or "")
    user_id = scope_field.payload_scope(payload, default="")
    category = str(payload.get("category") or "").strip().lower()
    best: dict[str, Any] | None = None
    best_score = -1
    for rule in rules:
        if rule["project"] and rule["project"] != project:
            continue
        if rule["scope_id"] and rule["scope_id"] != user_id:
            continue
        if rule["category"] and rule["category"] != category:
            continue
        score = sum(1 for key in ("project", "scope_id", "category") if rule[key])
        tighter = score == best_score and best is not None and rule["id"] < best["id"]
        if score > best_score or tighter:
            best = rule
            best_score = score
    return best


def classify(
    payload: dict[str, Any],
    rules: list[dict[str, Any]],
    orphan_days: int,
    now: datetime,
) -> dict[str, Any] | None:
    """One decision, or None when the point stays.

    `action` is `invalidate` when apply should write `invalid_at`, and `listed`
    when the row is only reported. Expired rows are `listed`.
    """
    if policy.is_protected(payload) or policy.is_core(payload):
        return None
    hidden = policy.is_hidden(payload, now=now)
    if policy.is_expired(payload, now=now):
        return {
            "reason": "expired",
            "action": "listed",
            "rule_id": None,
            "age_days": age_days(payload, now),
        }
    if hidden:
        return None
    age = age_days(payload, now)
    rule = matching_rule(payload, rules)
    if rule is not None and age is not None and age >= rule["ttl_days"]:
        return {"reason": "ttl", "action": "invalidate", "rule_id": rule["id"], "age_days": age}
    if orphan_days > 0 and is_orphan(payload) and age is not None and age >= orphan_days:
        return {"reason": "orphan", "action": "invalidate", "rule_id": None, "age_days": age}
    return None


def settings_view(path: Path) -> dict[str, Any]:
    """The singleton settings, inserting the defaults on first read."""
    row = _settings_row(path, insert=True)
    return row or _default_settings()


def save_settings(
    path: Path,
    *,
    enabled: bool,
    interval_hours: int,
    orphan_days: int,
) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        return {"ok": False, "error": "enabled must be true or false"}
    if isinstance(interval_hours, bool) or not isinstance(interval_hours, int):
        return {"ok": False, "error": "interval_hours must be an integer between 1 and 168"}
    if interval_hours < 1 or interval_hours > 168:
        return {"ok": False, "error": "interval_hours must be an integer between 1 and 168"}
    if isinstance(orphan_days, bool) or not isinstance(orphan_days, int):
        return {"ok": False, "error": "orphan_days must be an integer between 0 and 3650"}
    if orphan_days < 0 or orphan_days > 3650:
        return {"ok": False, "error": "orphan_days must be an integer between 0 and 3650"}
    stamp = audit_log.stamp(datetime.now(UTC))
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO retention_setting (
                    id, enabled, interval_hours, orphan_days, last_run, updated_at
                ) VALUES (1, ?, ?, ?, '', ?)
                ON CONFLICT(id) DO UPDATE SET
                    enabled = excluded.enabled,
                    interval_hours = excluded.interval_hours,
                    orphan_days = excluded.orphan_days,
                    updated_at = excluded.updated_at
                """,
                (1 if enabled else 0, interval_hours, orphan_days, stamp),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention settings write failed", exc_info=True)
        return {"ok": False, "error": "retention settings were not saved"}
    view = settings_view(path)
    view["ok"] = True
    return view


def list_rules(path: Path) -> list[dict[str, Any]]:
    try:
        connection = audit_log.connect(path)
        try:
            rows = connection.execute(
                """
                SELECT id, created_at, updated_at, project, scope_id, category, ttl_days
                FROM retention_rule
                ORDER BY id
                """
            ).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention rule list failed", exc_info=True)
        return []
    return [_rule_row(row) for row in rows]


def upsert_rule(
    path: Path,
    *,
    project: str,
    user_id: str,
    category: str,
    ttl_days: int,
) -> dict[str, Any]:
    cleaned, error = _clean_rule(project, user_id, category, ttl_days)
    if error or cleaned is None:
        return {"ok": False, "error": error or "rule is invalid"}
    stamp = audit_log.stamp(datetime.now(UTC))
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO retention_rule (
                    created_at, updated_at, project, scope_id, category, ttl_days
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project, scope_id, category) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    ttl_days = excluded.ttl_days
                """,
                (
                    stamp,
                    stamp,
                    cleaned["project"],
                    cleaned["scope_id"],
                    cleaned["category"],
                    cleaned["ttl_days"],
                ),
            )
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention rule write failed", exc_info=True)
        return {"ok": False, "error": "retention rule was not saved"}
    return {"ok": True, "rules": list_rules(path)}


def delete_rule(path: Path, rule_id: int) -> dict[str, Any]:
    if isinstance(rule_id, bool) or not isinstance(rule_id, int) or rule_id <= 0:
        return {"ok": False, "error": "id must be an integer"}
    try:
        connection = audit_log.connect(path)
        try:
            cursor = connection.execute("DELETE FROM retention_rule WHERE id = ?", (rule_id,))
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention rule delete failed", exc_info=True)
        return {"ok": False, "error": "retention rule was not deleted"}
    if cursor.rowcount != 1:
        return {"ok": False, "error": "rule was not found"}
    return {"ok": True, "rules": list_rules(path)}


def preview(path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Dry run. Nothing is written, including `last_run`."""
    return _pass(path, dry_run=True, now=now or datetime.now(UTC))


def apply(path: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Hide TTL and orphan hits. Expired rows stay listed only."""
    return _pass(path, dry_run=False, now=now or datetime.now(UTC))


def maybe_apply() -> bool:
    """Run one apply when the saved settings say it is due. Failures stay quiet.

    A missing settings row means the feature is off, so the maintenance loop
    does not create one.
    """
    path = rt.BACKUP_HISTORY_DB
    row = _settings_row(path, insert=False)
    if row is None or not row["enabled"]:
        return False
    if _APPLY_OFFSET is None:
        last = policy.parse_ts(row["last_run"])
        if last is not None:
            elapsed = (datetime.now(UTC) - last).total_seconds()
            if elapsed < row["interval_hours"] * 3600:
                return False
    result = apply(path)
    return bool(result.get("ok") and result.get("invalidated"))


def _pass(path: Path, *, dry_run: bool, now: datetime) -> dict[str, Any]:
    global _APPLY_OFFSET
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "retention requires Qdrant"}
    rules = list_rules(path)
    settings = _settings_row(path, insert=False) or _default_settings()
    shown_hits: list[dict[str, Any]] = []
    shown_listed: list[dict[str, Any]] = []
    counts = {reason: 0 for reason in _REASONS}
    examined = 0
    invalidated = 0
    failed = 0
    truncated = False
    pending_writes: list[tuple[str, str]] = []
    offset: Any = None if dry_run else _APPLY_OFFSET
    page_start: Any = offset
    while True:
        if examined >= _EXAMINE_CAP:
            truncated = True
            break
        try:
            points, following = rt.QDRANT_CLIENT.scroll(
                collection_name=rt.COLLECTION,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            logger.warning("retention scroll failed", exc_info=True)
            return {"ok": False, "error": "retention scan failed"}
        if not points:
            offset = None
            break
        page_start = offset
        stop = False
        for point in points:
            examined += 1
            payload = dict(point.payload or {})
            decision = classify(payload, rules, int(settings["orphan_days"]), now)
            if decision is not None:
                counts[decision["reason"]] += 1
                row = _candidate(str(point.id), payload, decision)
                if decision["action"] == "invalidate":
                    if len(shown_hits) < _RETURN_CAP:
                        shown_hits.append(row)
                    if not dry_run and len(pending_writes) < _APPLY_CAP:
                        pending_writes.append((str(point.id), decision["reason"]))
                elif len(shown_listed) < _RETURN_CAP:
                    shown_listed.append(row)
            hit_cap = _RETURN_CAP if dry_run else _APPLY_CAP
            hits_full = len(shown_hits) >= hit_cap and (
                dry_run or len(pending_writes) >= _APPLY_CAP
            )
            if hits_full or examined >= _EXAMINE_CAP:
                stop = True
                truncated = True
                break
        if stop:
            offset = page_start
            break
        if following is None:
            offset = None
            break
        offset = following
    if not dry_run:
        _APPLY_OFFSET = offset
    busy = False
    if not dry_run and pending_writes:
        invalidated, failed, busy = _invalidate(pending_writes, now)
    if not dry_run and failed == 0 and not busy and not truncated:
        _touch_last_run(path, now)
    payload: dict[str, Any] = {
        "ok": failed == 0 and not busy,
        "dry_run": dry_run,
        "examined": examined,
        "truncated": truncated,
        "counts": counts,
        "invalidated": 0 if dry_run else invalidated,
        "failed": failed,
        "candidates": (shown_hits + shown_listed)[:_RETURN_CAP],
    }
    if busy:
        payload["error"] = "memory store is busy, retry shortly"
    return payload


def _invalidate(pairs: list[tuple[str, str]], now: datetime) -> tuple[int, int, bool]:
    if rt.QDRANT_CLIENT is None or not pairs:
        return 0, 0, False
    acquired = rt._acquire_write_lock("retention")
    if not acquired:
        return 0, 0, True
    stamp = now.astimezone(UTC).isoformat()
    done = 0
    failed = 0
    try:
        for point_id, reason in pairs:
            try:
                rt.QDRANT_CLIENT.set_payload(
                    collection_name=rt.COLLECTION,
                    payload={
                        "invalid_at": stamp,
                        "valid_to": stamp,
                        "retention_reason": reason,
                    },
                    points=[point_id],
                    wait=True,
                )
                rt.HYBRID_CACHE.remove(point_id)
                done += 1
            except Exception:
                logger.debug("retention hide failed for %s", point_id, exc_info=True)
                failed += 1
    finally:
        rt.WRITE_LOCK.release()
    if done:
        rt._invalidate_brief_cache()
    return done, failed, False


def _candidate(point_id: str, payload: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    age = decision.get("age_days")
    return {
        "id": point_id,
        "excerpt": _excerpt(payload),
        "project": str(payload.get("project") or ""),
        "scope_id": scope_field.payload_scope(payload, default=""),
        "category": str(payload.get("category") or ""),
        "reason": decision["reason"],
        "action": decision["action"],
        "rule_id": decision.get("rule_id"),
        "age_days": None if age is None else round(float(age), 2),
    }


def _excerpt(payload: dict[str, Any]) -> str:
    from app.review_triage import text_of

    text = " ".join(text_of(payload).split())
    if len(text) <= _EXCERPT:
        return text
    return text[: _EXCERPT - 1] + "…"


def _clean_rule(
    project: str, user_id: str, category: str, ttl_days: int
) -> tuple[dict[str, Any] | None, str | None]:
    names_ok = isinstance(project, str) and isinstance(user_id, str) and isinstance(category, str)
    if not names_ok:
        return None, "project, scope_id, and category must be strings"
    days_ok = isinstance(ttl_days, int) and not isinstance(ttl_days, bool)
    if not days_ok or ttl_days < 1 or ttl_days > 3650:
        return None, "ttl_days must be an integer between 1 and 3650"
    label = category.strip().lower()
    if label and label not in policy.CATEGORIES:
        allowed = ", ".join(sorted(policy.CATEGORIES))
        return None, f"category must be empty or one of: {allowed}"
    return {
        "project": project.strip()[:256],
        "scope_id": user_id.strip()[:256],
        "category": label,
        "ttl_days": ttl_days,
    }, None


def _default_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "interval_hours": 24,
        "orphan_days": 0,
        "last_run": "",
    }


def _settings_row(path: Path, *, insert: bool) -> dict[str, Any] | None:
    try:
        connection = audit_log.connect(path)
        try:
            row = connection.execute(
                """
                SELECT enabled, interval_hours, orphan_days, last_run
                FROM retention_setting WHERE id = 1
                """
            ).fetchone()
            if row is None and insert:
                stamp = audit_log.stamp(datetime.now(UTC))
                connection.execute(
                    """
                    INSERT INTO retention_setting (
                        id, enabled, interval_hours, orphan_days, last_run, updated_at
                    ) VALUES (1, 0, 24, 0, '', ?)
                    """,
                    (stamp,),
                )
                row = connection.execute(
                    """
                    SELECT enabled, interval_hours, orphan_days, last_run
                    FROM retention_setting WHERE id = 1
                    """
                ).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention settings read failed", exc_info=True)
        return None
    if row is None:
        return None
    return {
        "enabled": bool(row["enabled"]),
        "interval_hours": int(row["interval_hours"]),
        "orphan_days": int(row["orphan_days"]),
        "last_run": str(row["last_run"] or ""),
    }


def _touch_last_run(path: Path, now: datetime) -> None:
    stamp = audit_log.stamp(now)
    try:
        connection = audit_log.connect(path)
        try:
            connection.execute(
                """
                UPDATE retention_setting
                SET last_run = ?, updated_at = ?
                WHERE id = 1
                """,
                (stamp, stamp),
            )
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        logger.warning("retention last_run write failed", exc_info=True)


def _rule_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "project": str(row["project"] or ""),
        "scope_id": str(row["scope_id"] or ""),
        "category": str(row["category"] or ""),
        "ttl_days": int(row["ttl_days"]),
    }
