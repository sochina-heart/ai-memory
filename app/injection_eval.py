"""Scheduled and manual ONNX injection sample-set evaluation.

Wraps `scripts/eval-injection.py` on the same clock pattern as the query-rewrite
evaluation. It reads and writes the same `data/injection/` reports as the
diagnostics page, never depends on the injection write/search switches, and
only records a failed schedule row when the model is missing or broken.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import onnx_eval, schedule_plan

_LOCK = threading.Lock()
_BUSY = False
_THREAD: threading.Thread | None = None
_LAST: dict[str, Any] = {"running": False, "error": "", "report": "", "meta": {}}
_CLI: Any = None


def directory() -> Path:
    return diag.directory("injection")


def state_path() -> Path:
    return directory() / "state.json"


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
        rt.logger.warning("injection eval state write failed", exc_info=True)


def _due(state: dict[str, str]) -> bool:
    last = _parse(state.get("last_finished") or "")
    if last is None:
        return True
    elapsed = (datetime.now().astimezone() - last).total_seconds()
    return elapsed >= schedule_plan.wait_seconds("injection_eval", rt.INJECTION_EVAL_INTERVAL)


def _alive() -> bool:
    return _BUSY or (_THREAD is not None and _THREAD.is_alive())


def running() -> bool:
    with _LOCK:
        return _alive()


def _mark_finished() -> None:
    with _LOCK:
        state = _read_state_unlocked()
        state["last_finished"] = _now()
        _write_state_unlocked(state)


def _cli() -> Any:
    global _CLI
    if _CLI is not None:
        return _CLI
    path = rt.ROOT / "scripts" / "eval-injection.py"
    if not path.is_file():
        path = Path(__file__).resolve().parent.parent / "scripts" / "eval-injection.py"
    spec = importlib.util.spec_from_file_location("ai_memory_eval_injection_cli", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("找不到 scripts/eval-injection.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CLI = module
    return module


def _record_result(result: dict[str, Any]) -> None:
    from app import schedule_state

    if result.get("ok"):
        summary = result.get("summary") or {}
        samples = summary.get("samples") or 0
        recall = float(summary.get("recall") or 0.0)
        false_positives = summary.get("false_positives") or 0
        text = (
            f"注入评测 {samples} 条"
            f" · 召回 {recall:.3f}"
            f" · 误报 {false_positives}/{summary.get('benign_total') or 0}"
        )
        schedule_state.record("injection_eval", text, ok=True, stats=summary)
    else:
        schedule_state.record(
            "injection_eval",
            str(result.get("error") or "注入评测失败")[:200],
            ok=False,
            stats={"error": str(result.get("error") or "")[:200]},
        )


def run() -> dict[str, Any]:
    """Run the sample-set evaluation once. Model failures become a failed result."""
    started = time.perf_counter()
    try:
        script = _cli()
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = script.run(
                model_dir="",
                threshold=float(getattr(rt, "INJECTION_THRESHOLD", 0.5)),
                high=float(getattr(rt, "INJECTION_HIGH", 0.9)),
                samples_path=None,
                report_path=None,
            )
    except Exception as exc:  # noqa: BLE001 - keep the service alive
        rt.logger.warning("injection eval failed: %s", type(exc).__name__, exc_info=True)
        return {"ok": False, "error": f"注入评测失败：{type(exc).__name__}"}
    if code != 0:
        detail = " ".join(stderr.getvalue().split())[:200]
        rt.logger.warning("injection eval unavailable: %s", detail or "failed")
        return {"ok": False, "error": detail or "注入评测失败（模型缺失或加载失败）"}
    body = diag.read_latest("injection")
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    summary = body.get("summary") if isinstance(body.get("summary"), dict) else {}
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    rt.logger.info(
        "injection eval done samples=%s recall=%s elapsed_ms=%.1f",
        summary.get("samples"),
        summary.get("recall"),
        elapsed_ms,
    )
    return {
        "ok": True,
        "report": str(directory() / "latest.json"),
        "meta": meta,
        "summary": summary,
    }


def snapshot() -> dict[str, Any]:
    """The injection archive plus schedule state; shares data/injection/ with the CLI."""
    archive = onnx_eval.snapshot("injection")
    with _LOCK:
        state = dict(_LAST)
    try:
        from app import schedule_state

        history = schedule_state.snapshot().get("injection_eval", [])
    except Exception:
        rt.logger.debug("injection eval history read failed", exc_info=True)
        history = []
    return {
        **archive,
        "running": bool(state.get("running")),
        "error": str(state.get("error") or ""),
        "report": str(state.get("report") or ""),
        "enabled": bool(rt.INJECTION_EVAL),
        "interval": int(rt.INJECTION_EVAL_INTERVAL),
        "schedule_history": history,
        "last": history[0] if history else None,
    }


def _worker() -> None:
    global _BUSY
    try:
        result = run()
        with _LOCK:
            if result.get("ok"):
                _LAST["error"] = ""
                _LAST["report"] = str(result.get("report") or "")
                _LAST["meta"] = result.get("meta") or {}
            else:
                _LAST["error"] = str(result.get("error") or "注入评测失败")
        _record_result(result)
    except Exception as exc:  # noqa: BLE001 - keep the worker from dying silently
        rt.logger.exception("injection eval failed")
        with _LOCK:
            _LAST["error"] = f"注入评测失败：{type(exc).__name__}"
        _record_result({"ok": False, "error": type(exc).__name__})
    finally:
        _mark_finished()
        with _LOCK:
            _BUSY = False
            _LAST["running"] = False


def start() -> dict[str, Any]:
    global _BUSY, _THREAD
    with _LOCK:
        if _alive():
            return {"ok": False, "error": "注入评测进行中"}
        _BUSY = True
        _LAST.update({"running": True, "error": ""})
        thread = threading.Thread(target=_worker, name="ai-memory-injection-eval", daemon=True)
        _THREAD = thread
        try:
            thread.start()
        except Exception:
            _BUSY = False
            _LAST["running"] = False
            raise
    return {"ok": True, "text": "注入评测已开始"}


def maybe_due() -> None:
    if not bool(getattr(rt, "INJECTION_EVAL", False)):
        return
    if _alive():
        return
    with _LOCK:
        state = _read_state_unlocked()
    if not _due(state):
        return
    result = start()
    if result.get("ok"):
        return
    error = str(result.get("error") or "注入评测启动失败")
    if error == "注入评测进行中":
        return
    _record_result({"ok": False, "error": error})
    _mark_finished()
