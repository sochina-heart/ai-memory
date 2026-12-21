"""Query-rewrite ablation evaluation and its scheduled background job.

Shared by `scripts/eval-rewrite.py`, the diagnostics page and the scheduler.
Product query rewriting is forced off during each run so baseline and strategy
columns measure the strategies directly rather than a double rewrite. Reports
go under `data/rewrite/`; nothing here changes a default retrieval setting.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import onnx_eval, query_rewrite, schedule_plan

_MODE = "hybrid"
_LOCK = threading.Lock()
_BUSY = False
_THREAD: threading.Thread | None = None
_LAST: dict[str, Any] = {"running": False, "error": "", "report": "", "meta": {}}


def directory() -> Path:
    return diag.directory("rewrite")


def state_path() -> Path:
    return directory() / "state.json"


def questions_path() -> Path:
    from app import eval_recall

    return eval_recall.questions_path()


def _now() -> str:
    return diag.now()


def _parse(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _read_state_unlocked() -> dict[str, str]:
    try:
        body = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"last_finished": ""}
    if not isinstance(body, dict):
        return {"last_finished": ""}
    finished = body.get("last_finished")
    return {"last_finished": finished if isinstance(finished, str) else ""}


def _write_state_unlocked(state: dict[str, str]) -> None:
    try:
        path = state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        rt.logger.warning("rewrite eval state write failed", exc_info=True)


def _alive() -> bool:
    return _BUSY or (_THREAD is not None and _THREAD.is_alive())


def running() -> bool:
    with _LOCK:
        return _alive()


def _due(state: dict[str, str]) -> bool:
    last = _parse(state.get("last_finished") or "")
    if last is None:
        return True
    elapsed = (datetime.now().astimezone() - last).total_seconds()
    return elapsed >= schedule_plan.wait_seconds("rewrite_eval", rt.REWRITE_EVAL_INTERVAL)


def _mark_finished() -> None:
    with _LOCK:
        state = _read_state_unlocked()
        state["last_finished"] = _now()
        _write_state_unlocked(state)


def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(share * len(ordered))) - 1))
    return round(ordered[index], 1)


def _load_questions(path: Path, limit: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], []
    if not isinstance(body, dict):
        return [], []
    items: list[dict[str, Any]] = []
    for item in body.get("items") or []:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        gold = str(item.get("id") or "").strip()
        if question and gold:
            items.append(
                {
                    "id": gold,
                    "question": question,
                    "project": str(item.get("project") or "").strip() or None,
                }
            )
    abstain = [str(text).strip() for text in body.get("abstain") or [] if str(text).strip()]
    if limit is not None and limit > 0 and limit < len(items):
        items = items[:limit]
        abstain = abstain[: min(len(abstain), max(5, min(10, limit)))]
    return items, abstain


def _search(query: str, project: str | None, top_k: int) -> tuple[dict[str, Any], float]:
    from app.ai_memory_search import memory_search

    started = time.perf_counter()
    try:
        payload = memory_search(query, project=project, limit=top_k, mode=_MODE)
    except Exception as exc:  # noqa: BLE001 - one query must not stop the run
        rt.logger.warning("rewrite eval search failed: %s", type(exc).__name__)
        payload = {"ok": False, "results": []}
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return payload if isinstance(payload, dict) else {"ok": False, "results": []}, elapsed_ms


def _ids(payload: dict[str, Any]) -> list[str]:
    rows = payload.get("results")
    if not isinstance(rows, list):
        return []
    return [str(row.get("id")) for row in rows if isinstance(row, dict) and row.get("id")]


def _merge_ids(groups: list[list[str]], k: int) -> list[str]:
    scores: dict[str, float] = {}
    for ids in groups:
        for rank, point_id in enumerate(ids):
            scores[point_id] = scores.get(point_id, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores, key=lambda point_id: scores[point_id], reverse=True)


def _strategy_ids(
    question: str,
    project: str | None,
    *,
    mode: str,
    top_k: int,
    count: int,
    timeout_ms: int,
    baseline_ids: list[str],
    baseline_payload: dict[str, Any],
    baseline_ms: float,
) -> tuple[list[str], float, bool, str]:
    from app.ai_memory_search import _rewrite_triggered

    content = (question or "").strip()
    if not content or len(content) > rt.MAX_QUERY_CHARS or not _rewrite_triggered(baseline_payload):
        return list(baseline_ids), baseline_ms, False, "skipped"
    started = time.perf_counter()
    rewritten = query_rewrite.rewrite_queries(
        question, mode=mode, count=count, timeout_ms=timeout_ms
    )
    if rewritten is None:
        return list(baseline_ids), (time.perf_counter() - started) * 1000.0, False, "fallback"
    if rewritten.mode == "multi":
        candidates = [question, *[item for item in rewritten.queries if item != question]]
        groups: list[list[str]] = []
        for candidate in candidates:
            payload, _search_ms = _search(candidate, project, top_k)
            ids = _ids(payload)
            if payload.get("ok") is True and ids:
                groups.append(ids)
        if not groups:
            return list(baseline_ids), (time.perf_counter() - started) * 1000.0, False, "fallback"
        return (
            _merge_ids(groups, rt.HYBRID_RRF_K)[:top_k],
            (time.perf_counter() - started) * 1000.0,
            True,
            "applied",
        )
    payload, _search_ms = _search(rewritten.queries[0], project, top_k)
    ids = _ids(payload)
    elapsed = (time.perf_counter() - started) * 1000.0
    if payload.get("ok") is not True or not ids:
        return list(baseline_ids), elapsed, False, "fallback"
    return ids, elapsed, True, "applied"


def run(
    questions: Path | None = None,
    *,
    modes: Sequence[str] | None = None,
    top_k: int = 5,
    count: int | None = None,
    timeout_ms: int | None = None,
    limit: int | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Run one ablation pass and archive the report under `data/rewrite/`."""
    path = questions or questions_path()
    chosen_modes = list(modes or rt.REWRITE_EVAL_MODES)
    chosen_count = int(rt.QUERY_REWRITE_COUNT if count is None else count)
    chosen_timeout = int(rt.QUERY_REWRITE_TIMEOUT_MS if timeout_ms is None else timeout_ms)
    items, abstain = _load_questions(path, limit)
    if not items:
        return {"ok": False, "error": "没有可用题面"}
    rt._connect_memory()
    switches = rt.retrieval_switches()
    saved_rewrite = getattr(rt, "QUERY_REWRITE", False)
    rt.QUERY_REWRITE = False
    token = rt.QUIET_READ.set(True)
    results: list[dict[str, Any]] = []
    baseline_latency: list[float] = []
    mode_latency: dict[str, list[float]] = {mode: [] for mode in chosen_modes}
    mode_fallbacks: dict[str, int] = {mode: 0 for mode in chosen_modes}
    mode_triggers: dict[str, int] = {mode: 0 for mode in chosen_modes}
    mode_skipped: dict[str, int] = {mode: 0 for mode in chosen_modes}
    abstain_stats: dict[str, dict[str, int]] = {
        "baseline": {"queries": len(abstain), "returned": 0},
        **{mode: {"queries": len(abstain), "returned": 0} for mode in chosen_modes},
    }
    try:
        for warmup in ("warmup one", "warmup two"):
            _search(warmup, None, top_k)
        for item in items:
            base_payload, base_ms = _search(item["question"], item["project"], top_k)
            baseline_latency.append(base_ms)
            baseline_ids = _ids(base_payload)
            row: dict[str, Any] = {
                "id": item["id"],
                "question": item["question"],
                "project": item["project"],
                "ok": base_payload.get("ok") is True,
                "baseline_ids": baseline_ids,
                "baseline_rank": baseline_ids.index(item["id"]) + 1
                if item["id"] in baseline_ids
                else 0,
                "baseline_ms": round(base_ms, 1),
                "modes": {},
            }
            for mode in chosen_modes:
                ids, elapsed_ms, rewrote, status = _strategy_ids(
                    item["question"],
                    item["project"],
                    mode=mode,
                    top_k=top_k,
                    count=chosen_count,
                    timeout_ms=chosen_timeout,
                    baseline_ids=baseline_ids,
                    baseline_payload=base_payload,
                    baseline_ms=base_ms,
                )
                if status == "fallback":
                    mode_fallbacks[mode] += 1
                elif status == "skipped":
                    mode_skipped[mode] += 1
                if status in {"applied", "fallback"}:
                    mode_triggers[mode] += 1
                mode_latency[mode].append(elapsed_ms)
                row["modes"][mode] = {
                    "ids": ids,
                    "rank": ids.index(item["id"]) + 1 if item["id"] in ids else 0,
                    "ms": round(elapsed_ms, 1),
                    "rewrite_applied": rewrote,
                }
            results.append(row)
        for question in abstain:
            base_payload, base_ms = _search(question, None, top_k)
            base_ids = _ids(base_payload)
            if base_ids:
                abstain_stats["baseline"]["returned"] += 1
            for mode in chosen_modes:
                ids, _elapsed, _rewrote, status = _strategy_ids(
                    question,
                    None,
                    mode=mode,
                    top_k=top_k,
                    count=chosen_count,
                    timeout_ms=chosen_timeout,
                    baseline_ids=base_ids,
                    baseline_payload=base_payload,
                    baseline_ms=base_ms,
                )
                if status == "fallback":
                    mode_fallbacks[mode] += 1
                elif status == "skipped":
                    mode_skipped[mode] += 1
                if status in {"applied", "fallback"}:
                    mode_triggers[mode] += 1
                if ids:
                    abstain_stats[mode]["returned"] += 1
    finally:
        rt.QUERY_REWRITE = saved_rewrite
        rt.QUIET_READ.reset(token)

    answered = [row for row in results if row["ok"]]
    total = len(answered)
    baseline_recall = sum(1 for row in answered if row["baseline_rank"]) / total if total else 0.0
    baseline_top1 = (
        sum(1 for row in answered if row["baseline_rank"] == 1) / total if total else 0.0
    )
    summaries: dict[str, Any] = {}
    for mode in chosen_modes:
        recall = sum(1 for row in answered if row["modes"][mode]["rank"]) / total if total else 0.0
        top1 = (
            sum(1 for row in answered if row["modes"][mode]["rank"] == 1) / total if total else 0.0
        )
        latencies = mode_latency[mode]
        summaries[mode] = {
            "queries": total,
            "recall_at_5": round(recall, 4),
            "recall_delta": round(recall - baseline_recall, 4),
            "top1": round(top1, 4),
            "top1_delta": round(top1 - baseline_top1, 4),
            "misses": total - sum(1 for row in answered if row["modes"][mode]["rank"]),
            "latency_p50_ms": _percentile(latencies, 0.5),
            "latency_p95_ms": _percentile(latencies, 0.95),
            "rewrite_fallbacks": mode_fallbacks[mode],
            "rewrite_triggers": mode_triggers[mode],
            "rewrite_skipped": mode_skipped[mode],
            "abstain_queries": abstain_stats[mode]["queries"],
            "abstain_returned": abstain_stats[mode]["returned"],
        }
    report = {
        "meta": {
            "ran_at": _now(),
            "questions_file": str(path),
            "collection": rt.COLLECTION,
            "embed_model": rt.EMBED_MODEL,
            "llm_model": rt.LLM_MODEL,
            "mode": _MODE,
            "top_k": top_k,
            "count": chosen_count,
            "timeout_ms": chosen_timeout,
            "limit": limit,
            "modes": chosen_modes,
            **switches,
        },
        "summary": {
            "queries": total,
            "baseline": {
                "recall_at_5": round(baseline_recall, 4),
                "top1": round(baseline_top1, 4),
                "latency_p50_ms": _percentile(baseline_latency, 0.5),
                "latency_p95_ms": _percentile(baseline_latency, 0.95),
                "abstain_queries": abstain_stats["baseline"]["queries"],
                "abstain_returned": abstain_stats["baseline"]["returned"],
            },
            "modes": summaries,
        },
        "results": results,
    }
    previous_report = diag.read_latest("rewrite")
    archived = diag.write_report("rewrite", report, prefix="rewrite")
    try:
        from app import eval_regression

        eval_regression.check("rewrite_eval", report, previous_report)
    except Exception:
        rt.logger.warning("rewrite eval regression check failed", exc_info=True)
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return {
        "ok": True,
        "report": str(archived) if archived is not None else "",
        "meta": report["meta"],
        "summary": report["summary"],
        "results": report["results"],
    }


def _record_result(result: dict[str, Any]) -> None:
    from app import schedule_state

    if result.get("ok"):
        summary = result.get("summary") or {}
        baseline = summary.get("baseline") or {}
        modes = summary.get("modes") or {}
        parts = []
        if isinstance(baseline, dict):
            parts.append(f"基线 {float(baseline.get('top1') or 0):.3f}")
        for name, values in modes.items():
            if isinstance(values, dict):
                parts.append(f"{name} {float(values.get('top1') or 0):.3f}")
        text = f"改写评测 {int(summary.get('queries') or 0)} 题 · " + " · ".join(parts)
        schedule_state.record("rewrite_eval", text, ok=True, stats=summary)
    else:
        schedule_state.record(
            "rewrite_eval",
            "查询改写评测失败，详见日志",
            ok=False,
            stats={"error": str(result.get("error") or "")[:200]},
        )


def snapshot() -> dict[str, Any]:
    archive = onnx_eval.read_archive(directory(), "rewrite-")
    with _LOCK:
        state = dict(_LAST)
    try:
        from app import schedule_state

        history = schedule_state.snapshot().get("rewrite_eval", [])
    except Exception:
        rt.logger.debug("rewrite eval history read failed", exc_info=True)
        history = []
    body = archive["latest"] if isinstance(archive["latest"], dict) else {}
    return {
        "ok": True,
        "running": bool(state.get("running")),
        "error": str(state.get("error") or ""),
        "report": str(state.get("report") or ""),
        "meta": body.get("meta") if isinstance(body.get("meta"), dict) else state.get("meta") or {},
        "summary": body.get("summary") if isinstance(body.get("summary"), dict) else {},
        "results": body.get("results") if isinstance(body.get("results"), list) else [],
        "enabled": bool(rt.REWRITE_EVAL),
        "interval": int(rt.REWRITE_EVAL_INTERVAL),
        "limit": int(rt.REWRITE_EVAL_LIMIT),
        "modes": list(rt.REWRITE_EVAL_MODES),
        "directory": archive["directory"],
        "has_report": archive["has_report"],
        "reports": archive["history"],
        "history": history,
    }


def _worker() -> None:
    global _BUSY
    try:
        result = run(limit=int(rt.REWRITE_EVAL_LIMIT), modes=rt.REWRITE_EVAL_MODES)
        with _LOCK:
            if result.get("ok"):
                _LAST["error"] = ""
                _LAST["report"] = str(result.get("report") or "")
                _LAST["meta"] = result.get("meta") or {}
            else:
                _LAST["error"] = str(result.get("error") or "查询改写评测失败")
        _record_result(result)
    except Exception as exc:  # noqa: BLE001 - keep the worker from dying silently
        rt.logger.exception("rewrite eval failed")
        with _LOCK:
            _LAST["error"] = f"查询改写评测失败：{type(exc).__name__}"
        _record_result({"ok": False, "error": type(exc).__name__})
    finally:
        _mark_finished()
        with _LOCK:
            _BUSY = False
            _LAST["running"] = False


def start() -> dict[str, Any]:
    global _BUSY, _THREAD
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "查询改写评测需要 Qdrant"}
    if not questions_path().is_file():
        return {"ok": False, "error": "还没有题面，先造题"}
    with _LOCK:
        if _alive():
            return {"ok": False, "error": "查询改写评测进行中"}
        _BUSY = True
        _LAST.update({"running": True, "error": ""})
        thread = threading.Thread(target=_worker, name="ai-memory-rewrite-eval", daemon=True)
        _THREAD = thread
        try:
            thread.start()
        except Exception:
            _BUSY = False
            raise
    return {"ok": True, "text": "查询改写评测已开始"}


def maybe_due() -> None:
    if not bool(rt.REWRITE_EVAL):
        return
    if _alive():
        return
    with _LOCK:
        state = _read_state_unlocked()
    if not _due(state):
        return
    if not questions_path().is_file():
        _mark_finished()
        from app import schedule_state

        schedule_state.record("rewrite_eval", "还没有题面，先造题", ok=False)
        return
    result = start()
    if result.get("ok"):
        return
    error = str(result.get("error") or "查询改写评测启动失败")
    if error == "查询改写评测进行中":
        return
    _record_result({"ok": False, "error": error})
    _mark_finished()
