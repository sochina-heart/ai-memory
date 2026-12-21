"""Quality evaluation for memory_brief compression.

Builds one brief page from the live collection, forces the over-budget path,
and measures compression ratio plus deterministic retention of key tokens
(numbers, paths, dotted/hyphenated identifiers, uppercase codes). The report
goes under `data/brief-compress/`; nothing here changes a memory or default.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import brief_compress, onnx_eval

_KEY_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:%|[A-Za-z]+)?\b"
    r"|(?:[A-Za-z]:)?[\\/][^\s，。；,;]+"
    r"|\b[A-Za-z0-9]+(?:[_./:-][A-Za-z0-9]+)+\b"
    r"|\b[A-Z]{2,}[A-Z0-9_-]*\b"
)


def directory() -> Path:
    return diag.directory("brief-compress")


def _now() -> str:
    return diag.now()


def _key_tokens(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _KEY_RE.finditer(text):
        token = match.group(0).strip(".,;:)(")
        lower = token.lower()
        if len(token) >= 2 and lower not in seen:
            seen.add(lower)
            found.append(token)
    return found


def _item_row(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_text = str(before.get("memory") or "")
    after_text = str(after.get("memory") or "")
    tokens = _key_tokens(before_text)
    kept = [token for token in tokens if token.lower() in after_text.lower()]
    return {
        "id": str(before.get("id") or ""),
        "category": before.get("category"),
        "before_chars": len(before_text),
        "after_chars": len(after_text),
        "ratio": round(len(after_text) / len(before_text), 3) if before_text else 1.0,
        "key_tokens": tokens,
        "key_tokens_kept": kept,
        "key_tokens_total": len(tokens),
        "key_tokens_kept_count": len(kept),
        "key_retention": round(len(kept) / len(tokens), 3) if tokens else 1.0,
        "compressed": bool(after.get("compressed")),
        "before": before_text[:300],
        "after": after_text[:300],
    }


def run(
    *,
    project: str | None = None,
    limit: int = 20,
    budget: int = 1,
    timeout_ms: int | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    if rt.QDRANT_CLIENT is None:
        rt._connect_memory()
    from app.ai_memory_search import _memory_brief_body

    started = time.perf_counter()
    body, _label = _memory_brief_body(
        project=project,
        limit=max(1, min(30, limit)),
        include_global=True,
        include_cold=True,
        offset=0,
    )
    if body.get("ok") is not True:
        return {"ok": False, "error": str(body.get("error") or "brief 读取失败")}
    original_memories = [
        dict(item) for item in body.get("memories") or [] if isinstance(item, dict)
    ]
    original_core = [
        str(item.get("memory") or "") for item in body.get("core") or [] if isinstance(item, dict)
    ]
    if not original_memories:
        return {"ok": False, "error": "brief 没有可评测的记忆"}
    saved = {
        "BRIEF_COMPRESS": rt.BRIEF_COMPRESS,
        "BRIEF_COMPRESS_TIMEOUT_MS": rt.BRIEF_COMPRESS_TIMEOUT_MS,
        "BRIEF_COMPRESS_CACHE_TTL": rt.BRIEF_COMPRESS_CACHE_TTL,
    }
    rt.BRIEF_COMPRESS = True
    if timeout_ms is not None:
        rt.BRIEF_COMPRESS_TIMEOUT_MS = max(100, min(60000, int(timeout_ms)))
    rt.BRIEF_COMPRESS_CACHE_TTL = 0.0
    brief_compress.clear_cache()
    try:
        copied = dict(body)
        copied["memories"] = original_memories
        compressed_body = brief_compress.apply(copied, budget)
    finally:
        rt.BRIEF_COMPRESS = saved["BRIEF_COMPRESS"]
        rt.BRIEF_COMPRESS_TIMEOUT_MS = saved["BRIEF_COMPRESS_TIMEOUT_MS"]
        rt.BRIEF_COMPRESS_CACHE_TTL = saved["BRIEF_COMPRESS_CACHE_TTL"]
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    after_memories = [
        dict(item) for item in compressed_body.get("memories") or [] if isinstance(item, dict)
    ]
    after_core = [
        str(item.get("memory") or "")
        for item in compressed_body.get("core") or []
        if isinstance(item, dict)
    ]
    after_by_id = {str(item.get("id") or ""): item for item in after_memories}
    rows = [
        _item_row(item, after_by_id.get(str(item.get("id") or ""), item))
        for item in original_memories
    ]
    total_before = sum(row["before_chars"] for row in rows)
    total_after = sum(row["after_chars"] for row in rows)
    key_total = sum(row["key_tokens_total"] for row in rows)
    key_kept = sum(row["key_tokens_kept_count"] for row in rows)
    with_keys = [row for row in rows if row["key_tokens_total"] > 0]
    summary = {
        "queries": 1,
        "items": len(rows),
        "compressed_items": sum(1 for row in rows if row["compressed"]),
        "total_before_chars": total_before,
        "total_after_chars": total_after,
        "compression_ratio": round(total_after / total_before, 3) if total_before else 1.0,
        "tokens_before": rt._text_tokens(total_before),
        "tokens_after": rt._text_tokens(total_after),
        "key_tokens_total": key_total,
        "key_tokens_kept": key_kept,
        "key_retention": round(key_kept / key_total, 4) if key_total else 1.0,
        "items_with_key_tokens": len(with_keys),
        "items_full_key_retention": sum(1 for row in with_keys if row["key_retention"] >= 1.0),
        "fallback": not bool(compressed_body.get("compressed")),
        "core_unchanged": original_core == after_core,
        "elapsed_ms": round(elapsed_ms, 1),
        "model": str(getattr(rt, "LLM_MODEL", "")),
        "budget": budget,
    }
    report = {
        "meta": {
            "ran_at": _now(),
            "project": project,
            "collection": rt.COLLECTION,
            "llm_model": rt.LLM_MODEL,
            "limit": limit,
            "budget": budget,
        },
        "summary": summary,
        "items": rows,
    }
    previous_report = diag.read_latest("brief-compress")
    archived = diag.write_report("brief-compress", report, prefix="brief")
    try:
        from app import eval_regression

        eval_regression.check("brief_eval", report, previous_report)
    except Exception:
        rt.logger.warning("brief eval regression check failed", exc_info=True)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return {
        "ok": True,
        "report": str(archived) if archived is not None else "",
        "meta": report["meta"],
        "summary": summary,
        "items": rows,
    }


def snapshot() -> dict[str, Any]:
    archive = onnx_eval.read_archive(directory(), "brief-")
    body = archive["latest"] if isinstance(archive["latest"], dict) else {}
    return {
        "ok": True,
        "enabled": bool(rt.BRIEF_COMPRESS),
        "timeout_ms": int(rt.BRIEF_COMPRESS_TIMEOUT_MS),
        "cache_ttl": float(rt.BRIEF_COMPRESS_CACHE_TTL),
        "has_report": archive["has_report"],
        "meta": body.get("meta") if isinstance(body.get("meta"), dict) else {},
        "summary": body.get("summary") if isinstance(body.get("summary"), dict) else {},
        "items": body.get("items") if isinstance(body.get("items"), list) else [],
        "reports": archive["history"],
        "directory": archive["directory"],
    }
