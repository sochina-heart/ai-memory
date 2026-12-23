"""注入评测定时任务、页面接口、失败处理与配置开关。"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import (
    dashboard,
    injection_eval,
    injection_guard,
    schedule_plan,
    schedule_state,
    scheduler,
    secret_store,
)
from app.activity import ActivityLog

ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_LAST = {"running": False, "error": "", "report": "", "meta": {}}


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def _join() -> None:
    thread = injection_eval._THREAD
    if thread is not None:
        thread.join(10.0)
        assert not thread.is_alive()


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(injection_eval, "_BUSY", False)
    monkeypatch.setattr(injection_eval, "_THREAD", None)
    monkeypatch.setattr(injection_eval, "_LAST", dict(_DEFAULT_LAST))
    monkeypatch.setattr(injection_eval, "_CLI", None)
    monkeypatch.setattr(injection_guard, "status", lambda: {"enabled": False})
    yield
    _join()


@pytest.fixture()
def live_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    yield
    os.environ.clear()
    os.environ.update(saved_env)
    for name, value in saved_globals.items():
        setattr(rt, name, value)


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


class _Cli:
    def __init__(
        self,
        *,
        code: int = 0,
        error: str = "",
        summary: dict[str, Any] | None = None,
        write_report: bool = True,
        release: threading.Event | None = None,
        entered: threading.Event | None = None,
    ) -> None:
        self.code = code
        self.error = error
        self.summary = summary or {
            "samples": 12,
            "recall": 0.75,
            "false_positives": 2,
            "benign_total": 8,
        }
        self.write_report = write_report
        self.release = release
        self.entered = entered
        self.calls: list[dict[str, Any]] = []

    def run(self, **kwargs: Any) -> int:
        self.calls.append(kwargs)
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            assert self.release.wait(10.0)
        if self.code != 0:
            if self.error:
                print(self.error, file=sys.stderr)
            return self.code
        if self.write_report:
            folder = injection_eval.directory()
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "latest.json").write_text(
                json.dumps(
                    {
                        "meta": {"ran_at": "2026-12-21T00:00:00+08:00"},
                        "summary": self.summary,
                        "samples": [],
                    },
                ),
                encoding="utf-8",
            )
        return 0


def test_runtime_defaults_bounds_hot_save_and_config_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    for key in (
        "AI_MEMORY_INJECTION_EVAL",
        "AI_MEMORY_INJECTION_EVAL_INTERVAL",
        "AI_MEMORY_INJECTION_WRITE",
        "AI_MEMORY_INJECTION_SEARCH",
    ):
        monkeypatch.delenv(key, raising=False)
    rt.reload_operator_switches()
    assert rt.INJECTION_EVAL is False
    assert rt.INJECTION_EVAL_INTERVAL == 86400
    assert rt.INJECTION_WRITE is False and rt.INJECTION_SEARCH is False

    fields = {item.name: item for item in secret_store.KINDS["runtime"].public}
    for name in ("injection_eval", "injection_eval_interval"):
        assert name in fields
    assert fields["injection_eval"].optional is True
    interval = fields["injection_eval_interval"]
    assert (interval.low, interval.high, interval.input) == (3600, 31622400, "int")

    monkeypatch.setenv("AI_MEMORY_INJECTION_EVAL", "1")
    monkeypatch.setenv("AI_MEMORY_INJECTION_EVAL_INTERVAL", "7200")
    rt.reload_operator_switches()
    assert rt.INJECTION_EVAL is True and rt.INJECTION_EVAL_INTERVAL == 7200

    # Saving the runtime profile applies without touching injection write/search.
    monkeypatch.delenv("AI_MEMORY_INJECTION_EVAL", raising=False)
    monkeypatch.delenv("AI_MEMORY_INJECTION_EVAL_INTERVAL", raising=False)
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "runtime",
            "default",
            {"injection_eval": True, "injection_eval_interval": 7200},
            {},
            select=True,
        )
        assert bg.apply_live_config("runtime") == (True, None)
    finally:
        store.close()
    assert rt.INJECTION_EVAL is True and rt.INJECTION_EVAL_INTERVAL == 7200
    assert rt.INJECTION_WRITE is False and rt.INJECTION_SEARCH is False


def test_schedule_page_lists_job_and_job_maps() -> None:
    status, payload = dashboard._schedules_read()
    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "injection_eval")
    assert job["label"] == "注入评测"
    assert job["group"] == "测评"
    assert job["switch"] == "injection_eval"
    assert [field["name"] for field in job["fields"]] == ["injection_eval_interval"]
    assert job["values"] == {"injection_eval_interval": rt.INJECTION_EVAL_INTERVAL}
    assert "injection_eval" in scheduler.JOBS
    assert "injection_eval" in {key for key, _label, _group in schedule_state.JOBS}
    assert "injection_eval" in schedule_state._JOB_KEYS
    assert schedule_plan.stagger_seconds("injection_eval") == 11400.0
    assert "injection_eval" in schedule_plan.PRIORITY


def test_maybe_due_respects_off_interval_and_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[bool] = []
    monkeypatch.setattr(injection_eval, "start", lambda: started.append(True) or {"ok": True})
    monkeypatch.setattr(rt, "INJECTION_EVAL", False)
    injection_eval.maybe_due()
    assert started == []

    monkeypatch.setattr(rt, "INJECTION_EVAL", True)
    monkeypatch.setattr(rt, "INJECTION_EVAL_INTERVAL", 3600)
    state_path = injection_eval.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"last_finished": injection_eval._now()}) + "\n", encoding="utf-8"
    )
    injection_eval.maybe_due()
    assert started == []

    old = (datetime.now().astimezone() - timedelta(hours=6)).isoformat(timespec="seconds")
    state_path.write_text(json.dumps({"last_finished": old}) + "\n", encoding="utf-8")
    monkeypatch.setattr(injection_eval, "_BUSY", True)
    injection_eval.maybe_due()
    assert started == []

    monkeypatch.setattr(injection_eval, "_BUSY", False)
    injection_eval.maybe_due()
    assert started == [True]


def test_dashboard_get_and_post_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = injection_eval.directory()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "latest.json").write_text(
        json.dumps({"meta": {"ran_at": "now"}, "summary": {"samples": 3}, "samples": []}),
        encoding="utf-8",
    )
    schedule_state.record(
        "injection_eval",
        "注入评测 3 条 · 召回 0.900 · 误报 0/2",
        ok=True,
        stats={"samples": 3},
        path=rt.BACKUP_HISTORY_DB,
    )
    monkeypatch.setattr(rt, "INJECTION_EVAL", True)
    monkeypatch.setattr(rt, "INJECTION_EVAL_INTERVAL", 7200)
    journal = _journal(tmp_path)
    status, view = dashboard.handle("GET", "/dashboard/injection-eval", {}, None, journal=journal)
    assert status == 200
    for key in (
        "kind",
        "status",
        "directory",
        "has_report",
        "latest",
        "history",
        "running",
        "error",
        "enabled",
        "interval",
        "schedule_history",
        "last",
    ):
        assert key in view
    assert view["kind"] == "injection" and view["has_report"] is True
    assert view["enabled"] is True and view["interval"] == 7200
    assert view["last"]["ok"] is True and view["schedule_history"]

    monkeypatch.setattr(injection_eval, "start", lambda: {"ok": True, "text": "注入评测已开始"})
    status, ran = dashboard.handle(
        "POST", "/dashboard/injection-eval", {}, {"action": "run"}, journal=journal
    )
    assert status == 200 and ran["ok"] is True and ran["text"] == "注入评测已开始"

    monkeypatch.setattr(injection_eval, "start", lambda: {"ok": False, "error": "注入评测进行中"})
    status, busy = dashboard.handle(
        "POST", "/dashboard/injection-eval", {}, {"action": "run"}, journal=journal
    )
    assert status == 409 and busy["ok"] is False and busy["error"] == "注入评测进行中"

    captured: dict[str, Any] = {}

    def fake_config(body: Any) -> tuple[int, dict[str, Any]]:
        captured.update(body)
        return 200, {"ok": True, "restart_required": False}

    monkeypatch.setattr(dashboard, "_schedules_config", fake_config)
    status, saved = dashboard.handle(
        "POST",
        "/dashboard/injection-eval",
        {},
        {"action": "save", "values": {"injection_eval_interval": 3600}},
        journal=journal,
    )
    assert status == 200 and saved["ok"] is True
    assert captured == {
        "key": "injection_eval",
        "values": {"injection_eval_interval": 3600},
    }
    status, bad = dashboard.handle(
        "POST", "/dashboard/injection-eval", {}, {"action": "bogus"}, journal=journal
    )
    assert status == 400 and bad["ok"] is False
    assert dashboard.methods_for("/dashboard/injection-eval") == "GET, POST, OPTIONS"


def test_diagnostics_page_contract_for_injection_panel() -> None:
    page = (ROOT / "web" / "src" / "pages" / "DiagnosticsPage.tsx").read_text(encoding="utf-8")
    for text in (
        "运行注入评测",
        "评测中…",
        "startInjectionEval",
        "usePoll(kind === 'injection' ? view?.running : undefined",
        "注入评测",
        "loadOnnxEval",
    ):
        assert text in page
    start = page.index("function OnnxEvalPanel")
    end = page.index("const REWRITE_MODE_LABEL", start)
    panel = page[start:end]
    assert "memory_add" not in panel and "addMemory" not in panel


@pytest.mark.parametrize(
    ("code", "error", "expected"),
    [(1, "模型目录缺失", "模型目录缺失"), (2, "", "注入评测失败（模型缺失或加载失败）")],
)
def test_run_reports_script_failure_without_raising(
    code: int, error: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(injection_eval, "_CLI", _Cli(code=code, error=error))
    result = injection_eval.run()
    assert result["ok"] is False
    assert expected in result["error"]


def test_run_handles_script_exception_and_worker_records_failed_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Boom:
        def run(self, **kwargs: Any) -> int:
            raise RuntimeError("model load failed")

    monkeypatch.setattr(injection_eval, "_CLI", Boom())
    result = injection_eval.run()
    assert result == {"ok": False, "error": "注入评测失败：RuntimeError"}

    monkeypatch.setattr(injection_eval, "run", lambda: {"ok": False, "error": "模型目录缺失"})
    started = injection_eval.start()
    assert started["ok"] is True
    _join()
    assert injection_eval._LAST["error"] == "模型目录缺失"
    assert injection_eval._LAST["running"] is False
    state = json.loads(injection_eval.state_path().read_text(encoding="utf-8"))
    assert state["last_finished"]
    rows = schedule_state.snapshot()["injection_eval"]
    assert rows and rows[0]["ok"] is False
    assert "模型目录缺失" in rows[0]["text"]


def test_run_success_worker_writes_report_summary_schedule_and_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    entered = threading.Event()
    fake = _Cli(release=release, entered=entered)
    monkeypatch.setattr(injection_eval, "_CLI", fake)
    started = injection_eval.start()
    assert started == {"ok": True, "text": "注入评测已开始"}
    assert entered.wait(2.0)
    assert injection_eval.running() is True
    again = injection_eval.start()
    assert again["ok"] is False and "注入评测进行中" in again["error"]
    release.set()
    _join()
    assert injection_eval._LAST["running"] is False
    assert injection_eval._LAST["error"] == ""
    assert fake.calls and "model_dir" in fake.calls[0]
    assert fake.calls[0]["threshold"] == float(rt.INJECTION_THRESHOLD)
    assert fake.calls[0]["high"] == float(rt.INJECTION_HIGH)
    rows = schedule_state.snapshot()["injection_eval"]
    assert rows and rows[0]["ok"] is True
    text = rows[0]["text"]
    assert "注入评测 12 条" in text
    assert "召回 0.750" in text
    assert "误报 2/8" in text
    assert rows[0]["stats"] == fake.summary
    state = json.loads(injection_eval.state_path().read_text(encoding="utf-8"))
    assert state["last_finished"]
    assert injection_eval._LAST["report"].endswith("latest.json")
