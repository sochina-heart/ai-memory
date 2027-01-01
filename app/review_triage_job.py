"""Run one triage pass over the review queue.

The CLI (`scripts/triage_review_queue.py`) and the background loop both call
`run`; neither owns the rules. Rules live in `app/review_triage.py`, decisions go
through `app/review_api.decide` so a scheduled accept means exactly what a
dashboard accept means: one `memory_feedback(useful)` plus a status write.

Reports land in `data/triage/triage-<stamp>.json|md`. Nothing here mutates a
memory's text or deletes a point.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import policy, report_archive, review_api
from app import review_triage as triage

_BATCH = 512
_TEXT_CHARS = 200
# Triage runs every couple of hours, so roll the archive by size, not by days:
# a 100-day file would be hundreds of MB. ~20 MB keeps each file readable.
_ARCHIVE_MAX_BYTES = 20 * 1024 * 1024
# Order matters: junk leaves the queue before anything is accepted.
APPLY_ORDER = ("reject", "accept", "suggest")
# Tools whose accept is safe without reading the text, so a `suggest` row from
# them may be auto-accepted regardless of confidence: absorb is the user's own
# hook extraction; pii accept only marks the memory private; fact_audit accept
# only flags a suspect. Everything else needs provenance_confidence to clear the
# TRIAGE_SUGGEST_CONFIDENCE bar before it is accepted automatically.
_AUTO_ACCEPT_TOOLS = frozenset({"absorb", "pii", "fact_audit"})


def _confidence(payload: Mapping[str, Any]) -> float | None:
    raw = payload.get("provenance_confidence")
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _suggest_auto_ok(row: Mapping[str, Any], threshold: float) -> bool:
    """Whether one `suggest` row may be accepted without a person."""
    if row.get("core") or row.get("protected") or row.get("private"):
        return False
    if str(row.get("tool") or "") in _AUTO_ACCEPT_TOOLS:
        return True
    confidence = row.get("confidence")
    return confidence is not None and float(confidence) >= threshold


def _llm_auto_ok(row: Mapping[str, Any], threshold: float) -> bool:
    """LLM-reviewed accept/reject/suggest needs the same confidence bar."""
    if row.get("confidence_source") != "llm":
        return True
    if row.get("core") or row.get("protected") or row.get("private"):
        return False
    confidence = row.get("confidence")
    return confidence is not None and float(confidence) >= threshold


def report_dir() -> Path:
    """Reports sit next to the queue database unless a caller says otherwise."""
    return rt.BACKUP_HISTORY_DB.parent / "triage"


def pending_rows(database: Path) -> list[sqlite3.Row]:
    """Pending rows, oldest first. Read-only: a write lock is never taken."""
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return list(
            connection.execute(
                """
                SELECT id, tool, memory_id, scope_id, project, enters_search, created_at
                FROM review_item
                WHERE status = 'pending'
                ORDER BY updated_at
                """
            )
        )
    finally:
        connection.close()


def visible_corpus(
    user_ids: Sequence[str], exclude: Collection[str] = frozenset()
) -> dict[str, Any]:
    """Digests, tokens, and an inverted token index of searchable memories.

    Staged, hidden, and core points are skipped: duplicating something nobody can
    retrieve is not redundant, so those must not produce a duplicate verdict.
    `exclude` carries the pending ids: a row whose staging was cleared is
    searchable and would otherwise be flagged as a duplicate of itself.
    """
    corpus: dict[str, Any] = {"digest": {}, "tokens": {}, "index": {}, "count": 0}
    if rt.QDRANT_CLIENT is None or not user_ids:
        return corpus
    skip = set(exclude)
    offset: Any = None
    while True:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            scroll_filter=rt.models.Filter(must=[rt._user_filter(list(user_ids))]),
            limit=_BATCH,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            point_id = str(point.id)
            if point_id in skip:
                continue
            if policy.is_staged(payload) or policy.is_hidden(payload):
                continue
            text = triage.text_of(payload)
            if not text:
                continue
            corpus["digest"].setdefault(policy.text_digest(text), point_id)
            corpus["tokens"][point_id] = triage.tokens(text)
            for token in corpus["tokens"][point_id]:
                corpus["index"].setdefault(token, []).append(point_id)
            corpus["count"] += 1
        if offset is None:
            return corpus


def best_match(
    tokens: frozenset[str], corpus: dict[str, Any], *, self_id: str = ""
) -> tuple[str, float]:
    """Highest Jaccard among corpus points sharing at least two tokens."""
    seen: dict[str, int] = {}
    for token in tokens:
        for point_id in corpus["index"].get(token, ()):
            if point_id == self_id:
                continue
            seen[point_id] = seen.get(point_id, 0) + 1
    best_id, best_score = "", 0.0
    for point_id, shared in seen.items():
        if shared < 2:
            continue
        score = triage.jaccard(tokens, corpus["tokens"][point_id])
        if score > best_score:
            best_id, best_score = point_id, score
    return best_id, best_score


def evaluate(rows: Iterable[sqlite3.Row]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Judge every pending row and return the records plus corpus stats."""
    row_list = list(rows)
    ids = [str(row["memory_id"]) for row in row_list]
    points = rt._load_points(ids)
    user_ids = sorted({str(row["scope_id"] or "global") for row in row_list}) or ["global"]
    corpus = visible_corpus(user_ids, exclude=frozenset(ids))

    pending_digest: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    for row in row_list:
        memory_id = str(row["memory_id"])
        point = points.get(memory_id)
        payload = (point.payload or {}) if point is not None else {}
        text = triage.text_of(payload)
        missing = point is None
        hidden = (not missing) and policy.is_hidden(payload)

        duplicate_of, duplicate_kind, score = "", "", 0.0
        if not missing:
            digest = policy.text_digest(text) if text else ""
            if digest and digest in pending_digest:
                duplicate_of, duplicate_kind, score = pending_digest[digest], "queue", 1.0
            elif digest and digest in corpus["digest"]:
                duplicate_of, duplicate_kind, score = corpus["digest"][digest], "exact", 1.0
            elif text:
                body = triage.tokens(text)
                match_id, match_score = best_match(body, corpus, self_id=memory_id)
                if match_id:
                    duplicate_of, duplicate_kind, score = match_id, "near", match_score
            if digest:
                pending_digest.setdefault(digest, memory_id)

        verdict = triage.judge(
            tool=str(row["tool"] or ""),
            payload=payload,
            text=text,
            missing=missing,
            hidden=hidden,
            duplicate_of=duplicate_of,
            duplicate_kind=duplicate_kind,
            duplicate_score=score,
        )
        records.append(
            {
                "memory_id": memory_id,
                "tool": str(row["tool"] or ""),
                "project": str(row["project"] or ""),
                "category": str(payload.get("category") or ""),
                "enters_search": bool(row["enters_search"]),
                "created_at": str(row["created_at"] or ""),
                "characters": len(text),
                "bucket": verdict.bucket,
                "reason": verdict.reason,
                "duplicate_of": verdict.duplicate_of,
                "score": round(verdict.score, 4),
                "confidence": _confidence(payload),
                "confidence_source": "provenance" if _confidence(payload) is not None else "",
                "rule_bucket": verdict.bucket,
                "rule_reason": verdict.reason,
                "core": policy.is_core(payload),
                "protected": policy.is_protected(payload),
                "private": policy.is_private(payload),
                "text": " ".join(text.split())[:_TEXT_CHARS],
            }
        )
    return records, {"points": corpus["count"], "users": user_ids}


def markdown(records: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    """Report: counts first, then one section per bucket."""
    counts = triage.tally([triage.Verdict(r["bucket"], r["reason"]) for r in records])
    lines = [
        "# 审核队列自动分类",
        "",
        f"- 生成时间：{datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- 待审行：{len(records)}",
        f"- 可见语料：{meta['points']} 条（用户 {', '.join(meta['users'])}）",
        "- 计数：" + "，".join(f"{bucket} {counts.get(bucket, 0)}" for bucket in triage.BUCKETS),
        "",
    ]
    order = {triage.ACCEPT: 0, triage.REJECT: 1, triage.SUGGEST: 2, triage.HOLD: 3}
    for bucket in sorted(triage.BUCKETS, key=lambda name: order[name]):
        rows = [r for r in records if r["bucket"] == bucket]
        lines.append(f"## {bucket}（{len(rows)}）")
        lines.append("")
        if not rows:
            lines.append("_无_")
            lines.append("")
            continue
        lines.append("| 项目 | 原因 | 置信度 | 来源 | 重复于 | 分 | 正文 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for row in rows:
            text = row["text"].replace("|", "\\|")
            confidence = row.get("confidence")
            source = row.get("confidence_source") or ""
            shown = confidence if confidence is not None else ""
            lines.append(
                f"| {row['project']} | {row['reason']} | {shown} "
                f"| {source} | {row['duplicate_of'][:8]} | {row['score']} | {text} |"
            )
        lines.append("")
    return "\n".join(lines)


def apply(records: list[dict[str, Any]], buckets: Sequence[str], limit: int = 0) -> dict[str, int]:
    """Feed the chosen buckets through the dashboard path, so semantics match.

    `limit` caps each bucket separately: accepting summaries never competes with
    accepting suggestions for the same budget.
    """
    outcomes = {"accepted": 0, "rejected": 0, "failed": 0}
    wanted = {"reject": "reject", "accept": "accept", "suggest": "accept"}
    threshold = float(getattr(rt, "TRIAGE_SUGGEST_CONFIDENCE", 0.6))
    for bucket in APPLY_ORDER:
        if bucket not in buckets:
            continue
        rows = [item for item in records if item["bucket"] == bucket]
        rows = [item for item in rows if _llm_auto_ok(item, threshold)]
        if bucket == "suggest":
            # Accepting a novel fact clears staging into ranked search, so only
            # safe-tool or high-confidence rows go through without a person.
            rows = [item for item in rows if _suggest_auto_ok(item, threshold)]
        if limit:
            rows = rows[:limit]
        for row in rows:
            code, body = review_api.decide(
                {"memory_id": row["memory_id"], "decision": wanted[bucket]}
            )
            if code == 200 and body.get("ok"):
                outcomes["accepted" if wanted[bucket] == "accept" else "rejected"] += 1
                if row.get("confidence_source") == "llm":
                    try:
                        from app import memory_audit

                        memory_audit.remember(
                            "triage_llm_accepted"
                            if wanted[bucket] == "accept"
                            else "triage_llm_rejected",
                            [str(row["memory_id"])],
                            tool="triage",
                        )
                    except Exception:
                        rt.logger.warning("triage llm audit failed", exc_info=True)
            else:
                outcomes["failed"] += 1
                rt.logger.warning(
                    "triage decide failed id=%s bucket=%s error=%s",
                    row["memory_id"],
                    bucket,
                    body.get("error"),
                )
    return outcomes


def run(
    *,
    buckets: Sequence[str] = ("reject", "accept"),
    limit: int = 0,
    dry_run: bool = True,
    directory: Path | None = None,
) -> dict[str, Any]:
    """One pass: judge, write a report, optionally decide the chosen buckets."""
    if rt.QDRANT_CLIENT is None:
        rt._open_qdrant()
    rows = pending_rows(rt.BACKUP_HISTORY_DB)
    if not rows:
        return {"pending": 0, "counts": {}, "applied": {}, "report": None}
    records, meta = evaluate(rows)
    from app import triage_llm

    llm_stats = triage_llm.review_records(records)
    meta = {**meta, "llm": llm_stats}
    counts = triage.tally([triage.Verdict(r["bucket"], r["reason"]) for r in records])

    target = directory if directory is not None else report_dir()
    target.mkdir(parents=True, exist_ok=True)
    body = {"meta": meta, "counts": counts, "records": records}
    # History goes into a rolling archive (one file per ~20 MB, not per pass);
    # latest.json / latest.md stay the fast current copy for inspection.
    report_archive.append(target, "triage", body, max_bytes=_ARCHIVE_MAX_BYTES)
    json_path = target / "latest.json"
    md_path = target / "latest.md"
    json_path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(markdown(records, meta), encoding="utf-8")

    applied = {} if dry_run else apply(records, buckets, limit)
    return {
        "pending": len(records),
        "counts": counts,
        "applied": applied,
        "report": str(md_path),
    }


def migrate_legacy_reports(directory: Path | None = None, *, remove: bool = True) -> int:
    """Fold old one-file-per-pass triage reports into the rolling archive.

    Records are preserved (with their original stamps) before a source file is
    removed. A legacy ``.md`` rendering is dropped only once its ``.json`` has
    been folded away, since the data then lives in the archive. Returns the
    number of JSON reports folded.
    """
    target = directory if directory is not None else report_dir()
    folded = report_archive.migrate_legacy(
        target, "triage", max_bytes=_ARCHIVE_MAX_BYTES, remove=remove
    )
    if remove:
        for md_path in target.glob("triage-*.md"):
            stamp = md_path.name[len("triage-") : -len(".md")]
            if not (target / f"triage-{stamp}.json").exists():
                try:
                    md_path.unlink()
                except OSError:
                    rt.logger.warning("legacy triage md removal failed %s", md_path)
    return folded
