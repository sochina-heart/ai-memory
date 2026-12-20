#!/usr/bin/env python3
"""Offline ablation for query rewrite strategies over the frozen recall questions.

Compares the current hybrid baseline with rewrite / HyDE / multi-query. All
product query rewriting is forced off while searching, and reports record
recall@5, top1, latency, fallback rate, and how often the library-out abstain
questions still return results. Nothing here changes the default search path.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import ai_diagnostics as diag  # noqa: E402
from app import ai_memory_runtime as rt  # noqa: E402
from app import query_rewrite  # noqa: E402

_MODE = "hybrid"


def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(share * len(ordered))) - 1))
    return round(ordered[index], 1)


def _load_questions(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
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
    abstain = [
        str(text).strip()
        for text in body.get("abstain") or []
        if str(text).strip()
    ]
    return items, abstain


def _search(query: str, project: str | None, top_k: int) -> tuple[dict[str, Any], float]:
    from app.ai_memory_search import memory_search

    started = time.perf_counter()
    try:
        payload = memory_search(query, project=project, limit=top_k, mode=_MODE)
    except Exception as exc:  # noqa: BLE001 - one query must not stop the run
        rt.logger.warning("eval rewrite search failed: %s", type(exc).__name__)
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
) -> tuple[list[str], float, bool]:
    """Return ids, total elapsed ms (rewrite + search), and whether rewrite ran."""
    started = time.perf_counter()
    rewritten = query_rewrite.rewrite_queries(
        question, mode=mode, count=count, timeout_ms=timeout_ms
    )
    if rewritten is None:
        payload, _search_ms = _search(question, project, top_k)
        return _ids(payload), (time.perf_counter() - started) * 1000.0, False
    if rewritten.mode == "multi":
        candidates = [question, *[item for item in rewritten.queries if item != question]]
        groups: list[list[str]] = []
        for candidate in candidates:
            payload, _search_ms = _search(candidate, project, top_k)
            groups.append(_ids(payload))
        merged = _merge_ids(groups, rt.HYBRID_RRF_K)[:top_k]
        return merged, (time.perf_counter() - started) * 1000.0, True
    payload, _search_ms = _search(rewritten.queries[0], project, top_k)
    return _ids(payload), (time.perf_counter() - started) * 1000.0, True


def run(
    questions_path: Path,
    *,
    modes: list[str],
    top_k: int,
    count: int,
    timeout_ms: int,
    report_path: Path | None,
) -> int:
    items, abstain = _load_questions(questions_path)
    if not items:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1
    rt._connect_memory()
    saved_rewrite = getattr(rt, "QUERY_REWRITE", False)
    rt.QUERY_REWRITE = False
    token = rt.QUIET_READ.set(True)
    results: list[dict[str, Any]] = []
    baseline_latency: list[float] = []
    mode_latency: dict[str, list[float]] = {mode: [] for mode in modes}
    mode_fallbacks: dict[str, int] = {mode: 0 for mode in modes}
    abstain_stats: dict[str, dict[str, int]] = {
        "baseline": {"queries": len(abstain), "returned": 0},
        **{mode: {"queries": len(abstain), "returned": 0} for mode in modes},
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
            for mode in modes:
                ids, elapsed_ms, rewrote = _strategy_ids(
                    item["question"],
                    item["project"],
                    mode=mode,
                    top_k=top_k,
                    count=count,
                    timeout_ms=timeout_ms,
                )
                if not rewrote:
                    mode_fallbacks[mode] += 1
                mode_latency[mode].append(elapsed_ms)
                row["modes"][mode] = {
                    "ids": ids,
                    "rank": ids.index(item["id"]) + 1 if item["id"] in ids else 0,
                    "ms": round(elapsed_ms, 1),
                    "rewrite_applied": rewrote,
                }
            results.append(row)
        for question in abstain:
            base_payload, _ = _search(question, None, top_k)
            if _ids(base_payload):
                abstain_stats["baseline"]["returned"] += 1
            for mode in modes:
                ids, _elapsed, _rewrote = _strategy_ids(
                    question,
                    None,
                    mode=mode,
                    top_k=top_k,
                    count=count,
                    timeout_ms=timeout_ms,
                )
                if ids:
                    abstain_stats[mode]["returned"] += 1
    finally:
        rt.QUERY_REWRITE = saved_rewrite
        rt.QUIET_READ.reset(token)

    answered = [row for row in results if row["ok"]]
    total = len(answered)
    baseline_recall = (
        sum(1 for row in answered if row["baseline_rank"]) / total if total else 0.0
    )
    baseline_top1 = (
        sum(1 for row in answered if row["baseline_rank"] == 1) / total if total else 0.0
    )
    summaries: dict[str, Any] = {}
    for mode in modes:
        recall = sum(
            1 for row in answered if row["modes"][mode]["rank"]
        ) / total if total else 0.0
        top1 = sum(
            1 for row in answered if row["modes"][mode]["rank"] == 1
        ) / total if total else 0.0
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
            "abstain_queries": abstain_stats[mode]["queries"],
            "abstain_returned": abstain_stats[mode]["returned"],
        }
    report = {
        "meta": {
            "ran_at": diag.now(),
            "questions_file": str(questions_path),
            "collection": rt.COLLECTION,
            "embed_model": rt.EMBED_MODEL,
            "llm_model": rt.LLM_MODEL,
            "mode": _MODE,
            "top_k": top_k,
            "count": count,
            "timeout_ms": timeout_ms,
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
    archived = diag.write_report("rewrite", report, prefix="rewrite")
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"题数 {len(items)}，集合 {rt.COLLECTION}")
    print(f"baseline recall@5 {baseline_recall:.3f} top1 {baseline_top1:.3f}")
    for mode, summary in summaries.items():
        print(
            f"{mode}: recall@5 {summary['recall_at_5']:.3f} "
            f"({summary['recall_delta']:+.3f}) top1 {summary['top1']:.3f} "
            f"({summary['top1_delta']:+.3f}) p50 {summary['latency_p50_ms']}ms "
            f"弃答误返回 {summary['abstain_returned']}/{summary['abstain_queries']} "
            f"回退 {summary['rewrite_fallbacks']}"
        )
    print(f"报告已写入 {archived or '未写入'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="查询改写离线评测与消融")
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--modes", default="rewrite,hyde,multi")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--count", type=int, default=3)
    parser.add_argument("--timeout-ms", type=int, default=5000)
    args = parser.parse_args(argv)
    modes = [
        item.strip().lower()
        for item in args.modes.split(",")
        if item.strip().lower() in query_rewrite.MODES
    ]
    if not modes:
        print("没有有效策略，可选 rewrite,hyde,multi", file=sys.stderr)
        return 1
    return run(
        args.questions,
        modes=modes,
        top_k=max(1, min(20, args.top_k)),
        count=max(2, min(5, args.count)),
        timeout_ms=max(100, min(60000, args.timeout_ms)),
        report_path=args.report,
    )


if __name__ == "__main__":
    sys.exit(main())