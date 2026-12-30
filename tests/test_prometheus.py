"""Prometheus 指标、告警 webhook 与图库熔断。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import threading
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import activity, graph_circuit, metrics, review_queue
from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import graph_view as gv
from app import graphiti_memory as gm
from app.activity import ActivityLog
from app.graph_circuit import Breaker


@pytest.fixture(autouse=True)
def clean_metrics(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(metrics, "_bucket_counts", [0] * len(metrics._BUCKETS))
    monkeypatch.setattr(metrics, "_duration_sum", 0.0)
    monkeypatch.setattr(metrics, "_duration_count", 0)
    monkeypatch.setattr(metrics, "_results", {name: 0 for name in metrics._RESULTS})
    monkeypatch.setattr(metrics, "_backup_failures", 0)
    monkeypatch.setattr(metrics, "_abstain_window", deque(maxlen=metrics._WINDOW))
    monkeypatch.setattr(metrics, "_alerter", None)
    monkeypatch.setattr(graph_circuit, "http", Breaker())
    monkeypatch.setattr(graph_circuit, "search", Breaker())
    yield


class _EchoApp:
    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        del scope, receive
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"api"})


def _run_asgi(
    app: Any,
    path: str,
    method: str = "GET",
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "path": path,
        "method": method,
        "headers": headers or [],
        "query_string": b"",
        "client": ("127.0.0.1", 1),
    }
    asyncio.run(app(scope, receive, send))
    status = int(sent[0]["status"])
    out_headers = {key.decode(): value.decode() for key, value in sent[0].get("headers", [])}
    body = b"".join(item.get("body", b"") for item in sent[1:])
    return status, out_headers, body


def _site(
    tmp_path: Path, *, token: str = "", previous: str = "", until: float | None = None
) -> Any:
    return activity.ActivitySite(
        _EchoApp(),
        ActivityLog(tmp_path, enabled=False),
        token=token,
        previous_token=previous,
        previous_until=until,
    )


def test_metrics_endpoint_is_open_without_token_and_has_prometheus_headers(
    tmp_path: Path,
) -> None:
    status, headers, body = _run_asgi(_site(tmp_path), "/metrics")
    assert status == 200
    assert "text/plain" in headers["content-type"]
    assert "version=0.0.4" in headers["content-type"]
    text = body.decode()
    for name in (
        "ai_memory_search_duration_seconds",
        "ai_memory_search_requests_total",
        "ai_memory_backup_failures_total",
        "ai_memory_graph_circuit_open",
    ):
        assert name in text


def test_metrics_requires_bearer_when_token_is_configured_and_accepts_previous(
    tmp_path: Path,
) -> None:
    site = _site(tmp_path, token="now", previous="old", until=10**12)
    status, _, _ = _run_asgi(site, "/metrics")
    assert status == 401

    ok, headers, _ = _run_asgi(site, "/metrics", headers=[(b"authorization", b"Bearer now")])
    assert ok == 200 and "text/plain" in headers["content-type"]

    grace, _, _ = _run_asgi(site, "/metrics", headers=[(b"authorization", b"Bearer old")])
    assert grace == 200

    method, _, _ = _run_asgi(site, "/metrics", method="POST")
    assert method == 405


def test_record_search_counts_ok_abstain_and_error_and_histogram() -> None:
    metrics.record_search(12.0, note="", ok=True)
    metrics.record_search(30.0, note="no_relevant_match", ok=True)
    metrics.record_search(5.0, note="", ok=False)

    assert metrics._results == {"ok": 1, "abstain": 1, "error": 1}
    assert metrics._duration_count == 3
    assert metrics._duration_sum == pytest.approx(0.047)
    assert metrics._bucket_counts[0] == 3
    assert 'ai_memory_search_duration_seconds_bucket{le="0.05"} 3' in metrics.render()
    text = metrics.render()
    assert 'ai_memory_search_requests_total{result="ok"} 1' in text
    assert 'ai_memory_search_requests_total{result="abstain"} 1' in text
    assert 'ai_memory_search_requests_total{result="error"} 1' in text


def test_abstain_rate_uses_last_50_successes_and_minimum_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    alerter = object.__new__(metrics._Alerter)
    alerter.search_ms = 5_000
    alerter.abstain_min = 20
    alerter.abstain_ratio = 0.5
    alerter.submit = lambda name, **fields: seen.append((name, fields))
    monkeypatch.setattr(metrics, "_alerter", alerter)

    # 19 个成功样本不足门槛
    for _ in range(18):
        metrics.record_search(10.0, note="", ok=True)
    metrics.record_search(10.0, note="no_relevant_match", ok=True)
    assert seen == []

    # 达到 20 个样本，比例 1/20 不够
    metrics.record_search(10.0, note="", ok=True)
    assert seen == []

    # 失败检索不计入成功窗口；继续补到 50 个成功并让弃答占一半
    metrics.record_search(10.0, note="", ok=False)
    for index in range(29):
        metrics.record_search(10.0, note="no_relevant_match" if index < 24 else "", ok=True)
        if seen:
            break
    assert metrics._abstain_window.maxlen == 50
    assert seen
    name, fields = seen[0]
    assert name == "abstain_rate"
    assert fields["threshold"] == 0.5
    assert 20 <= fields["samples"] <= 50 and fields["value"] >= 0.5
    assert "query" not in fields and "memory" not in fields and "text" not in fields

    # 未达到最小样本时 consider_search 不发送
    seen.clear()
    alerter.consider_search(10.0, abstain_ratio=1.0, samples=19)
    assert seen == []
    alerter.consider_search(10.0, abstain_ratio=0.5, samples=20)
    assert [name for name, _ in seen] == ["abstain_rate"]


def test_search_slow_alert_and_cooldown_dedupe() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    alerter = object.__new__(metrics._Alerter)
    alerter.search_ms = 500
    alerter.abstain_min = 99
    alerter.abstain_ratio = 1.0
    alerter.submit = lambda name, **fields: seen.append((name, fields))
    alerter.consider_search(499.0, abstain_ratio=None, samples=0)
    assert seen == []
    alerter.consider_search(500.0, abstain_ratio=None, samples=0)
    assert seen == [("search_slow", {"severity": "warning", "value": 500.0, "threshold": 500})]

    # cooldown: 同一告警名在窗口内不重复
    real = object.__new__(metrics._Alerter)
    real._cooldown = 900.0
    real._next = {}
    real._queue = metrics.queue.Queue()
    real.submit("search_slow", value=1)
    real.submit("search_slow", value=2)
    real.submit("backup_failure", value=1)
    items: list[dict[str, Any]] = []
    while not real._queue.empty():
        items.append(real._queue.get_nowait())
    assert [item["name"] for item in items] == ["search_slow", "backup_failure"]


def test_backup_failure_counter_and_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    fake = SimpleNamespace(submit=lambda name, **fields: seen.append(name))
    monkeypatch.setattr(metrics, "_alerter", fake)
    metrics.record_backup_failure()
    assert metrics._backup_failures == 1
    assert seen == ["backup_failure"]

    # 真实 _run_backup 遇到错误时也记一次
    monkeypatch.setattr(rt.backup_lib, "requirement_error", lambda settings: "target missing")
    with pytest.raises(rt.backup_lib.BackupError):
        bg._run_backup("manual")
    assert metrics._backup_failures == 2
    assert seen == ["backup_failure", "backup_failure"]


def test_qdrant_snapshot_failure_and_rerank_timeout_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    fake = SimpleNamespace(submit=lambda name, **fields: seen.append((name, fields)))
    monkeypatch.setattr(metrics, "_alerter", fake)
    monkeypatch.setattr(metrics, "_qdrant_snapshot_failures", 0)
    monkeypatch.setattr(metrics, "_onnx_requests", {})
    monkeypatch.setattr(metrics, "_onnx_duration", {})
    metrics.record_qdrant_snapshot_failure()
    assert metrics._qdrant_snapshot_failures == 1
    metrics.record_onnx("rerank", "timeout", 3000.0)
    assert [name for name, _ in seen] == ["qdrant_snapshot_failure", "rerank_timeout"]
    assert seen[1][1]["severity"] == "warning"


def test_successful_backup_does_not_increment_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = SimpleNamespace(
        target="",
        key=b"key",
        directory=str(tmp_path / "backups"),
        prefix="ai-memory",
        keep=3,
    )
    monkeypatch.setattr(rt, "BACKUP", settings)
    monkeypatch.setattr(rt, "BACKUP_STATE", tmp_path / "state.json")
    monkeypatch.setattr(rt, "BACKUP_LOCK", threading.Lock())
    monkeypatch.setattr(rt, "GRAPH", SimpleNamespace(enabled=False))
    monkeypatch.setattr(rt, "_scroll_collection", lambda: [])
    monkeypatch.setattr(rt.backup_lib, "requirement_error", lambda s: "")
    monkeypatch.setattr(rt.backup_lib, "remote_key_error", lambda s: "")
    monkeypatch.setattr(rt.backup_lib, "build_archive", lambda *a, **k: b"plain")
    monkeypatch.setattr(rt.backup_lib, "seal_archive", lambda plain, key: b"blob")
    monkeypatch.setattr(rt.backup_lib, "pending_upload_name", lambda d, p: "")
    monkeypatch.setattr(
        rt.backup_lib, "archive_name", lambda p, when: "ai-memory-20261216T000000Z.tar.gz"
    )
    monkeypatch.setattr(rt.backup_lib, "write_checksum", lambda *a, **k: None)
    monkeypatch.setattr(rt.backup_lib, "prune_local", lambda *a, **k: None)
    monkeypatch.setattr(rt.backup_lib, "record_success", lambda *a, **k: None)

    result = bg._run_backup("manual")
    assert result["ok"] is True
    assert metrics._backup_failures == 0


def test_queue_depth_gauges_only_present_for_numeric_depths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", SimpleNamespace(depth=lambda: 3))
    monkeypatch.setattr(review_queue, "pending_count", lambda path: None)
    monkeypatch.setattr(bg, "graphiti_queue_health", lambda: {"depth": "not a number"})
    monkeypatch.setattr(rt, "GRAPH", SimpleNamespace(circuit_open=lambda: False))

    gauges = metrics.collect_gauges()
    assert gauges["distill"] == 3.0
    assert "review" not in gauges and "graphiti" not in gauges
    text = metrics.render()
    assert 'ai_memory_queue_depth{queue="distill"} 3' in text
    assert 'queue="review"' not in text and 'queue="graphiti"' not in text


def test_queue_backlog_alert_has_queue_name() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    alerter = object.__new__(metrics._Alerter)
    alerter.queue_depth = 10
    alerter._seen_circuit = {}
    alerter.submit = lambda name, **fields: seen.append((name, fields))
    alerter.consider_gauges({"distill": 9.0, "review": 10.0, "graphiti": 12.0})
    assert seen == [
        (
            "queue_backlog:review",
            {"severity": "warning", "queue": "review", "value": 10.0, "threshold": 10},
        ),
        (
            "queue_backlog:graphiti",
            {"severity": "warning", "queue": "graphiti", "value": 12.0, "threshold": 10},
        ),
    ]


def test_graph_gauges_alert_once_when_circuit_opens() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    alerter = object.__new__(metrics._Alerter)
    alerter.queue_depth = 100
    alerter._seen_circuit = {}
    alerter.submit = lambda name, **fields: seen.append((name, fields))
    alerter.consider_gauges({"graphiti_circuit": 1.0, "projection_circuit": 0.0})
    alerter.consider_gauges({"graphiti_circuit": 1.0, "projection_circuit": 1.0})
    assert [name for name, _ in seen] == ["graph_circuit:graphiti", "graph_circuit:projection"]


class _Response:
    def __init__(self, status_code: int, body: Any = None) -> None:
        self.status_code = status_code
        self.text = "detail"
        self._body = body if body is not None else {"results": [], "errors": []}

    def json(self) -> Any:
        return self._body


def _graph_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_URI", "bolt://127.0.0.1:7687")
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_PASSWORD", "graphiti-pass")
    monkeypatch.setenv("AI_MEMORY_NEO4J_URI", "")
    monkeypatch.setattr("app.secret_store.overlay_process_environ", lambda: False)


def test_graphiti_http_circuit_opens_after_three_transport_failures_and_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_env(monkeypatch)
    calls = {"post": 0}

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: Any) -> None:
            del args

        def post(self, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            calls["post"] += 1
            raise gv.httpx.TransportError("down")

    monkeypatch.setattr(gv.httpx, "Client", Client)
    for _ in range(3):
        result = gv.run_statements([{"statement": "RETURN 1"}])
        assert result["ok"] is False and result["error"] == "graph_unreachable"

    assert graph_circuit.http.open() is True
    blocked = gv.run_statements([{"statement": "RETURN 1"}])
    assert blocked["error"] == "graph_circuit_open"
    assert calls["post"] == 3
    assert 'ai_memory_graph_circuit_open{graph="graphiti"} 1' in metrics.render()


def test_graphiti_401_and_query_errors_do_not_open_circuit_and_success_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _graph_env(monkeypatch)
    responses = [
        _Response(401),
        _Response(400),
        _Response(200, {"errors": [{"message": "bad cypher"}]}),
        _Response(500),
    ]

    class Client:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: Any) -> None:
            del args

        def post(self, *args: Any, **kwargs: Any) -> Any:
            del args, kwargs
            return responses.pop(0)

    monkeypatch.setattr(gv.httpx, "Client", Client)
    for _ in range(3):
        result = gv.run_statements([{"statement": "RETURN 1"}])
        assert result["ok"] is False
    assert graph_circuit.http.open() is False

    # 一次 500 失败后，成功一次把连续失败清零；再来两次不打开
    gv.run_statements([{"statement": "RETURN 1"}])
    responses.extend([_Response(200), _Response(500), _Response(500)])
    assert gv.run_statements([{"statement": "RETURN 1"}])["ok"] is True
    assert gv.run_statements([{"statement": "RETURN 1"}])["error"] == "graph_http_500"
    assert gv.run_statements([{"statement": "RETURN 1"}])["error"] == "graph_http_500"
    assert graph_circuit.http.open() is False


def test_graphiti_search_failure_does_not_skip_calls_and_marks_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = gm._GraphitiClient()
    attempts = {"n": 0}

    def failing_call(coro: Any, timeout: float) -> Any:
        del timeout
        attempts["n"] += 1
        coro.close()
        raise RuntimeError("graphiti down")

    monkeypatch.setattr(client, "_call", failing_call)
    for _ in range(4):
        found, ok = client.related(["global"], "qdrant", [], 8)
        assert found == [] and ok is False
    assert attempts["n"] == 4
    assert graph_circuit.search.open() is True
    assert 'ai_memory_graph_circuit_open{graph="graphiti"} 1' in metrics.render()


def test_projection_breaker_still_skips_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.graph import MemoryGraph

    graph = MemoryGraph("bolt://127.0.0.1:7687", "neo4j", "secret")
    monkeypatch.setattr(
        MemoryGraph, "_session", lambda self: (_ for _ in ()).throw(AssertionError("should skip"))
    )
    for _ in range(3):
        graph._fail()
    assert graph.circuit_open() is True
    assert graph._run("RETURN 1") is False

    monkeypatch.setattr(rt, "GRAPH", graph)
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", SimpleNamespace(depth=lambda: 0))
    monkeypatch.setattr(review_queue, "pending_count", lambda path: 0)
    monkeypatch.setattr(bg, "graphiti_queue_health", lambda: {"depth": 0})
    text = metrics.render()
    assert 'ai_memory_graph_circuit_open{graph="projection"} 1' in text


def _alert_post_setup(
    monkeypatch: pytest.MonkeyPatch, responses: list[int], *, secret: str = ""
) -> tuple[metrics._Alerter, list[dict[str, Any]]]:
    alerter = object.__new__(metrics._Alerter)
    alerter._url = "https://hooks.example.test/alert"
    alerter._secret = secret.encode("utf-8")
    alerter._stop = SimpleNamespace(wait=lambda seconds: False)
    calls: list[dict[str, Any]] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        del timeout
        body = request.data or b""
        headers = {key.lower(): value for key, value in request.header_items()}
        calls.append({"url": request.full_url, "body": body, "headers": headers})
        status = responses[min(len(calls) - 1, len(responses) - 1)]
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "err", {}, None)

        class Response:
            def __enter__(self) -> Any:
                return self

            def __exit__(self, *args: Any) -> None:
                del args

            def read(self, size: int) -> bytes:
                del size
                return b"{}"

        response = Response()
        response.status = status  # type: ignore[attr-defined]
        return response

    monkeypatch.setattr(metrics.urllib.request, "urlopen", urlopen)
    return alerter, calls


def test_alert_webhook_signature_and_retry_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_ALERT_WEBHOOK_URL", "")
    assert metrics.start() == ""
    assert metrics._alerter is None

    alerter, calls = _alert_post_setup(monkeypatch, [500, 200], secret="s3cret")
    alerter._post({"type": "alert", "name": "search_slow", "value": 1})
    assert len(calls) == 2
    headers = calls[0]["headers"]
    expected = hmac.new(b"s3cret", calls[0]["body"], hashlib.sha256).hexdigest()
    assert headers["x-ai-memory-signature"] == f"sha256={expected}"
    assert headers["content-type"] == "application/json"

    alerter, calls = _alert_post_setup(monkeypatch, [400])
    alerter._post({"type": "alert", "name": "search_slow", "value": 1})
    assert len(calls) == 1


def test_static_site_keeps_metrics_routing(tmp_path: Path) -> None:
    from app.static_site import StaticSite

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>app</html>", encoding="utf-8")
    site = StaticSite(_site(tmp_path), dist)
    status, headers, body = _run_asgi(site, "/metrics")
    assert status == 200
    assert "text/plain" in headers["content-type"]
    assert b"ai_memory_search_requests_total" in body
    assert b"<html>app</html>" not in body
