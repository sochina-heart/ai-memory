"""失败路径日志：错误码尾缀、写锁、鉴权限流、debug 兜底、日志级别与热加载（2026-12-13 待生成清单）。

用 caplog 断言，不连真 Qdrant，不调模型。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_mcp, backup, distill_nats, http_limits
from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from tests.test_http_limits import EchoApp, http_scope, run, status_of

# 复用配置库与热加载夹具（临时密钥库，结束后还原环境与全局量）。
from tests.test_runtime_switches import _store, live  # noqa: F401

LOG = "ai-memory-mcp"


@pytest.fixture(autouse=True)
def reset_reject_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """鉴权日志按秒折叠，用例之间重置滑动窗口，避免互相抑制。"""
    monkeypatch.setattr(http_limits, "_reject_log", {"at": 0.0, "muted": 0})


@pytest.fixture()
def runtime_reset(request: pytest.FixtureRequest) -> None:
    """转用配置模块的热加载夹具，还原环境变量与模块全局量。"""
    request.getfixturevalue("live")


# --- 一、工具调用行的错误码 -----------------------------------------------


def test_finish_appends_error_code_for_failures(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger=LOG):
        rt._finish({"ok": False, "error": "memory store is busy, retry shortly"}, 0.0, "memory_add")
    assert "error=memory store is busy, retry shortly" in caplog.text


@pytest.mark.parametrize("payload", [{"ok": True, "count": 2}, {"count": 2}])
def test_finish_does_not_append_error_for_success(
    caplog: pytest.LogCaptureFixture, payload: dict[str, Any]
) -> None:
    with caplog.at_level(logging.INFO, logger=LOG):
        rt._finish(payload, 0.0, "memory_search")
    assert "error=" not in caplog.text


@pytest.mark.parametrize("error", ["line1\nline2", "x" * 500])
def test_log_error_keeps_one_line_and_caps_length(
    caplog: pytest.LogCaptureFixture, error: str
) -> None:
    with caplog.at_level(logging.INFO, logger=LOG):
        rt._finish({"ok": False, "error": error}, 0.0, "memory_add")
    record = next(record for record in caplog.records if "error=" in record.message)
    assert "\n" not in record.message
    suffix = record.message.split(" error=", 1)[1]
    assert len(suffix) <= 200


@pytest.mark.parametrize("error", [None, ""])
def test_finish_without_error_text_has_no_error_suffix(
    caplog: pytest.LogCaptureFixture, error: str | None
) -> None:
    with caplog.at_level(logging.INFO, logger=LOG):
        rt._finish({"ok": False, "error": error}, 0.0, "memory_add")
    assert "error=" not in caplog.text


# --- 二、写锁 -------------------------------------------------------------


def test_write_lock_free_is_silent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lock = threading.Lock()
    monkeypatch.setattr(rt, "WRITE_LOCK", lock)
    monkeypatch.setattr(rt, "WRITE_LOCK_WARN_S", 5.0)
    with caplog.at_level(logging.WARNING, logger=LOG):
        assert rt._acquire_write_lock("free") is True
    lock.release()
    assert "write lock" not in caplog.text


def test_write_lock_slow_waits_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lock = threading.Lock()
    monkeypatch.setattr(rt, "WRITE_LOCK", lock)
    monkeypatch.setattr(rt, "WRITE_LOCK_WARN_S", 0.02)
    monkeypatch.setattr(rt, "WRITE_LOCK_TIMEOUT", 1.0)
    held = threading.Event()

    def holder() -> None:
        lock.acquire()
        held.set()
        time.sleep(0.1)  # 短于 TIMEOUT、长于 WARN_S
        lock.release()

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(1)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert rt._acquire_write_lock("scope") is True
        assert "write lock slow scope=scope" in caplog.text
        assert "waited=" in caplog.text
    finally:
        thread.join(2)


def test_write_lock_timeout_returns_false_and_memory_add_stays_busy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, world: Any
) -> None:
    lock = threading.Lock()
    lock.acquire()  # 同线程持有，non-reentrant 锁会等到超时
    monkeypatch.setattr(rt, "WRITE_LOCK", lock)
    monkeypatch.setattr(rt, "WRITE_LOCK_TIMEOUT", 0.02)
    monkeypatch.setattr(rt, "WRITE_LOCK_WARN_S", 5.0)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            assert rt._acquire_write_lock("scope") is False
            result = write.memory_add("some text")
        assert "write lock timeout scope=scope" in caplog.text
        assert result["ok"] is False and "busy" in result["error"]
    finally:
        lock.release()


def test_write_lock_helper_uses_the_patched_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    class FakeLock:
        def acquire(self, *, timeout: float) -> bool:
            calls.append(timeout)
            return True

    monkeypatch.setattr(rt, "WRITE_LOCK", FakeLock())
    monkeypatch.setattr(rt, "WRITE_LOCK_TIMEOUT", 0.5)
    assert rt._acquire_write_lock("replaced") is True
    assert calls == [0.5]


def test_blocking_write_lock_acquire_lives_only_in_runtime() -> None:
    offenders = []
    for path in Path("app").glob("*.py"):
        if "WRITE_LOCK.acquire(timeout=" in path.read_text(encoding="utf-8"):
            offenders.append(path.name)
    assert offenders == ["ai_memory_runtime.py"]


# --- 三、鉴权与限流日志 ---------------------------------------------------


def _reject_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.message for record in caplog.records if "auth rejected" in record.message]


def test_bad_token_logs_401_with_reason_ip_and_path(caplog: pytest.LogCaptureFixture) -> None:
    app = http_limits.BearerAuthMiddleware(EchoApp(), "s3cret")
    with caplog.at_level(logging.WARNING, logger=LOG):
        messages = run(
            app,
            http_scope([(b"authorization", b"Bearer nope")], client=("10.1.2.3", 1234)),
            [b"{}"],
        )
    assert status_of(messages) == 401
    line = _reject_logs(caplog)[0]
    assert "auth rejected code=401" in line
    assert "reason=bad_token" in line and "ip=10.1.2.3" in line and "path=/mcp" in line


def test_missing_bearer_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    app = http_limits.BearerAuthMiddleware(EchoApp(), "s3cret")
    with caplog.at_level(logging.WARNING, logger=LOG):
        run(app, http_scope(client=("10.1.2.3", 1)), [b"{}"])
    assert "reason=missing_bearer" in _reject_logs(caplog)[0]


def test_good_token_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    app = http_limits.BearerAuthMiddleware(EchoApp(), "s3cret")
    with caplog.at_level(logging.WARNING, logger=LOG):
        messages = run(
            app,
            http_scope([(b"authorization", b"Bearer s3cret")]),
            [b"{}"],
        )
    assert status_of(messages) == 200
    assert _reject_logs(caplog) == []


def test_reject_log_is_rate_limited_and_reports_suppressed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [100.0]
    monkeypatch.setattr(
        http_limits, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False
    )
    monkeypatch.setattr(http_limits, "_reject_log", {"at": 0.0, "muted": 0})
    with caplog.at_level(logging.WARNING, logger=LOG):
        for _ in range(5):
            http_limits.log_reject(401, "10.0.0.1", "/mcp", "bad_token")
        lines = _reject_logs(caplog)
        assert len(lines) == 1
        assert "suppressed=0" in lines[0]
        clock[0] += 1.0
        http_limits.log_reject(401, "10.0.0.1", "/mcp", "bad_token")
    lines = _reject_logs(caplog)
    assert len(lines) == 2 and "suppressed=4" in lines[1]


def test_failed_auth_burst_returns_429_and_logs_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = [100.0]
    monkeypatch.setattr(
        http_limits, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=False
    )
    monkeypatch.setattr(http_limits, "_reject_log", {"at": 0.0, "muted": 0})
    app = http_limits.BearerAuthMiddleware(EchoApp(), "s3cret", fail_rate=0.1, fail_burst=2.0)
    with caplog.at_level(logging.WARNING, logger=LOG):
        statuses = []
        for _ in range(3):
            statuses.append(
                status_of(
                    run(
                        app,
                        http_scope([(b"authorization", b"Bearer nope")], client=("10.0.0.2", 1)),
                        [b"{}"],
                    )
                )
            )
            clock[0] += 1.0
    assert statuses == [401, 401, 429]
    assert any(
        "code=429" in line and "reason=rate_limited" in line for line in _reject_logs(caplog)
    )


def test_rate_limit_middleware_logs_429_through_log_reject(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(http_limits, "_reject_log", {"at": 0.0, "muted": 0})
    app = http_limits.TokenBucketRateLimitMiddleware(EchoApp(), rate=0.1, capacity=1.0)
    with caplog.at_level(logging.WARNING, logger=LOG):
        first = status_of(run(app, http_scope(client=("10.0.0.3", 1)), [b"{}"]))
        second = status_of(run(app, http_scope(client=("10.0.0.3", 1)), [b"{}"]))
    assert (first, second) == (200, 429)
    assert any(
        "code=429" in line and "reason=rate_limited" in line for line in _reject_logs(caplog)
    )


def test_activity_rejects_share_the_same_log_reject_symbol() -> None:
    from app import activity

    assert activity.log_reject is http_limits.log_reject


# --- 四、debug 兜底路径 ---------------------------------------------------


def test_ftp_cwd_root_failure_is_logged_and_continues(caplog: pytest.LogCaptureFixture) -> None:
    class Ftp:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def cwd(self, name: str) -> None:
            self.calls.append(name)
            if name == "/":
                raise RuntimeError("cwd / refused")

        def mkd(self, name: str) -> None:
            pass

    ftp = Ftp()
    with caplog.at_level(logging.DEBUG, logger=LOG):
        folder = backup._enter_ftp_dir(ftp, "/a/b")
    assert folder == "/a/b"
    assert ftp.calls == ["/", "a", "b"]
    assert "ftp cwd / failed" in caplog.text


def test_ftp_quit_failure_is_logged_without_changing_result(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    settings = backup.load_settings(
        {
            "AI_MEMORY_BACKUP_TARGET": "ftp",
            "AI_MEMORY_FTP_HOST": "host",
            "AI_MEMORY_BACKUP_KEY": "k",
        },
        directory=str(tmp_path),
    )

    class Ftp:
        def quit(self) -> None:
            raise RuntimeError("quit failed")

    monkeypatch.setattr(backup, "_download_ftp", lambda *_args: None)
    with caplog.at_level(logging.DEBUG, logger=LOG):
        result = backup.download(settings, "archive.zip", tmp_path / "out.zip", ftp_factory=Ftp)
    assert result == tmp_path / "out.zip"
    assert "ftp quit failed" in caplog.text


def test_nats_close_failure_is_logged_and_thread_joined(caplog: pytest.LogCaptureFixture) -> None:
    queue = object.__new__(distill_nats.JetStreamQueue)
    joined: list[float] = []

    class FakeThread:
        def is_alive(self) -> bool:
            return True

        def join(self, timeout: float) -> None:
            joined.append(timeout)

    queue._loop = SimpleNamespace(
        is_running=lambda: True,
        call_soon_threadsafe=lambda _callback: None,
        stop=lambda: None,
    )
    queue._thread = FakeThread()
    queue._nc = SimpleNamespace(close=lambda: (_ for _ in ()).throw(RuntimeError("nats down")))

    with caplog.at_level(logging.DEBUG, logger=LOG):
        queue.close()
    assert "nats close failed" in caplog.text
    assert joined == [2]


def test_core_block_failure_returns_empty_with_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> dict[str, Any]:
        raise RuntimeError("core store down")

    monkeypatch.setattr(write, "memory_core_get", boom)
    with caplog.at_level(logging.DEBUG, logger=LOG):
        assert ai_memory_mcp._core_block() == ""
    assert "core block unavailable" in caplog.text


# --- 五、日志级别开关 -----------------------------------------------------


def test_default_log_level_is_info(runtime_reset: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_LOG_LEVEL", raising=False)
    monkeypatch.setattr(rt.logger, "level", rt.logger.level)
    rt.reload_operator_switches()
    assert rt.LOG_LEVEL == "INFO"
    assert rt.logger.level == logging.INFO


def test_debug_level_lets_debug_records_land(
    runtime_reset: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AI_MEMORY_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(rt.logger, "level", rt.logger.level)
    rt.reload_operator_switches()
    assert rt.LOG_LEVEL == "DEBUG"
    assert rt.logger.level == logging.DEBUG
    with caplog.at_level(logging.DEBUG, logger=LOG):
        rt.logger.debug("a debug record")
    assert "a debug record" in caplog.text


def test_unknown_log_level_is_rejected(
    runtime_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MEMORY_LOG_LEVEL", "verbose")
    with pytest.raises(RuntimeError, match="CRITICAL"):
        rt.reload_operator_switches()


# --- 六、运行时开关热加载 -------------------------------------------------


def test_live_log_level_switch_applies_without_restart(
    runtime_reset: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"log_level": "DEBUG"}, {}, select=True)
        assert ai_memory_background_apply("runtime") == (True, None)
    finally:
        store.close()
    assert rt.LOG_LEVEL == "DEBUG"
    assert rt.logger.level == logging.DEBUG


def ai_memory_background_apply(kind: str) -> tuple[bool, str | None]:
    from app import ai_memory_background

    return ai_memory_background.apply_live_config(kind)


@pytest.mark.parametrize(
    ("field", "global_name"),
    [
        ("evolve", "EVOLVE"),
        ("cold", "COLD"),
        ("purge", "PURGE"),
        ("daily_summary", "DAILY_SUMMARY"),
    ],
)
def test_live_idle_loop_switches_apply_in_place(
    runtime_reset: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    global_name: str,
) -> None:
    store = _store(monkeypatch, tmp_path)
    before = getattr(rt, global_name)
    try:
        store.save("runtime", "default", {field: not before}, {}, select=True)
        assert ai_memory_background_apply("runtime") == (True, None)
    finally:
        store.close()
    assert getattr(rt, global_name) is not before


def test_live_activity_switch_applies_in_place(
    runtime_reset: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"activity": False}, {}, select=True)
        assert ai_memory_background_apply("runtime") == (True, None)
    finally:
        store.close()
    assert rt.ACTIVITY.enabled is False


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [("write_lock_timeout", "7.0", 7.0), ("write_lock_warn_s", "0.5", 0.5)],
)
def test_live_write_lock_timing_applies_on_next_call(
    runtime_reset: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    value: str,
    expected: float,
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {field: value}, {}, select=True)
        assert ai_memory_background_apply("runtime") == (True, None)
    finally:
        store.close()
    assert getattr(rt, field.upper()) == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [("activity_origins", "hook"), ("backup_interval", 7200)],
)
def test_cold_keys_still_ask_for_a_restart(
    runtime_reset: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    value: Any,
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {field: value}, {}, select=True)
        assert ai_memory_background_apply("runtime") == (False, None)
    finally:
        store.close()


def test_invalid_log_level_save_rolls_back_environment(
    runtime_reset: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AI_MEMORY_LOG_LEVEL", raising=False)
    monkeypatch.setattr(rt.logger, "level", rt.logger.level)
    original_level = rt.LOG_LEVEL
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"log_level": "DEBUG"}, {}, select=True)
        # 配置页本身会挡住非法值；这里模拟一个已经落库的坏值，验证回滚。
        from app import secret_store

        monkeypatch.setattr(
            secret_store,
            "export_selected",
            lambda: {"AI_MEMORY_LOG_LEVEL": "verbose"},
        )
        applied, error = ai_memory_background_apply("runtime")
    finally:
        store.close()
    assert applied is False and error
    assert "AI_MEMORY_LOG_LEVEL" not in os.environ
    assert rt.LOG_LEVEL == original_level
