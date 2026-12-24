"""Compare completed evaluations with the previous report or a baseline.

This is a comparison and alerting layer only: it never changes an evaluation's
protocol, scores, or the public recall ruler. A regression writes a summary for
the health report and reuses the existing alert webhook.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt

_LOCK = threading.Lock()
_KINDS = ("eval_recall", "eval_answer", "rewrite_eval", "brief_eval")
_SWITCH_KINDS = frozenset({"eval_recall", "eval_answer", "rewrite_eval"})
_SWITCH_KEYS = ("query_rewrite", "query_rewrite_mode", "onnx_rerank", "rerank_provider")


def directory() -> Path:
    return diag.directory("eval-guard")


def state_path() -> Path:
    return directory() / "latest.json"


def baselines_path() -> Path:
    return directory() / "baselines.json"


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        rt.logger.warning("%s is not a number; using %s", name, default)
        return default
    if value < low or value > high:
        rt.logger.warning("%s=%s is outside %s-%s; using %s", name, value, low, high, default)
        return default
    return value


def thresholds() -> dict[str, float]:
    return {
        "score_drop": _env_float("AI_MEMORY_EVAL_GUARD_SCORE_DROP", 0.05, low=0.0, high=1.0),
        "latency_ratio": _env_float("AI_MEMORY_EVAL_GUARD_LATENCY_RATIO", 1.5, low=1.0, high=20.0),
        "latency_delta_ms": _env_float(
            "AI_MEMORY_EVAL_GUARD_LATENCY_DELTA_MS", 100.0, low=0.0, high=600_000.0
        ),
        "abstain_delta": _env_float("AI_MEMORY_EVAL_GUARD_ABSTAIN_DELTA", 0.10, low=0.0, high=1.0),
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _summary(report: Any, *, flat: bool = False) -> dict[str, Any]:
    if not isinstance(report, dict):
        return {}
    if flat:
        return report
    summary = report.get("summary")
    return summary if isinstance(summary, dict) else report


def _answer_latency(report: dict[str, Any]) -> float | None:
    rows = report.get("results")
    if isinstance(rows, list):
        values = [
            value
            for row in rows
            if isinstance(row, dict)
            for value in [_number(row.get("search_ms"))]
            if value is not None
        ]
        if values:
            return sum(values) / len(values)
    summary = _summary(report)
    return _number(summary.get("elapsed_ms"))


def _extract(kind: str, report: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"scores": {}, "latencies": {}, "abstain": {}, "flags": {}}
    if kind == "eval_recall":
        summary = report.get("summary") if isinstance(report, dict) else None
        if not isinstance(summary, dict):
            summary = _summary(report, flat=True)
        scores = out["scores"]
        for key in ("recall_at_5", "top1"):
            value = _number(summary.get(key))
            if value is not None:
                scores[key] = value
        for key in ("median_ms", "p99_ms"):
            value = _number(summary.get(key))
            if value is not None:
                out["latencies"][key] = value
        queries = _number(summary.get("abstain_queries"))
        empty = _number(summary.get("abstain_empty"))
        if queries and queries > 0 and empty is not None:
            out["abstain"]["returned_ratio"] = max(0.0, (queries - empty) / queries)
        return out
    if kind == "eval_answer":
        summary = _summary(report)
        for key in ("accuracy", "retrieval_recall", "citation_accuracy"):
            value = _number(summary.get(key))
            if value is not None:
                out["scores"][key] = value
        latency = _answer_latency(report if isinstance(report, dict) else {})
        if latency is not None:
            out["latencies"]["search_ms_avg"] = latency
        return out
    if kind == "rewrite_eval":
        summary = _summary(report)
        baseline = summary.get("baseline")
        if isinstance(baseline, dict):
            for key in ("recall_at_5", "top1"):
                value = _number(baseline.get(key))
                if value is not None:
                    out["scores"][f"baseline.{key}"] = value
            for key in ("latency_p50_ms", "latency_p95_ms"):
                value = _number(baseline.get(key))
                if value is not None:
                    out["latencies"][f"baseline.{key}"] = value
        modes = summary.get("modes")
        if isinstance(modes, dict):
            for name, values in modes.items():
                if not isinstance(values, dict):
                    continue
                for key in ("recall_at_5", "top1"):
                    value = _number(values.get(key))
                    if value is not None:
                        out["scores"][f"{name}.{key}"] = value
                for key in ("latency_p50_ms", "latency_p95_ms"):
                    value = _number(values.get(key))
                    if value is not None:
                        out["latencies"][f"{name}.{key}"] = value
                queries = _number(values.get("abstain_queries"))
                returned = _number(values.get("abstain_returned"))
                if queries and queries > 0 and returned is not None:
                    out["abstain"][f"{name}.returned_ratio"] = max(0.0, returned / queries)
        return out
    if kind == "brief_eval":
        summary = _summary(report)
        for key in ("key_retention", "compression_ratio"):
            value = _number(summary.get(key))
            if value is not None:
                out["scores"][key] = value
        latency = _number(summary.get("elapsed_ms"))
        if latency is not None:
            out["latencies"]["elapsed_ms"] = latency
        out["flags"]["fallback"] = bool(summary.get("fallback"))
        out["flags"]["core_unchanged"] = bool(summary.get("core_unchanged", True))
        return out
    return out


def _compare(kind: str, current: Any, previous: Any) -> list[dict[str, Any]]:
    now = _extract(kind, current)
    before = _extract(kind, previous)
    limits = thresholds()
    issues: list[dict[str, Any]] = []
    for name, value in now["scores"].items():
        old = before["scores"].get(name)
        if old is None:
            continue
        if kind == "brief_eval" and name == "compression_ratio":
            # Higher is worse for compression ratio; a big jump means less compression.
            if value - old > limits["score_drop"]:
                issues.append(
                    {
                        "kind": "score_regression",
                        "metric": name,
                        "previous": round(old, 4),
                        "current": round(value, 4),
                        "delta": round(value - old, 4),
                        "threshold": limits["score_drop"],
                    }
                )
            continue
        if old - value > limits["score_drop"]:
            issues.append(
                {
                    "kind": "score_regression",
                    "metric": name,
                    "previous": round(old, 4),
                    "current": round(value, 4),
                    "delta": round(value - old, 4),
                    "threshold": limits["score_drop"],
                }
            )
    for name, value in now["latencies"].items():
        old = before["latencies"].get(name)
        if old is None or old <= 0:
            continue
        if value > old * limits["latency_ratio"] and value - old >= limits["latency_delta_ms"]:
            issues.append(
                {
                    "kind": "latency_regression",
                    "metric": name,
                    "previous": round(old, 1),
                    "current": round(value, 1),
                    "delta": round(value - old, 1),
                    "threshold": limits["latency_ratio"],
                }
            )
    for name, value in now["abstain"].items():
        old = before["abstain"].get(name)
        if old is None:
            continue
        if value - old > limits["abstain_delta"]:
            issues.append(
                {
                    "kind": "abstain_returned",
                    "metric": name,
                    "previous": round(old, 4),
                    "current": round(value, 4),
                    "delta": round(value - old, 4),
                    "threshold": limits["abstain_delta"],
                }
            )
    if kind == "brief_eval":
        if now["flags"].get("fallback") and not before["flags"].get("fallback"):
            issues.append(
                {
                    "kind": "fallback_regression",
                    "metric": "fallback",
                    "previous": False,
                    "current": True,
                    "threshold": True,
                }
            )
        if before["flags"].get("core_unchanged", True) and not now["flags"].get(
            "core_unchanged", True
        ):
            issues.append(
                {
                    "kind": "core_changed",
                    "metric": "core_unchanged",
                    "previous": True,
                    "current": False,
                    "threshold": True,
                }
            )
    return issues


def _read_json(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _write_json(path: Path, body: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(body, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError:
        rt.logger.warning("eval guard state write failed", exc_info=True)


def _saved_baseline(kind: str) -> dict[str, Any]:
    body = _read_json(baselines_path())
    found = body.get(kind)
    if isinstance(found, dict):
        return found
    return {}


def _ran_at(report: Any) -> str:
    if not isinstance(report, dict):
        return ""
    meta = report.get("meta")
    if isinstance(meta, dict) and str(meta.get("ran_at") or ""):
        return str(meta["ran_at"])
    return str(report.get("ran_at") or "")


def _switches(report: Any) -> dict[str, Any]:
    """Return the four retrieval switches, or {} when a report lacks them."""
    if not isinstance(report, dict):
        return {}
    meta = report.get("meta")
    for source in (meta if isinstance(meta, dict) else {}, report):
        if all(key in source for key in _SWITCH_KEYS):
            return {key: source.get(key) for key in _SWITCH_KEYS}
    return {}


def _gold_checked(report: Any) -> bool:
    if not isinstance(report, dict):
        return False
    if report.get("gold_checked") is True:
        return True
    summary = report.get("summary")
    return isinstance(summary, dict) and summary.get("gold_checked") is True


def check(
    kind: str,
    current: dict[str, Any],
    previous: dict[str, Any] | None = None,
    *,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare one finished report and store the outcome for health/alerting.

    Reports with different or missing retrieval switches are not comparable;
    the check is skipped and no regression alert is raised for them.
    """
    if kind not in _KINDS:
        return {"ok": False, "error": "unknown evaluation kind", "compared": False, "issues": []}
    try:
        reference = previous if isinstance(previous, dict) and previous else baseline
        if not isinstance(reference, dict) or not reference:
            reference = _saved_baseline(kind)
        has_reference = bool(isinstance(reference, dict) and reference)
        compatible = False
        compared = False
        skip_reason = "no_reference"
        current_switches = _switches(current)
        reference_switches = _switches(reference) if has_reference else {}
        if has_reference:
            if kind not in _SWITCH_KINDS:
                compatible = True
                compared = True
                skip_reason = ""
            elif not current_switches or not reference_switches:
                skip_reason = "config_missing"
            elif current_switches != reference_switches:
                skip_reason = "config_mismatch"
            elif kind == "eval_recall" and _gold_checked(current) != _gold_checked(reference):
                skip_reason = "ruler_mismatch"
            else:
                compatible = True
                compared = True
                skip_reason = ""
        issues = _compare(kind, current, reference) if compared else []
        record = {
            "kind": kind,
            "checked_at": diag.now(),
            "compared": compared,
            "compatible": compatible,
            "skip_reason": skip_reason,
            "reference_ran_at": _ran_at(reference) if has_reference else "",
            "current_ran_at": _ran_at(current),
            "current_switches": current_switches,
            "reference_switches": reference_switches,
            "issues": issues,
            "thresholds": thresholds(),
        }
        with _LOCK:
            state = _read_json(state_path())
            kinds = state.get("kinds") if isinstance(state.get("kinds"), dict) else {}
            kinds = dict(kinds)
            kinds[kind] = record
            updated_at = diag.now()
            _write_json(state_path(), {"ok": True, "updated_at": updated_at, "kinds": kinds})
        if issues:
            try:
                from app import metrics

                metrics.record_eval_regression(kind, issues)
            except Exception:
                rt.logger.debug("eval regression alert failed", exc_info=True)
        return {"ok": True, **record}
    except Exception:
        rt.logger.warning("eval regression check failed for %s", kind, exc_info=True)
        return {"ok": False, "compared": False, "issues": []}


def summary() -> dict[str, Any]:
    """Compact guard state for the health report."""
    body = _read_json(state_path())
    raw = body.get("kinds") if isinstance(body.get("kinds"), dict) else {}
    kinds: dict[str, Any] = {}
    issues: list[dict[str, Any]] = []
    issue_count = 0
    updated_at = str(body.get("updated_at") or "")
    for kind, record in raw.items():
        if not isinstance(record, dict):
            continue
        found = record.get("issues") if isinstance(record.get("issues"), list) else []
        count = len(found)
        issue_count += count
        kinds[str(kind)] = {
            "checked_at": record.get("checked_at"),
            "compared": bool(record.get("compared")),
            "compatible": bool(record.get("compatible", record.get("compared", False))),
            "skip_reason": str(record.get("skip_reason") or ""),
            "reference_ran_at": record.get("reference_ran_at") or "",
            "current_ran_at": record.get("current_ran_at") or "",
            "issue_count": count,
            "issues": found,
        }
        if not updated_at:
            updated_at = str(record.get("checked_at") or "")
        for issue in found:
            if isinstance(issue, dict):
                issues.append({"eval": str(kind), **issue})
    return {
        "ok": True,
        "updated_at": updated_at,
        "issue_count": issue_count,
        "issues": issues,
        "kinds": kinds,
    }
