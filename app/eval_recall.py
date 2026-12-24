"""Scheduled and manual recall checks against a frozen question file.

The question writer and the scorer live in scripts/eval-recall.py. This module
only decides when to call them, keeps the files under data/, and records one
schedule row. A clock tick reruns the saved questions. It does not call the
chat model. Generating a new set is a button on the system page.
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import schedule_plan

_SEED = 20261212
_TOP_K = 5
_MODE = "hybrid"
_LOCK = threading.Lock()
_BUSY = False
_PHASE = "idle"
_THREAD: threading.Thread | None = None
_CLI: Any = None

_QUESTION_KEYS = (
    "generated_at",
    "collection",
    "points",
    "seed",
    "limit",
    "embed_model",
    "llm_model",
    "llm_profile",
    "overlap_violations",
)
_REPORT_KEYS = (
    "ran_at",
    "collection",
    "points_live",
    "embed_model",
    "llm_model",
    "query_rewrite",
    "query_rewrite_mode",
    "onnx_rerank",
    "rerank_provider",
    "mode",
    "limit",
    "queries",
    "answered",
    "gold_checked",
    "gold_invalid",
    "gold_followed",
    "gold_project_stale",
    "recall_at_5",
    "top1",
    "misses",
    "median_ms",
    "p99_ms",
    "abstain_queries",
    "abstain_empty",
    "abstain_failed",
    "overlap_violations",
)


def directory() -> Path:
    raw = os.getenv("AI_MEMORY_EVAL_DIR", "").strip()
    return Path(raw) if raw else rt.ROOT / "data"


def questions_path() -> Path:
    return directory() / "eval-questions.json"


def report_path() -> Path:
    return directory() / "eval-recall-report.json"


def _state_path() -> Path:
    return directory() / "eval-recall-state.json"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _parse(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def _blank_state() -> dict[str, str]:
    return {"last_finished": ""}


def _read_unlocked() -> dict[str, str]:
    path = _state_path()
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _blank_state()
    if not isinstance(body, dict):
        return _blank_state()
    finished = body.get("last_finished")
    return {"last_finished": finished if isinstance(finished, str) else ""}


def _write_unlocked(state: dict[str, str]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _alive() -> bool:
    return _BUSY or (_THREAD is not None and _THREAD.is_alive())


def _due(state: dict[str, str]) -> bool:
    last = _parse(state.get("last_finished") or "")
    if last is None:
        return True
    elapsed = (datetime.now().astimezone() - last).total_seconds()
    return elapsed >= schedule_plan.wait_seconds("eval_recall", rt.EVAL_RECALL_INTERVAL)


def _load(path: Path) -> dict[str, Any] | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _pick(body: dict[str, Any] | None, keys: tuple[str, ...]) -> dict[str, Any] | None:
    if body is None:
        return None
    picked = {key: body[key] for key in keys if key in body}
    return picked or None


def _question_view() -> dict[str, Any] | None:
    body = _load(questions_path())
    view = _pick(body, _QUESTION_KEYS)
    if view is None or body is None:
        return None
    items = body.get("items")
    view["count"] = len(items) if isinstance(items, list) else 0
    return view


def _report_view() -> dict[str, Any] | None:
    return _pick(_load(report_path()), _REPORT_KEYS)


def snapshot() -> dict[str, Any]:
    """Page view. Question text and per-hit rows stay in the files."""
    with _LOCK:
        running = _alive()
        phase = _PHASE if running else "idle"
    from app import eval_feedback

    try:
        feedback = eval_feedback.snapshot()
    except Exception:
        rt.logger.exception("eval feedback snapshot failed")
        feedback = {"count": 0, "report": None}
    return {
        "running": running,
        "phase": phase,
        "questions": _question_view(),
        "report": _report_view(),
        "feedback": feedback,
    }


def _cli():
    global _CLI
    if _CLI is not None:
        return _CLI
    path = rt.ROOT / "scripts" / "eval-recall.py"
    spec = importlib.util.spec_from_file_location("ai_memory_eval_recall_cli", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("找不到 scripts/eval-recall.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CLI = module
    return module


def _finish(ok: bool, text: str, stats: dict[str, Any] | None, *, arm: bool) -> None:
    """Record the pass. Only a scoring pass moves the next clock tick."""
    from app import schedule_state

    schedule_state.record("eval_recall", text, ok=ok, stats=stats)
    if not arm:
        return
    with _LOCK:
        state = _read_unlocked()
        state["last_finished"] = _now()
        _write_unlocked(state)


def _score_text(report: dict[str, Any]) -> str:
    recall = report.get("recall_at_5")
    top1 = report.get("top1")
    misses = report.get("misses")
    try:
        return f"recall@5 {float(recall):.3f} · top1 {float(top1):.3f} · 未命中 {int(misses)}"
    except (TypeError, ValueError):
        return "测评完成"


def _run_generate() -> None:
    code = _cli().generate(int(rt.EVAL_RECALL_QUESTIONS), _SEED, questions_path())
    view = _question_view() or {}
    if code != 0 or not view:
        _finish(False, "造题失败，详见日志", None, arm=False)
        return
    overlap = view.get("overlap_violations") or 0
    from app import eval_archive

    eval_archive.archive_questions()
    _finish(
        True,
        f"造题 {view.get('count') or 0} 条 · 抄原文超限 {overlap}",
        {"count": view.get("count") or 0, "overlap_violations": overlap},
        arm=False,
    )


def _run_score() -> None:
    previous = _load(report_path())
    code = _cli().run(questions_path(), report_path(), _TOP_K, _MODE)
    report = _report_view()
    if code != 0 or report is None:
        _finish(False, "测评失败，详见日志", None, arm=True)
        return
    stats = {
        key: report[key]
        for key in ("recall_at_5", "top1", "misses", "queries", "p99_ms")
        if key in report
    }
    try:
        from app import eval_regression

        eval_regression.check("eval_recall", report, previous)
    except Exception:
        rt.logger.warning("eval recall regression check failed", exc_info=True)
    from app import eval_archive

    eval_archive.archive_run()
    try:
        from app import eval_feedback

        eval_feedback.score()
    except Exception:
        rt.logger.exception("eval feedback score failed")
    _finish(True, _score_text(report), stats, arm=True)


def _worker(phase: str) -> None:
    global _BUSY
    try:
        if phase == "generate":
            _run_generate()
        else:
            _run_score()
    except Exception:
        rt.logger.exception("eval recall %s failed", phase)
        try:
            text = "造题失败，详见日志" if phase == "generate" else "测评失败，详见日志"
            _finish(False, text, None, arm=phase == "run")
        except Exception:
            rt.logger.exception("eval recall result was not recorded")
    finally:
        with _LOCK:
            _BUSY = False


def start(phase: str) -> dict[str, Any]:
    """Start one pass on a background thread. The caller does not wait for it."""
    global _BUSY, _PHASE, _THREAD
    if phase not in {"run", "generate"}:
        return {"ok": False, "error": "未知动作"}
    if phase == "run" and not questions_path().is_file():
        from app import schedule_state

        schedule_state.record("eval_recall", "还没有题面，先造题", ok=False)
        return {"ok": False, "error": "还没有题面，先造题"}
    with _LOCK:
        if _alive():
            return {"ok": False, "error": "测评进行中"}
        _BUSY = True
        _PHASE = phase
        thread = threading.Thread(
            target=_worker,
            args=(phase,),
            name="ai-memory-eval",
            daemon=True,
        )
        _THREAD = thread
        try:
            thread.start()
        except Exception:
            _BUSY = False
            _PHASE = "idle"
            raise
    text = "造题已开始" if phase == "generate" else "测评已开始"
    return {"ok": True, "text": text}


def _note_missing() -> None:
    from app import schedule_state

    with _LOCK:
        state = _read_unlocked()
        if not _due(state) or _alive():
            return
        state["last_finished"] = _now()
        _write_unlocked(state)
    schedule_state.record("eval_recall", "还没有题面，先造题", ok=False)


def maybe_due() -> None:
    """Clock entry. Off, busy, or still inside the interval does nothing."""
    if not rt.EVAL_RECALL:
        return
    if _alive():
        return
    with _LOCK:
        state = _read_unlocked()
    if not _due(state):
        return
    if not questions_path().is_file():
        _note_missing()
        return
    start("run")
