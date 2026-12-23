"""Shared lifecycle for scheduled advisory background tasks.

Advisory diagnostics share one shape: a default-off scheduled task that scans
the store, writes archived JSON reports under `data/<dir>/`, remembers seen
signatures in `state.json`, runs one pass at a time on a daemon thread,
exposes a snapshot for the dashboard, and records each pass in
`schedule_state`. Domain modules supply only the pass function, labels and
record formatting; this module owns files, locking, timers and report archiving.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import ai_diagnostics as diag
from app import ai_memory_runtime as rt
from app import schedule_plan

_REPORT_LOCK = threading.Lock()


def now_text() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_stamp(stamp: str) -> datetime | None:
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.astimezone()
    return parsed


def read_json(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


class AdvisoryTask:
    """One advisory background task: report archive, state, thread and clock."""

    def __init__(
        self,
        *,
        job: str,
        directory_name: str,
        report_prefix: str,
        flag_attr: str,
        interval_attr: str,
        limit_attr: str,
        run_fn: Callable[[], dict[str, Any]],
        record_fn: Callable[[dict[str, Any]], None],
        failure_text: str,
        started_text: str,
        busy_text: str,
        items_key: str = "items",
        failures_key: str = "failures",
        seen_max: int = 5000,
        needs_qdrant: bool = True,
    ) -> None:
        self.job = job
        self.directory_name = directory_name
        self.report_prefix = report_prefix
        self.flag_attr = flag_attr
        self.interval_attr = interval_attr
        self.limit_attr = limit_attr
        self.run_fn = run_fn
        self.record_fn = record_fn
        self.failure_text = failure_text
        self.started_text = started_text
        self.busy_text = busy_text
        self.items_key = items_key
        self.failures_key = failures_key
        self.seen_max = seen_max
        self.needs_qdrant = needs_qdrant
        self._lock = threading.Lock()
        self._busy = False
        self._thread: threading.Thread | None = None
        self._last: dict[str, Any] = {"running": False, "error": "", "report": "", "meta": {}}

    # -- files -------------------------------------------------------------
    def directory(self) -> Path:
        return diag.directory(self.directory_name)

    def latest_path(self) -> Path:
        return self.directory() / "latest.json"

    def _state_path(self) -> Path:
        return self.directory() / "state.json"

    def _archive_paths(self) -> list[Path]:
        try:
            files = [
                path
                for path in self.directory().glob(f"{self.report_prefix}-*.json")
                if path.is_file()
            ]
        except OSError:
            files = []
        return sorted(files, key=lambda path: path.name, reverse=True)

    def overall_report_paths(self) -> list[Path]:
        paths: list[Path] = []
        if self.latest_path().is_file():
            paths.append(self.latest_path())
        paths.extend(self._archive_paths())
        return paths

    def reports(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for path in self.overall_report_paths():
            body = read_json(path)
            if not body:
                continue
            meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
            items = body.get(self.items_key)
            rows.append(
                {
                    "name": path.name,
                    "ran_at": meta.get("ran_at"),
                    self.items_key: len(items) if isinstance(items, list) else 0,
                    "latest": path.name == "latest.json",
                }
            )
        return rows

    def report_path(self, name: str | None) -> Path | None:
        wanted = (name or "").strip()
        if not wanted or wanted == "latest.json":
            return self.latest_path() if self.latest_path().is_file() else None
        if Path(wanted).name != wanted:
            return None
        folder = self.directory()
        candidate = folder / wanted
        try:
            resolved = candidate.resolve()
            if resolved.parent != folder.resolve() or not resolved.is_file():
                return None
        except OSError:
            return None
        return candidate

    def write_report(self, report: dict[str, Any]) -> Path | None:
        root = self.directory()
        try:
            with _REPORT_LOCK:
                root.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
                path = root / f"{self.report_prefix}-{stamp}.json"
                suffix = 2
                while path.exists():
                    path = root / f"{self.report_prefix}-{stamp}-{suffix}.json"
                    suffix += 1
                path.write_text(payload, encoding="utf-8")
                temporary = self.latest_path().with_suffix(".json.tmp")
                temporary.write_text(payload, encoding="utf-8")
                temporary.replace(self.latest_path())
        except OSError:
            rt.logger.warning("%s report write failed", self.job, exc_info=True)
            return None
        return path

    # -- seen state --------------------------------------------------------
    def read_state(self) -> dict[str, Any]:
        body = read_json(self._state_path())
        finished = body.get("last_finished")
        seen = body.get("seen")
        clean = (
            {str(key): str(value) for key, value in seen.items()} if isinstance(seen, dict) else {}
        )
        return {"last_finished": finished if isinstance(finished, str) else "", "seen": clean}

    def write_state(self, state: dict[str, Any]) -> None:
        path = self._state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)
        except OSError:
            rt.logger.warning("%s state write failed", self.job, exc_info=True)

    def _mark_finished(self) -> None:
        with self._lock:
            state = self.read_state()
            state["last_finished"] = now_text()
            self.write_state(state)

    # -- clock and thread --------------------------------------------------
    def _alive(self) -> bool:
        return self._busy or (self._thread is not None and self._thread.is_alive())

    def _due(self, state: dict[str, Any]) -> bool:
        last = parse_stamp(str(state.get("last_finished") or ""))
        if last is None:
            return True
        elapsed = (datetime.now().astimezone() - last).total_seconds()
        return elapsed >= schedule_plan.wait_seconds(
            self.job, float(getattr(rt, self.interval_attr, 86400))
        )

    def running(self) -> bool:
        with self._lock:
            return self._alive()

    def _worker(self) -> None:
        try:
            result = self.run_fn()
            with self._lock:
                if result.get("ok"):
                    self._last["error"] = ""
                    self._last["report"] = str(result.get("report") or "")
                    self._last["meta"] = result.get("meta") or {}
                else:
                    self._last["error"] = str(result.get("error") or self.failure_text)
            self.record_fn(result)
        except Exception as exc:  # noqa: BLE001 - keep the worker from dying silently
            rt.logger.exception("%s failed", self.job)
            with self._lock:
                self._last["error"] = f"{self.failure_text}：{type(exc).__name__}"
            self.record_fn({"ok": False, "error": type(exc).__name__})
        finally:
            self._mark_finished()
            with self._lock:
                self._busy = False
                self._last["running"] = False

    def maybe_due(self) -> None:
        """Clock entry. Off, busy, or still inside the interval does nothing."""
        if not bool(getattr(rt, self.flag_attr, False)):
            return
        if self._alive():
            return
        with self._lock:
            state = self.read_state()
        if not self._due(state):
            return
        result = self.start()
        if result.get("ok"):
            return
        error = str(result.get("error") or self.failure_text)
        if error == self.busy_text:
            return
        self.record_fn({"ok": False, "error": error})
        self._mark_finished()

    def start(self) -> dict[str, Any]:
        if self.needs_qdrant and rt.QDRANT_CLIENT is None:
            return {"ok": False, "error": f"{self.job} requires Qdrant"}
        with self._lock:
            if self._busy:
                return {"ok": False, "error": self.busy_text}
            self._busy = True
            self._last.update({"running": True, "error": ""})
            thread = threading.Thread(
                target=self._worker,
                name=f"ai-memory-{self.job.replace('_', '-')}",
                daemon=True,
            )
            self._thread = thread
            try:
                thread.start()
            except Exception:
                self._busy = False
                self._last["running"] = False
                raise
        return {"ok": True, "text": self.started_text, "snapshot": self.snapshot()}

    # -- dashboard snapshot ------------------------------------------------
    def snapshot(self, report_name: str | None = None) -> dict[str, Any]:
        """Latest (or one archived) report plus live state and schedule history."""
        report = (report_name or "").strip()
        selected = report or "latest.json"
        path = self.report_path(selected) if report else self.latest_path()
        body = read_json(path) if path is not None else {}
        report_error = "没有这份报告" if report and path is None else ""
        with self._lock:
            state = dict(self._last)
        try:
            from app import schedule_state

            history = schedule_state.snapshot().get(self.job, [])
        except Exception:
            rt.logger.debug("%s history read failed", self.job, exc_info=True)
            history = []
        latest_body = read_json(self.latest_path())
        if report and isinstance(body.get("meta"), dict):
            meta = body.get("meta")
        elif isinstance(latest_body.get("meta"), dict):
            meta = latest_body.get("meta")
        else:
            meta = state.get("meta") or {}
        items = body.get(self.items_key)
        failures = body.get(self.failures_key)
        return {
            "running": bool(state.get("running")),
            "error": str(state.get("error") or ""),
            "report": str(state.get("report") or ""),
            "meta": meta,
            self.items_key: items if isinstance(items, list) else [],
            self.failures_key: failures if isinstance(failures, list) else [],
            "reports": self.reports(),
            "selected_report": selected if report and path is not None else "",
            "report_error": report_error,
            "enabled": bool(getattr(rt, self.flag_attr, False)),
            "interval": int(getattr(rt, self.interval_attr, 0)),
            "limit": int(getattr(rt, self.limit_attr, 0)),
            "history": history,
        }


def elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 1)
