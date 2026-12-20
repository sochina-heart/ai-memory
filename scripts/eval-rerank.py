#!/usr/bin/env python3
"""Offline ONNX rerank evaluation over the frozen recall questions.

For every question this takes the hybrid RRF top N (product rerank disabled),
scores that pool with the local ONNX cross-encoder, and compares recall@5 / top1
and latency. Report goes under data/rerank/ and never changes the recall ruler.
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
from app import local_rerank  # noqa: E402

_MODE = "hybrid"


def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(share * len(ordered))) - 1))
    return round(ordered[index], 1)


def _questions(path: Path) -> list[dict[str, Any]]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        gold = str(item.get("id") or "").strip()
        if not question or not gold:
            continue
        kept.append(
            {
                "id": gold,
                "question": question,
                "project": str(item.get("project") or "").strip() or None,
            }
        )
    return kept


def _baseline_search(
    question: str, project: str | None, top_n: int
) -> tuple[dict[str, Any], float]:
    from app.ai_memory_search import memory_search

    started = time.perf_counter()
    try:
        payload = memory_search(
            question,
            project=project,
            limit=top_n,
            mode=_MODE,
            max_tokens=1200,
            mmr_lambda=1.0,
            abstain_cosine_min=0.0,
        )
    except Exception as exc:  # noqa: BLE001 - one query must not stop the run
        rt.logger.warning("eval rerank search failed: %s", type(exc).__name__)
        payload = {"ok": False, "results": []}
    elapsed = (time.perf_counter() - started) * 1000.0
    return payload if isinstance(payload, dict) else {"ok": False, "results": []}, elapsed


def _hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("results")
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, dict)]


def _rank(ids: list[str], gold: str, top_k: int) -> int:
    window = ids[:top_k]
    return window.index(gold) + 1 if gold in window else 0


def run(
    questions_path: Path,
    *,
    model_dir: str,
    top_n: int,
    top_k: int,
    max_median_ms: float,
    report_path: Path | None,
) -> int:
    items = _questions(questions_path)
    if not items:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1
    directory = model_dir.strip() or str(getattr(rt, "ONNX_RERANK_DIR", "") or "").strip()
    if not local_rerank.model_ready(directory):
        print(f"重排模型目录不完整：{directory or '(空)'}", file=sys.stderr)
        return 1
    model = local_rerank.RerankModel(
        Path(directory).expanduser(),
        max_length=int(getattr(rt, "ONNX_RERANK_MAX_LENGTH", 512)),
        threads=int(getattr(rt, "ONNX_RERANK_THREADS", 4)),
    )
    rt._connect_memory()
    saved_rerank = getattr(rt, "ONNX_RERANK", False)
    rt.ONNX_RERANK = False
    token = rt.QUIET_READ.set(True)
    rerank_latencies: list[float] = []
    search_latencies: list[float] = []
    results: list[dict[str, Any]] = []
    truncated = 0
    try:
        for warmup in ("warmup one", "warmup two"):
            _baseline_search(warmup, None, min(top_n, 20))
        for item in items:
            payload, search_ms = _baseline_search(item["question"], item["project"], min(top_n, 20))
            search_latencies.append(search_ms)
            rows = _hits(payload)
            if payload.get("truncated"):
                truncated += 1
            baseline_ids = [str(row.get("id")) for row in rows if row.get("id")]
            texts = [str(row.get("memory") or "") for row in rows]
            rerank_ids = list(baseline_ids)
            rerank_ms = 0.0
            if rows:
                started = time.perf_counter()
                scores = model.score_pairs(item["question"], texts)
                rerank_ms = (time.perf_counter() - started) * 1000.0
                rerank_latencies.append(rerank_ms)
                order = sorted(range(len(rows)), key=lambda index: scores[index], reverse=True)
                rerank_ids = [baseline_ids[index] for index in order if index < len(baseline_ids)]
            baseline_rank = _rank(baseline_ids, item["id"], top_k)
            rerank_rank = _rank(rerank_ids, item["id"], top_k)
            results.append(
                {
                    "id": item["id"],
                    "question": item["question"],
                    "project": item["project"],
                    "ok": payload.get("ok") is True,
                    "baseline_rank": baseline_rank,
                    "rerank_rank": rerank_rank,
                    "baseline_ids": baseline_ids[:top_k],
                    "rerank_ids": rerank_ids[:top_k],
                    "candidate_count": len(rows),
                    "search_ms": round(search_ms, 1),
                    "rerank_ms": round(rerank_ms, 1),
                }
            )
    finally:
        rt.ONNX_RERANK = saved_rerank
        rt.QUIET_READ.reset(token)

    answered = [row for row in results if row["ok"]]
    count = len(answered)
    baseline_recall = (
        sum(1 for row in answered if row["baseline_rank"]) / count if count else 0.0
    )
    rerank_recall = sum(1 for row in answered if row["rerank_rank"]) / count if count else 0.0
    baseline_top1 = (
        sum(1 for row in answered if row["baseline_rank"] == 1) / count if count else 0.0
    )
    rerank_top1 = (
        sum(1 for row in answered if row["rerank_rank"] == 1) / count if count else 0.0
    )
    median_rerank = _percentile(rerank_latencies, 0.5)
    meets = (
        count > 0
        and rerank_recall >= baseline_recall
        and rerank_top1 > baseline_top1
        and median_rerank <= max_median_ms
    )
    summary = {
        "queries": len(items),
        "answered": count,
        "top_n": min(top_n, 20),
        "top_k": top_k,
        "baseline_recall_at_5": round(baseline_recall, 4),
        "rerank_recall_at_5": round(rerank_recall, 4),
        "recall_delta": round(rerank_recall - baseline_recall, 4),
        "baseline_top1": round(baseline_top1, 4),
        "rerank_top1": round(rerank_top1, 4),
        "top1_delta": round(rerank_top1 - baseline_top1, 4),
        "rerank_ms_median": median_rerank,
        "rerank_ms_p95": _percentile(rerank_latencies, 0.95),
        "rerank_ms_max": round(max(rerank_latencies), 1) if rerank_latencies else 0.0,
        "search_ms_median": _percentile(search_latencies, 0.5),
        "truncated": truncated,
        "max_median_ms": max_median_ms,
        "meets_criteria": meets,
        "model": model.name,
    }
    report = {
        "meta": {
            "ran_at": diag.now(),
            "questions_file": str(questions_path),
            "collection": rt.COLLECTION,
            "embed_model": rt.EMBED_MODEL,
            "model_dir": directory,
            "mode": _MODE,
        },
        "summary": summary,
        "results": results,
    }
    archived = diag.write_report("rerank", report, prefix="rerank")
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"题数 {len(items)}，成功 {count}，集合 {rt.COLLECTION}")
    print(
        f"recall@5 {baseline_recall:.3f} → {rerank_recall:.3f}；"
        f"top1 {baseline_top1:.3f} → {rerank_top1:.3f}"
    )
    print(
        f"重排耗时 p50 {summary['rerank_ms_median']}ms / p95 {summary['rerank_ms_p95']}ms；"
        f"检索 p50 {summary['search_ms_median']}ms；截断 {truncated} 题"
    )
    print(f"达到接入标准：{'是' if meets else '否'}（报告 {archived or '未写入'}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地 ONNX 重排离线评测")
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--model-dir", default="")
    parser.add_argument("--top-n", type=int, default=20)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--max-median-ms", type=float, default=1000.0)
    args = parser.parse_args(argv)
    return run(
        args.questions,
        model_dir=args.model_dir,
        top_n=max(2, min(20, args.top_n)),
        top_k=max(1, min(20, args.top_k)),
        max_median_ms=max(0.0, args.max_median_ms),
        report_path=args.report,
    )


if __name__ == "__main__":
    sys.exit(main())