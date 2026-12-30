"""ONNX 观测：预热、健康、指标、评测归档与页面契约。"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import (
    ai_memory_mcp,
    audit_log,
    dashboard,
    health_report,
    injection_guard,
    local_rerank,
    metrics,
    onnx_eval,
    onnx_status,
    onnx_support,
    secret_store,
)
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from app.injection_guard import Detection


@pytest.fixture(autouse=True)
def clean_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_onnx_requests", {})
    monkeypatch.setattr(metrics, "_onnx_duration", {})
    monkeypatch.setattr(metrics, "_onnx_flagged", {})
    monkeypatch.setattr(local_rerank, "_WARMUP", {})
    monkeypatch.setattr(injection_guard, "_WARMUP", {})
    local_rerank.reset_service()
    injection_guard.reset_service()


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


def test_bounded_runner_stats_busy_timeout_and_error() -> None:
    runner = onnx_support.BoundedRunner("test-runner")
    assert runner.run(lambda: 7, timeout_ms=1000) == 7
    stats = runner.stats()
    assert stats["calls"] == 1 and stats["ok"] == 1
    assert stats["last_ms"] >= 0 and stats["avg_ms"] >= 0

    started = threading.Event()
    release = threading.Event()
    holder: dict[str, Any] = {}

    def block() -> str:
        started.set()
        release.wait(2)
        return "done"

    worker = threading.Thread(target=lambda: holder.update(v=runner.run(block, timeout_ms=1000)))
    worker.start()
    assert started.wait(1)
    assert runner.run(lambda: 1, timeout_ms=1000) is None
    assert runner.stats()["busy"] == 1
    release.set()
    worker.join(2)
    assert holder["v"] == "done"

    slow = threading.Event()

    def sleep_work() -> str:
        slow.wait(2)
        return "late"

    before = __import__("time").perf_counter()
    assert runner.run(sleep_work, timeout_ms=20) is None
    assert __import__("time").perf_counter() - before < 0.3
    assert runner.stats()["timeout"] == 1
    slow.set()
    second = onnx_support.BoundedRunner("error-runner")

    def boom() -> str:
        raise RuntimeError("x")

    assert second.run(boom, timeout_ms=1000) is None
    assert second.stats()["error"] == 1
    assert second.stats()["last_outcome"] == "error"


def test_bounded_runner_waits_for_busy_run() -> None:
    runner = onnx_support.BoundedRunner("wait-runner")
    started = threading.Event()
    release = threading.Event()

    def first() -> str:
        started.set()
        release.wait(2)
        return "first"

    holder: dict[str, Any] = {}
    worker = threading.Thread(target=lambda: holder.update(v=runner.run(first, timeout_ms=1000)))
    worker.start()
    assert started.wait(1)
    waiter: dict[str, Any] = {}
    second = threading.Thread(
        target=lambda: waiter.update(v=runner.run(lambda: "second", timeout_ms=1000, wait_ms=1000))
    )
    second.start()
    release.set()
    second.join(2)
    worker.join(2)
    assert waiter["v"] == "second"
    assert holder["v"] == "first"
    assert runner.stats()["busy"] == 0
    assert runner.stats()["ok"] == 2


def _ready_dir(path: Path, name: str = "model_int8.onnx") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("x", encoding="utf-8")
    (path / "tokenizer.json").write_text("{}", encoding="utf-8")
    return path


def test_local_rerank_warmup_disabled_missing_ok_and_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "ONNX_RERANK", False)
    view = local_rerank.warmup()
    assert view["enabled"] is False and view["loaded"] is False

    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "onnx")
    monkeypatch.setattr(rt, "ONNX_RERANK_DIR", str(tmp_path / "missing"))
    missing = local_rerank.warmup()
    assert missing["enabled"] is True
    assert missing["warmup"]["ok"] is False
    assert missing["warmup"]["error"] == "model_unavailable"

    folder = _ready_dir(tmp_path / "rerank")
    monkeypatch.setattr(rt, "ONNX_RERANK_DIR", str(folder))
    calls: list[list[str]] = []

    class FakeModel:
        name = "fake.onnx"

        def __init__(self, directory: Path, *, max_length: int, threads: int) -> None:
            self.directory = directory

        def score_pairs(self, query: str, docs: list[str]) -> list[float]:
            calls.append(list(docs))
            return [0.5 for _ in docs]

    monkeypatch.setattr(local_rerank, "RerankModel", FakeModel)
    result = local_rerank.warmup()
    assert result["warmup"]["ok"] is True
    assert result["loaded"] is True
    assert result["stats"]["calls"] >= 1
    assert calls and calls[0] == ["warmup"]

    local_rerank.reset_service()

    class Broken(FakeModel):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("bad")

    monkeypatch.setattr(local_rerank, "RerankModel", Broken)
    failed = local_rerank.warmup()
    assert failed["warmup"]["ok"] is False
    assert failed["warmup"]["error"] == "model_unavailable"


def test_injection_warmup_status_and_disabled_or_missing_are_soft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "INJECTION_WRITE", False)
    monkeypatch.setattr(rt, "INJECTION_SEARCH", False)
    monkeypatch.setattr(rt, "INJECTION_DIR", str(tmp_path))
    off = injection_guard.warmup()
    assert off["enabled"] is False and off["loaded"] is False

    monkeypatch.setattr(rt, "INJECTION_WRITE", True)
    monkeypatch.setattr(rt, "INJECTION_THRESHOLD", 0.4)
    monkeypatch.setattr(rt, "INJECTION_HIGH", 0.8)
    missing = injection_guard.warmup()
    assert missing["enabled_write"] is True and missing["enabled_search"] is False
    assert missing["warmup"]["ok"] is False
    assert missing["threshold"] == 0.4 and missing["high"] == 0.8

    folder = _ready_dir(tmp_path / "inject", "model_quantized.onnx")
    monkeypatch.setattr(rt, "INJECTION_DIR", str(folder))

    class FakeModel:
        name = "inject"

        def __init__(self, directory: Path, *, max_length: int, threads: int) -> None:
            self.directory = directory

        def detect_many(self, texts: list[str]) -> list[Any]:
            return [None for _ in texts]

    monkeypatch.setattr(injection_guard, "InjectionModel", FakeModel)
    ready = injection_guard.warmup()
    assert ready["ready"] is True and ready["loaded"] is True
    assert ready["warmup"]["ok"] is True
    assert ready["stats"]["calls"] >= 1


def test_startup_warmup_and_runtime_save_spawn_background_warmup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    event = threading.Event()
    monkeypatch.setattr(onnx_status, "warmup_all", lambda: event.set() or {})
    ai_memory_mcp._warmup_onnx_models()
    assert event.is_set()

    event.clear()

    def fail() -> Any:
        raise RuntimeError("warmup boom")

    monkeypatch.setattr(onnx_status, "warmup_all", fail)
    ai_memory_mcp._warmup_onnx_models()

    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
    try:
        store.save("runtime", "default", {"onnx_rerank": True}, {}, select=True)
    finally:
        store.close()
    event.clear()
    monkeypatch.setattr(onnx_status, "warmup_all", lambda: event.set() or {})
    applied, error = bg.apply_live_config("runtime")
    assert applied is True and error is None
    assert event.wait(2)


def test_warmup_all_swallows_module_failures_and_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> Any:
        raise RuntimeError("bad")

    monkeypatch.setattr(local_rerank, "warmup", boom)
    monkeypatch.setattr(injection_guard, "warmup", boom)
    with caplog.at_level("WARNING", logger="ai-memory-mcp"):
        result = onnx_status.warmup_all()
    assert result["rerank"]["enabled"] is False
    assert "onnx warmup failed" in caplog.text


def test_memory_health_and_health_report_include_onnx_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    monkeypatch.setattr(local_rerank, "status", lambda: {"enabled": True, "ready": True})
    monkeypatch.setattr(injection_guard, "status", lambda: {"enabled": False, "ready": False})
    monkeypatch.setattr("app.nli_guard.status", lambda: {"enabled": False, "ready": False})
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    payload = onnx_status.health_payload()
    assert payload == {
        "rerank": {"enabled": True, "ready": True},
        "injection": {"enabled": False, "ready": False},
        "nli": {"enabled": False, "ready": False},
        "enabled": True,
    }
    health = bg.memory_health()
    assert health["onnx"] == payload
    monkeypatch.setattr("app.graphiti_memory.enabled", lambda: False)
    monkeypatch.setattr("app.conflict_review.health_summary", lambda: {})
    assert health_report.build()["onnx"] == payload

    def fail() -> Any:
        raise RuntimeError("status down")

    monkeypatch.setattr(onnx_status, "health_payload", fail)
    assert health_report.build()["onnx"] == {"enabled": False}


def test_onnx_metrics_render_sorted_escaped_and_no_empty_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = metrics.render()
    assert "ai_memory_onnx_requests_total{" not in before
    assert "ai_memory_injection_flagged_total{" not in before
    assert "ai_memory_search_requests_total" in before
    metrics.record_onnx("injection", "ok", 12.5, tags={"stage": "search", "note": 'a"b\\c'})
    metrics.record_onnx("rerank", "busy", 0.0)
    metrics.record_onnx_flagged("write", "high")
    text = metrics.render()
    assert 'kind="rerank",outcome="busy"' in text
    assert 'kind="injection",outcome="ok",note="a\\"b\\\\c",stage="search"' in text
    assert "ai_memory_onnx_duration_seconds_count" in text
    assert 'ai_memory_injection_flagged_total{stage="write",risk="high"} 1' in text
    assert text.index('kind="injection"') < text.index('kind="rerank"')


def test_injection_record_metrics_only_on_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "history.sqlite"
    detection = Detection("high", 0.95, "fake")
    assert injection_guard.record(path, memory_id="m1", stage="write", detection=detection)
    assert metrics._onnx_flagged == {("write", "high"): 1}

    def fail(_path: Any) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(audit_log, "connect", fail)
    assert not injection_guard.record(path, memory_id="m2", stage="search", detection=detection)
    assert metrics._onnx_flagged == {("write", "high"): 1}


def test_onnx_eval_snapshot_reads_latest_history_and_handles_bad_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(local_rerank, "status", lambda: {"enabled": False})
    monkeypatch.setattr(injection_guard, "status", lambda: {"enabled": False})
    empty = onnx_eval.snapshot("rerank")
    assert empty["ok"] is True and empty["has_report"] is False and empty["history"] == []
    folder = tmp_path / "data" / "rerank"
    folder.mkdir(parents=True)
    (folder / "latest.json").write_text("{broken", encoding="utf-8")
    assert onnx_eval.snapshot("rerank")["has_report"] is False
    report = {"meta": {"ran_at": "now"}, "summary": {"recall": 1}, "results": [{"id": "m1"}]}
    (folder / "latest.json").write_text(json.dumps(report), encoding="utf-8")
    for index in range(60):
        (folder / f"rerank-{index:02d}.json").write_text(json.dumps(report), encoding="utf-8")
    (folder / "rerank-bad.json").write_text("oops", encoding="utf-8")
    view = onnx_eval.snapshot("rerank")
    assert view["has_report"] is True
    assert view["latest"]["meta"] == {"ran_at": "now"}
    assert len(view["history"]) <= 50 and len(view["history"]) >= 49
    assert view["history"][0]["file"] == "rerank-59.json"
    assert view["history"][-1]["file"] == "rerank-11.json"
    assert all("results" not in row for row in view["history"])
    assert list(view["history"][0]) == ["file", "meta", "summary"]


def test_onnx_eval_routes_get_only_and_project_token_denied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app import access_tokens

    monkeypatch.setattr(onnx_eval, "snapshot", lambda kind: {"ok": True, "kind": kind})
    assert dashboard.methods_for("/dashboard/rerank-eval") == "GET, OPTIONS"
    assert dashboard.methods_for("/dashboard/injection-eval") == "GET, POST, OPTIONS"
    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle("GET", "/dashboard/rerank-eval", {}, None, journal=journal)
    assert status == 200 and payload["kind"] == "rerank"
    status, payload = dashboard.handle(
        "GET", "/dashboard/injection-eval", {}, None, journal=journal
    )
    assert status == 200 and payload["kind"] == "injection"
    token = access_tokens._CURRENT.set(access_tokens.Grant("read", "project", "p1", "t"))
    try:
        status, payload = dashboard.handle(
            "GET", "/dashboard/rerank-eval", {}, None, journal=journal
        )
    finally:
        access_tokens._CURRENT.reset(token)
    assert status == 403 and payload["error"] == "forbidden"


def test_onnx_eval_diagnostics_page_contract() -> None:
    page = (Path(__file__).resolve().parents[1] / "web/src/pages/DiagnosticsPage.tsx").read_text(
        encoding="utf-8"
    )
    for text in (
        "重排评测",
        "注入评测",
        "开关",
        "模型就绪",
        "已加载",
        "预热",
        "调用 / 回退",
        "最近耗时",
        "平均耗时",
        "scripts/eval-rerank.py",
        "scripts/eval-injection.py",
        "逐题重排结果",
        "样例明细",
        "历次报告",
    ):
        assert text in page
    start = page.index("function OnnxEvalPanel")
    end = page.index("const REWRITE_MODE_LABEL", start)
    panel = page[start:end]
    assert "loadOnnxEval" in panel and "memory_add" not in panel
