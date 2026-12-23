"""Offline retrieval-parameter tuning suggestions.

Runs a single-factor sweep of the existing `memory_search` knobs (RRF weights,
`rrf_k`, `mmr_lambda`, abstain threshold) over the frozen recall questions and
writes an advisory report under `data/tuning-suggest/`. Nothing here changes the
search path: the baseline row uses current runtime values, every candidate is
passed per call, and only a human "apply" writes the chosen values into the
retrieval profile and reloads the operator switches. Default off.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from app import advisory_task, eval_recall, eval_regression
from app import ai_memory_runtime as rt

_SCAN_CAP = 50
_DEFAULT_LIMIT = 8
_ALLOWED_KEYS = (
    "rrf_k",
    "rrf_w_dense",
    "rrf_w_bm25",
    "rrf_w_entity",
    "mmr_lambda",
    "abstain_cosine_min",
)
_ATTR_KEYS = {
    "rrf_k": ("HYBRID_RRF_K", int),
    "rrf_w_dense": ("HYBRID_W_DENSE", float),
    "rrf_w_bm25": ("HYBRID_W_BM25", float),
    "rrf_w_entity": ("HYBRID_W_ENTITY", float),
    "mmr_lambda": ("MMR_LAMBDA", float),
    "abstain_cosine_min": ("ABSTAIN_COSINE_MIN", float),
}
_ENV_KEYS = {
    "rrf_k": "AI_MEMORY_RRF_K",
    "rrf_w_dense": "AI_MEMORY_RRF_W_DENSE",
    "rrf_w_bm25": "AI_MEMORY_RRF_W_BM25",
    "rrf_w_entity": "AI_MEMORY_RRF_W_ENTITY",
    "mmr_lambda": "AI_MEMORY_MMR_LAMBDA",
    "abstain_cosine_min": "AI_MEMORY_ABSTAIN_COSINE_MIN",
}
_SWEEP = (
    ("rrf_w_dense", (0.8, 1.0, 1.2)),
    ("rrf_w_bm25", (0.2, 0.4, 0.6)),
    ("rrf_w_entity", (0.0, 0.05, 0.1, 0.2)),
    ("rrf_k", (5, 10, 20)),
    ("mmr_lambda", (0.55, 0.7, 0.85, 1.0)),
)
_ABSTAIN_DELTA = 0.05


def _decisions_path() -> Path:
    return _TASK.directory() / "decisions.json"


def _current_values() -> dict[str, Any]:
    return {key: kind(getattr(rt, attr)) for key, (attr, kind) in _ATTR_KEYS.items()}


def _close(left: float, right: float) -> bool:
    return abs(float(left) - float(right)) < 1e-9


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return f"{float(value):g}"


def _sweep_values(key: str, current: dict[str, Any]) -> list[Any]:
    if key == "abstain_cosine_min":
        base = float(current.get(key, 0.55))
        values = [
            round(max(0.0, base - _ABSTAIN_DELTA), 2),
            round(min(1.0, base + _ABSTAIN_DELTA), 2),
        ]
        values = [value for value in values if not _close(value, base)]
        return sorted(values, key=lambda value: abs(value - base))
    for name, grid in _SWEEP:
        if name == key:
            base = current.get(key)
            ordered = [value for value in grid if base is None or not _close(value, base)]
            return sorted(ordered, key=lambda value: abs(float(value) - float(base or 0.0)))
    return []


def _candidates(current: dict[str, Any], limit: int) -> list[tuple[str, dict[str, Any]]]:
    """Single-factor sweep around current values, interleaved across keys."""
    pools: list[list[tuple[str, dict[str, Any]]]] = []
    for key in _ALLOWED_KEYS:
        pool: list[tuple[str, dict[str, Any]]] = []
        for value in _sweep_values(key, current):
            value = int(value) if key == "rrf_k" else float(value)
            pool.append((f"{key}={_fmt(value)}", {key: value}))
        if pool:
            pools.append(pool)
    ordered: list[tuple[str, dict[str, Any]]] = []
    index = 0
    while len(ordered) < limit and any(len(pool) > index for pool in pools):
        for pool in pools:
            if index < len(pool):
                ordered.append(pool[index])
                if len(ordered) >= limit:
                    break
        index += 1
    return ordered


def _summary(
    cli: Any,
    items: list[dict[str, Any]],
    abstain: list[str],
    params: dict[str, Any],
    *,
    name: str,
) -> dict[str, Any]:
    hits, latencies, empty, no_hit = cli._evaluate(
        items, abstain, eval_recall._TOP_K, eval_recall._MODE, params or None
    )
    answered, recall, top1 = cli._metrics(hits, latencies)
    return {
        "name": name,
        "params": dict(params),
        "recall_at_5": round(recall, 4),
        "top1": round(top1, 4),
        "misses": len(answered) - sum(1 for hit in answered if hit["rank"]),
        "median_ms": cli._percentile(latencies, 0.5),
        "p99_ms": cli._percentile(latencies, 0.99),
        "abstain_empty": empty,
        "abstain_failed": no_hit,
    }


def _guard_issues(
    row: dict[str, Any],
    baseline: dict[str, Any],
    abstain_queries: int,
) -> list[dict[str, Any]]:
    limits = eval_regression.thresholds()
    issues: list[dict[str, Any]] = []
    drop = float(baseline.get("recall_at_5") or 0) - float(row.get("recall_at_5") or 0)
    if drop > limits["score_drop"]:
        issues.append(
            {
                "kind": "score_regression",
                "metric": "recall_at_5",
                "previous": baseline.get("recall_at_5"),
                "current": row.get("recall_at_5"),
                "delta": round(-drop, 4),
                "threshold": limits["score_drop"],
            }
        )
    base_p99 = float(baseline.get("p99_ms") or 0)
    row_p99 = float(row.get("p99_ms") or 0)
    if (
        base_p99 > 0
        and row_p99 > base_p99 * limits["latency_ratio"]
        and row_p99 - base_p99 >= limits["latency_delta_ms"]
    ):
        issues.append(
            {
                "kind": "latency_regression",
                "metric": "p99_ms",
                "previous": round(base_p99, 1),
                "current": round(row_p99, 1),
                "delta": round(row_p99 - base_p99, 1),
                "threshold": limits["latency_ratio"],
            }
        )
    if abstain_queries > 0:
        base_ratio = float(baseline.get("abstain_failed") or 0) / abstain_queries
        row_ratio = float(row.get("abstain_failed") or 0) / abstain_queries
        if row_ratio - base_ratio > limits["abstain_delta"]:
            issues.append(
                {
                    "kind": "abstain_returned",
                    "metric": "abstain_failed",
                    "previous": round(base_ratio, 4),
                    "current": round(row_ratio, 4),
                    "delta": round(row_ratio - base_ratio, 4),
                    "threshold": limits["abstain_delta"],
                }
            )
    return issues


def _pick(
    baseline: dict[str, Any],
    rows: list[dict[str, Any]],
    abstain_queries: int,
) -> tuple[dict[str, Any] | None, str]:
    best: dict[str, Any] | None = None
    for row in rows:
        if _guard_issues(row, baseline, abstain_queries):
            continue
        improves = float(row["top1"]) > float(baseline["top1"]) or (
            float(row["top1"]) == float(baseline["top1"])
            and float(row["recall_at_5"]) > float(baseline["recall_at_5"])
        )
        if not improves:
            continue
        if best is None or (
            float(row["top1"]),
            float(row["recall_at_5"]),
            -float(row["p99_ms"]),
        ) > (
            float(best["top1"]),
            float(best["recall_at_5"]),
            -float(best["p99_ms"]),
        ):
            best = row
    if best is None:
        return None, "没有找到通过门禁且优于基线的参数组合"
    return {**best, "issues": []}, ""


def _read_previous() -> dict[str, Any] | None:
    if not _TASK.latest_path().is_file():
        return None
    body = advisory_task.read_json(_TASK.latest_path())
    return body if isinstance(body, dict) and body else None


def _record_result(result: dict[str, Any]) -> None:
    from app import schedule_state

    if result.get("ok"):
        meta = result.get("meta") or {}
        rec = result.get("recommendation")
        parts = [f"候选 {int(meta.get('candidates') or 0)} 组"]
        if isinstance(rec, dict):
            parts.append(f"推荐 {rec.get('name')}")
        else:
            parts.append("无推荐")
        if int(meta.get("failed") or 0):
            parts.append(f"失败 {meta.get('failed')}")
        schedule_state.record(
            "tuning_suggest",
            " · ".join(parts),
            ok=True,
            stats={
                "questions": meta.get("questions"),
                "candidates": meta.get("candidates"),
                "baseline": result.get("baseline"),
                "recommendation": rec,
                "failed": meta.get("failed"),
                "elapsed_ms": meta.get("elapsed_ms"),
                "report": result.get("report"),
            },
        )
    else:
        schedule_state.record(
            "tuning_suggest",
            "参数调优失败，详见日志",
            ok=False,
            stats={"error": str(result.get("error") or "")[:200]},
        )


def run() -> dict[str, Any]:
    """Sweep parameters over the frozen questions once. Never edits runtime values."""
    if rt.QDRANT_CLIENT is None:
        return {"ok": False, "error": "tuning suggest requires Qdrant"}
    questions = eval_recall.questions_path()
    if not questions.is_file():
        return {"ok": False, "error": "还没有题面，先造题"}
    try:
        body = json.loads(questions.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "error": "题面文件无法读取"}
    items = [
        item for item in body.get("items") or [] if isinstance(item, dict) and item.get("question")
    ]
    abstain = [str(text) for text in body.get("abstain") or [] if str(text).strip()]
    if not items:
        return {"ok": False, "error": "题面文件里没有可用问题"}
    limit = max(1, min(_SCAN_CAP, int(getattr(rt, "TUNING_SUGGEST_LIMIT", _DEFAULT_LIMIT))))
    current = _current_values()
    candidates = _candidates(current, limit)
    started = time.perf_counter()
    try:
        cli = eval_recall._cli()
    except Exception as exc:  # noqa: BLE001 - script load problem is a clean failure
        rt.logger.warning("tuning suggest cli unavailable: %s", type(exc).__name__)
        return {"ok": False, "error": "评测脚本不可用"}
    failures: list[dict[str, Any]] = []
    try:
        for warmup in ("warmup one", "warmup two"):
            cli._search(warmup, None, eval_recall._TOP_K, eval_recall._MODE)
        baseline = _summary(cli, items, abstain, {}, name="baseline")
        rows: list[dict[str, Any]] = []
        for name, params in candidates:
            try:
                rows.append(_summary(cli, items, abstain, params, name=name))
            except Exception as exc:  # noqa: BLE001 - one candidate must not stop the sweep
                rt.logger.warning(
                    "tuning suggest candidate %s failed: %s", name, type(exc).__name__
                )
                failures.append({"name": name, "error": type(exc).__name__})
    except Exception as exc:  # noqa: BLE001 - store/model problem
        rt.logger.warning("tuning suggest sweep failed: %s", type(exc).__name__)
        return {"ok": False, "error": f"参数扫描失败：{type(exc).__name__}"}
    recommendation, reason = _pick(baseline, rows, len(abstain))
    previous = _read_previous()
    regressions: list[dict[str, Any]] = []
    if isinstance(previous, dict) and isinstance(previous.get("baseline"), dict):
        regressions = _guard_issues(baseline, previous["baseline"], len(abstain))
        if regressions:
            try:
                from app import metrics

                metrics.record_eval_regression("tuning_suggest", regressions)
            except Exception:
                rt.logger.debug("tuning suggest regression alert failed", exc_info=True)
            rt.logger.warning("tuning suggest baseline regressed: %s", len(regressions))
    elapsed = advisory_task.elapsed_ms(started)
    report = {
        "meta": {
            "ran_at": advisory_task.now_text(),
            "elapsed_ms": elapsed,
            "limit": limit,
            "candidates": len(rows),
            "questions": len(items),
            "abstain_queries": len(abstain),
            "mode": eval_recall._MODE,
            "top_k": eval_recall._TOP_K,
            "current": current,
            "thresholds": eval_regression.thresholds(),
            "failed": len(failures),
        },
        "baseline": baseline,
        "candidates": rows,
        "recommendation": recommendation,
        "reason": reason,
        "regressions": regressions,
        "failures": failures,
    }
    path = _TASK.write_report(report)
    rt.logger.info(
        "tuning suggest done questions=%s candidates=%s recommended=%s failed=%s elapsed_ms=%.1f",
        len(items),
        len(rows),
        recommendation.get("name") if isinstance(recommendation, dict) else "",
        len(failures),
        elapsed,
    )
    return {
        "ok": True,
        "report": str(path) if path is not None else "",
        "meta": report["meta"],
        "baseline": baseline,
        "candidates": rows,
        "recommendation": recommendation,
        "reason": reason,
        "regressions": regressions,
        "failures": failures,
    }


def _read_decisions() -> dict[str, Any]:
    body = advisory_task.read_json(_decisions_path())
    return body if isinstance(body, dict) else {}


def _write_decisions(body: dict[str, Any]) -> None:
    path = _decisions_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        rt.logger.warning("tuning suggest decisions write failed", exc_info=True)


def _find_candidate(name: str, report_name: str | None) -> tuple[dict[str, Any] | None, str]:
    selected = (report_name or "").strip()
    path = _TASK.report_path(selected) if selected else _TASK.latest_path()
    body = advisory_task.read_json(path) if path is not None else {}
    rows = body.get("candidates") if isinstance(body.get("candidates"), list) else []
    for row in rows:
        if isinstance(row, dict) and str(row.get("name") or "") == name:
            return row, ""
    if isinstance(body.get("baseline"), dict) and str(body["baseline"].get("name")) == name:
        return body["baseline"], ""
    return None, "没有这条候选配置"


def _write_retrieval_values(values: dict[str, Any], previous: dict[str, Any]) -> tuple[bool, str]:
    """Persist selected retrieval knobs in the retrieval profile and reload switches."""
    from app import secret_store

    try:
        store = secret_store.open_default()
    except secret_store.SecretError as exc:
        return False, str(exc)
    try:
        rows = store.list_public("retrieval")
        selected = next((row for row in rows if row.get("selected")), None)
        if selected is None:
            public = {key: value for key, value in values.items()}
            store.save("retrieval", "default", public, {}, select=True)
        else:
            public = dict(selected.get("public") or {})
            public.update(values)
            store.update_public("retrieval", str(selected["name"]), public)
    except secret_store.SecretError as exc:
        return False, str(exc)
    finally:
        store.close()
    try:
        if not secret_store.overlay_process_environ():
            return False, "配置没能应用到进程环境"
        exported = secret_store.export_selected() or {}
        for key in _ALLOWED_KEYS:
            if key not in values and key not in previous:
                continue
            env_key = _ENV_KEYS[key]
            if env_key in exported:
                os.environ[env_key] = exported[env_key]
            else:
                os.environ.pop(env_key, None)
        rt.reload_operator_switches()
    except Exception as exc:  # noqa: BLE001 - restore failure must surface as text
        return False, f"热生效失败：{type(exc).__name__}"
    return True, ""


def apply_variant(name: str, report_name: str | None = None) -> dict[str, Any]:
    """Apply one candidate's params through the retrieval profile; reversible."""
    wanted = (name or "").strip()
    if not wanted or wanted == "baseline":
        return {"ok": False, "error": "请选择一组候选配置"}
    row, error = _find_candidate(wanted, report_name)
    if row is None:
        return {"ok": False, "error": error}
    params = row.get("params") if isinstance(row.get("params"), dict) else {}
    values = {
        key: (int(value) if key == "rrf_k" else float(value))
        for key, value in params.items()
        if key in _ALLOWED_KEYS
    }
    if not values:
        return {"ok": False, "error": "这组配置没有可应用的参数"}
    before = _current_values()
    previous = {key: before[key] for key in values}
    applied, error = _write_retrieval_values(values, previous)
    if not applied:
        return {"ok": False, "error": error or "应用失败"}
    decisions = _read_decisions()
    history = decisions.get("history") if isinstance(decisions.get("history"), list) else []
    record = {
        "name": wanted,
        "params": values,
        "previous": previous,
        "report": (report_name or "").strip() or "latest.json",
        "applied_at": advisory_task.now_text(),
        "outcome": "applied",
    }
    history = [*history, record][-50:]
    _write_decisions({"applied": record, "history": history})
    return {"ok": True, "applied": record, "snapshot": snapshot(report_name)}


def revert_applied() -> dict[str, Any]:
    """Restore the values saved before the last accepted tuning suggestion."""
    decisions = _read_decisions()
    record = decisions.get("applied")
    if not isinstance(record, dict) or record.get("outcome") != "applied":
        return {"ok": False, "error": "没有可回滚的应用记录"}
    previous = record.get("previous") if isinstance(record.get("previous"), dict) else {}
    values = {
        key: (int(value) if key == "rrf_k" else float(value))
        for key, value in previous.items()
        if key in _ALLOWED_KEYS
    }
    if not values:
        return {"ok": False, "error": "应用记录里没有可恢复的值"}
    applied, error = _write_retrieval_values(values, values)
    if not applied:
        return {"ok": False, "error": error or "回滚失败"}
    history = decisions.get("history") if isinstance(decisions.get("history"), list) else []
    revoked = {**record, "outcome": "reverted", "reverted_at": advisory_task.now_text()}
    history = [*history, revoked][-50:]
    _write_decisions({"applied": None, "history": history})
    return {"ok": True, "reverted": revoked, "snapshot": snapshot()}


_TASK = advisory_task.AdvisoryTask(
    job="tuning_suggest",
    directory_name="tuning-suggest",
    report_prefix="tuning-suggest",
    flag_attr="TUNING_SUGGEST",
    interval_attr="TUNING_SUGGEST_INTERVAL",
    limit_attr="TUNING_SUGGEST_LIMIT",
    run_fn=run,
    record_fn=_record_result,
    failure_text="参数调优失败",
    started_text="参数调优已开始",
    busy_text="参数调优进行中",
    items_key="candidates",
    failures_key="failures",
)


def directory() -> Path:
    return _TASK.directory()


def latest_path() -> Path:
    return _TASK.latest_path()


def reports() -> list[dict[str, Any]]:
    return _TASK.reports()


def snapshot(report_name: str | None = None) -> dict[str, Any]:
    view = _TASK.snapshot(report_name)
    selected = (report_name or "").strip()
    path = _TASK.report_path(selected) if selected else _TASK.latest_path()
    body = advisory_task.read_json(path) if path is not None else {}
    if not body:
        latest = advisory_task.read_json(_TASK.latest_path())
        body = latest if isinstance(latest, dict) else {}
    view["baseline"] = body.get("baseline") if isinstance(body.get("baseline"), dict) else {}
    view["recommendation"] = (
        body.get("recommendation") if isinstance(body.get("recommendation"), dict) else None
    )
    view["reason"] = str(body.get("reason") or "")
    view["regressions"] = (
        body.get("regressions") if isinstance(body.get("regressions"), list) else []
    )
    view["applied"] = _read_decisions().get("applied")
    return view


def running() -> bool:
    return _TASK.running()


def maybe_due() -> None:
    _TASK.maybe_due()


def start() -> dict[str, Any]:
    return _TASK.start()
