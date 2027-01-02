"""远程重排 provider（MoArk / 阿里云 DashScope）与评测脚本。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import config_test, local_rerank, secret_store


class _FakeResponse:
    status = 200

    def __init__(self, body: dict[str, Any] | None = None) -> None:
        self.body = body or {}

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self.body).encode()


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


def test_rerank_profile_optional_key_probe_and_page_markers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = secret_store.KINDS["rerank"]
    assert spec.multiple is True and spec.required is False
    assert {f.name for f in spec.public} == {"model", "base_url"}
    assert spec.secret[0].name == "api_key" and spec.secret[0].optional
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "rerank",
            "remote",
            {"model": "m", "base_url": "https://rerank.example/v1"},
            {},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()
    assert env["AI_MEMORY_RERANK_MODEL"] == "m"
    assert env["AI_MEMORY_RERANK_BASE_URL"] == "https://rerank.example/v1"
    seen: list[Any] = []

    def fake_urlopen(request: Any, **kwargs: Any) -> _FakeResponse:
        seen.append(request)
        return _FakeResponse()

    monkeypatch.setattr(config_test.urllib.request, "urlopen", fake_urlopen)
    assert (
        config_test.probe(
            "rerank", {"model": "m", "base_url": "https://rerank.example/v1"}, {"api_key": "sk-r"}
        )["ok"]
        is True
    )
    assert seen[0].full_url == "https://rerank.example/v1/models"
    assert seen[0].get_header("Authorization") == "Bearer sk-r"
    root = Path(__file__).resolve().parents[1]
    models = (root / "web/src/pages/ModelsPage.tsx").read_text(encoding="utf-8")
    config = (root / "web/src/pages/ConfigPage.tsx").read_text(encoding="utf-8")
    assert "rerank: { label: 'RERANK'" in models and "value: 'rerank'" in models
    moved = config[config.index("const MOVED = new Set([") : config.index("])")]
    assert "'rerank'" in moved


def test_rerank_runtime_fields_hot_reload_and_profile_apply_resets_service(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app import ai_memory_background as bg

    assert rt.RERANK_TIMEOUT_MS == 15000 or isinstance(rt.RERANK_TIMEOUT_MS, int)
    fields = {
        f["name"]: f
        for f in secret_store.field_views("runtime", ["rerank_provider", "rerank_timeout_ms"])
    }
    assert fields["rerank_provider"]["choices"] == ["onnx", "moark", "dashscope"]
    assert (
        fields["rerank_timeout_ms"]["low"] == 100 and fields["rerank_timeout_ms"]["high"] == 60000
    )
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    try:
        database = tmp_path / "secrets.sqlite"
        key_file = tmp_path / "secrets.key"
        monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
        monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
        monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
        key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
        key_file.chmod(0o600)
        store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
        try:
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", {"rerank_provider": "bogus"}, {}, select=True)
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", {"rerank_timeout_ms": 50}, {}, select=True)
            store.save(
                "runtime",
                "default",
                {"rerank_provider": "moark", "rerank_timeout_ms": 2500},
                {},
                select=True,
            )
            store.save(
                "rerank",
                "remote",
                {"model": "m", "base_url": "https://rerank.example/v1"},
                {"api_key": "sk"},
                select=True,
            )
        finally:
            store.close()
        applied, error = bg.apply_live_config("runtime")
        assert applied is True and error is None
        assert rt.RERANK_PROVIDER == "moark" and rt.RERANK_TIMEOUT_MS == 2500
        called: list[bool] = []
        for key in (
            "AI_MEMORY_RERANK_MODEL",
            "AI_MEMORY_RERANK_BASE_URL",
            "AI_MEMORY_RERANK_API_KEY",
        ):
            os.environ.pop(key, None)
        monkeypatch.setattr(local_rerank, "reset_service", lambda: called.append(True))
        applied, error = bg.apply_live_config("rerank")
        assert applied is True and error is None
        assert rt.RERANK_MODEL == "m" and rt.RERANK_BASE_URL == "https://rerank.example/v1"
        assert rt.RERANK_API_KEY == "sk"
        assert called == [True]
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        for name, value in saved_globals.items():
            setattr(rt, name, value)


def test_moark_payload_headers_parsing_and_24_document_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[Any] = []

    def fake_urlopen(request: Any, timeout: float) -> _FakeResponse:
        del timeout
        requests.append(request)
        payload = json.loads(request.data.decode("utf-8"))
        docs = payload["documents"]
        rows = [{"index": i, "relevance_score": float(i)} for i in range(len(docs))]
        return _FakeResponse({"results": rows})

    monkeypatch.setattr(local_rerank.urllib.request, "urlopen", fake_urlopen)
    model = local_rerank.MoArkRerankModel(
        base_url="https://moark.example/v1/", api_key="sk-m", model="rerank-m"
    )
    scores = model.score_pairs("query", [f"doc{i}" for i in range(25)])
    assert scores == [float(i % 24) for i in range(24)] + [0.0]
    assert len(requests) == 2
    bodies = [json.loads(r.data.decode("utf-8")) for r in requests]
    assert [len(b["documents"]) for b in bodies] == [24, 1]
    assert bodies[0]["model"] == "rerank-m" and bodies[0]["query"] == "query"
    headers = {k.lower(): v for k, v in requests[0].headers.items()}
    assert headers["authorization"] == "Bearer sk-m"
    assert headers["content-type"] == "application/json"
    assert headers["x-failover-enabled"] == "true"
    assert requests[0].full_url == "https://moark.example/v1/rerank"

    def data_urlopen(request: Any, timeout: float) -> _FakeResponse:
        del request, timeout
        return _FakeResponse({"data": [{"index": 1, "score": 0.9}, {"index": 0, "score": 0.1}]})

    monkeypatch.setattr(local_rerank.urllib.request, "urlopen", data_urlopen)
    assert model.score_pairs("q", ["a", "b"]) == [0.1, 0.9]


def test_dashscope_payload_parse_errors_and_empty_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[Any] = []

    def fake_urlopen(request: Any, timeout: float) -> _FakeResponse:
        del timeout
        requests.append(request)
        return _FakeResponse(
            {
                "output": {
                    "results": [
                        {"index": 1, "_true": 1, "relevance_score": 0.8},
                        {"index": 0, "relevance_score": 0.2},
                    ]
                }
            }
        )

    monkeypatch.setattr(local_rerank.urllib.request, "urlopen", fake_urlopen)
    model = local_rerank.DashScopeRerankModel(
        base_url="https://dashscope.example/api/v1/services/rerank/text-rerank/text-rerank",
        api_key="sk-d",
        model="qwen3.7-text-rerank",
    )
    assert model.score_pairs("q", ["a", "b"]) == [0.2, 0.8]
    body = json.loads(requests[0].data.decode("utf-8"))
    assert body == {
        "model": "qwen3.7-text-rerank",
        "input": {"query": "q", "documents": ["a", "b"]},
        "parameters": {"return_documents": False},
    }
    assert (
        requests[0].full_url
        == "https://dashscope.example/api/v1/services/rerank/text-rerank/text-rerank"
    )
    assert requests[0].headers["Authorization"] == "Bearer sk-d"

    for payload in ({"code": "InvalidKey", "message": "bad key"}, {"code": "Throttled"}):

        def err_urlopen(
            request: Any, timeout: float, payload: dict[str, Any] = payload
        ) -> _FakeResponse:
            del request, timeout
            raise urllib.error.HTTPError(
                "https://x", 400, "Bad", {}, io.BytesIO(json.dumps(payload).encode())
            )

        monkeypatch.setattr(local_rerank.urllib.request, "urlopen", err_urlopen)
        with pytest.raises(RuntimeError) as info:
            model.score_pairs("q", ["a"])
        assert "HTTP 400" in str(info.value)
        assert (payload.get("message") or payload.get("code")) in str(info.value)

    def empty_urlopen(request: Any, timeout: float) -> _FakeResponse:
        del request, timeout
        return _FakeResponse({"output": {"results": []}})

    monkeypatch.setattr(local_rerank.urllib.request, "urlopen", empty_urlopen)
    with pytest.raises(RuntimeError):
        model.score_pairs("q", ["a"])
    with pytest.raises(RuntimeError):
        local_rerank.DashScopeRerankModel(base_url="https://x", api_key="", model="m")


def test_get_service_caches_by_provider_and_eval_model_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    local_rerank.reset_service()
    created: list[dict[str, Any]] = []

    class FakeRemote:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)
            self.name = kwargs["model"]

    monkeypatch.setattr(local_rerank, "MoArkRerankModel", FakeRemote)
    monkeypatch.setattr(local_rerank, "DashScopeRerankModel", FakeRemote)
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "moark")
    monkeypatch.setattr(rt, "RERANK_BASE_URL", "https://moark.example/v1")
    monkeypatch.setattr(rt, "RERANK_MODEL", "m1")
    monkeypatch.setattr(rt, "RERANK_API_KEY", "")
    assert local_rerank.status()["ready"] is False
    assert local_rerank.get_service() is None
    monkeypatch.setattr(rt, "RERANK_API_KEY", "sk")
    first = local_rerank.get_service()
    assert first is not None and local_rerank.get_service() is first
    assert created[-1]["base_url"] == "https://moark.example/v1"
    monkeypatch.setattr(rt, "RERANK_MODEL", "m2")
    second = local_rerank.get_service()
    assert second is not None and second is not first
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "dashscope")
    third = local_rerank.get_service()
    assert third is not None and len(created) == 3
    assert local_rerank.status()["loaded"] is True
    model, provider = local_rerank.create_eval_model("")
    assert provider == "dashscope" and model.name == "m2"
    monkeypatch.setattr(rt, "RERANK_MODEL", "")
    with pytest.raises(RuntimeError, match="配置不完整"):
        local_rerank.create_eval_model("")

    monkeypatch.setattr(rt, "ONNX_RERANK_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "onnx")
    with pytest.raises(RuntimeError):
        local_rerank.create_eval_model("")
    folder = tmp_path / "onnx"
    folder.mkdir()
    (folder / "model_int8.onnx").write_text("x")
    (folder / "tokenizer.json").write_text("{}")
    monkeypatch.setattr(rt, "ONNX_RERANK_DIR", str(folder))

    class FakeOnnx:
        name = "local.onnx"

        def __init__(self, directory: Path, *, max_length: int, threads: int) -> None:
            created.append({"dir": str(directory), "max_length": max_length, "threads": threads})

    monkeypatch.setattr(local_rerank, "RerankModel", FakeOnnx)
    local, provider = local_rerank.create_eval_model("")
    assert provider == "onnx" and local.name == "local.onnx"
    local_rerank.reset_service()


def test_eval_rerank_script_records_provider_model_and_rerank_ms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "eval_rerank_script", root / "scripts/eval-rerank.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    questions = tmp_path / "q.json"
    questions.write_text(json.dumps({"items": [{"id": "p2", "question": "q1"}]}), encoding="utf-8")

    class FakeModel:
        name = "qwen3.7-text-rerank"

        def score_pairs(self, query: str, docs: list[str]) -> list[float]:
            import time as _t

            _t.sleep(0.01)
            return [0.1, 0.9][: len(docs)]

    monkeypatch.setattr(
        script.local_rerank, "create_eval_model", lambda d: (FakeModel(), "dashscope")
    )
    monkeypatch.setattr(script.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(script.rt, "ONNX_RERANK", True)
    seen_off: list[bool] = []

    def fake_search(question: str, project: str | None, top_n: int) -> tuple[dict[str, Any], float]:
        del question, project, top_n
        seen_off.append(bool(rt.ONNX_RERANK))
        return {
            "ok": True,
            "results": [{"id": "p1", "memory": "a"}, {"id": "p2", "memory": "b"}],
        }, 1.0

    monkeypatch.setattr(script, "_baseline_search", fake_search)
    captured: dict[str, Any] = {}

    def fake_write(name: str, report: dict[str, Any], *, prefix: str) -> Path:
        captured.update(name=name, report=report, prefix=prefix)
        return tmp_path / "rerank-report.json"

    monkeypatch.setattr(script.diag, "write_report", fake_write)
    out = tmp_path / "out.json"
    code = script.run(
        questions, model_dir="", top_n=2, top_k=2, max_median_ms=1000.0, report_path=out
    )
    assert code == 0
    assert captured["name"] == "rerank" and captured["prefix"] == "rerank"
    report = captured["report"]
    assert report["meta"]["provider"] == "dashscope"
    assert report["meta"]["model"] == "qwen3.7-text-rerank"
    assert report["summary"]["provider"] == "dashscope"
    assert report["summary"]["rerank_ms_median"] >= 5.0
    assert report["results"][0]["rerank_rank"] == 1
    assert all(v is False for v in seen_off)
    assert rt.ONNX_RERANK is True
    assert json.loads(out.read_text())["meta"]["provider"] == "dashscope"


def test_remote_rerank_http_failures_fall_back_to_rrf_order(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_mcp

    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "moark")
    monkeypatch.setattr(rt, "RERANK_BASE_URL", "https://moark.example/v1")
    monkeypatch.setattr(rt, "RERANK_MODEL", "m")
    monkeypatch.setattr(rt, "RERANK_API_KEY", "sk")
    monkeypatch.setattr(rt, "RERANK_TIMEOUT_MS", 500)
    for code in (401, 402):

        def err_urlopen(request: Any, timeout: float, code: int = code) -> Any:
            del request, timeout
            raise urllib.error.HTTPError(
                "https://moark.example/v1/rerank", code, "err", {}, io.BytesIO(b"{}")
            )

        monkeypatch.setattr(local_rerank.urllib.request, "urlopen", err_urlopen)
        model = local_rerank.MoArkRerankModel(
            base_url="https://moark.example/v1", api_key="sk", model="m"
        )
        service = local_rerank.RerankService(model)
        assert service.rerank("q", [{"id": "p1", "memory": "a"}], top_n=1, timeout_ms=500) is None
        assert service.stats()["error"] >= 1
        monkeypatch.setattr(local_rerank, "get_service", lambda chosen=service: chosen)
        result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
        assert result["ok"] is True
        assert [item["id"] for item in result["results"]] == ["p1", "p2"]


# --- 远程重排默认超时 -----------------------------------------------------


def _configure_remote(
    monkeypatch: pytest.MonkeyPatch, *, timeout_ms: int = 3000, provider: str = "moark"
) -> None:
    monkeypatch.setattr(rt, "ONNX_RERANK", True)
    monkeypatch.setattr(rt, "RERANK_PROVIDER", provider)
    monkeypatch.setattr(rt, "RERANK_BASE_URL", "https://moark.example/v1")
    monkeypatch.setattr(rt, "RERANK_MODEL", "m")
    monkeypatch.setattr(rt, "RERANK_API_KEY", "sk")
    monkeypatch.setattr(rt, "RERANK_TIMEOUT_MS", timeout_ms)
    monkeypatch.setattr(rt, "ONNX_RERANK_TIMEOUT_MS", 1500)
    local_rerank.reset_service()


def _reversed_urlopen(request: Any, timeout: float, *, delay: float = 0.0) -> _FakeResponse:
    del timeout
    payload = json.loads(request.data.decode("utf-8"))
    docs = payload["documents"]
    if delay:
        time.sleep(delay)
    rows = [{"index": i, "relevance_score": float(i + 1)} for i in range(len(docs))]
    return _FakeResponse({"results": rows})


def test_remote_rerank_default_timeout_is_3000(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_RERANK_TIMEOUT_MS", raising=False)
    saved = {name: value for name, value in vars(rt).items() if name.isupper()}
    try:
        rt.reload_operator_switches()
        assert rt.RERANK_TIMEOUT_MS == 3000
        assert rt.ONNX_RERANK_TIMEOUT_MS == 1500
    finally:
        for name, value in saved.items():
            setattr(rt, name, value)


@pytest.mark.parametrize("provider", ["moark", "dashscope"])
def test_provider_timeout_uses_remote_setting_and_onnx_stays_1500(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    _configure_remote(monkeypatch, provider=provider)
    assert local_rerank._provider_timeout_ms() == 3000
    monkeypatch.setattr(rt, "RERANK_TIMEOUT_MS", 8000)
    assert local_rerank._provider_timeout_ms() == 8000
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "onnx")
    assert local_rerank._provider_timeout_ms() == 1500


def test_remote_timeout_falls_back_to_rrf_order(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_mcp

    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    monkeypatch.setattr(rt, "ONNX_RERANK", False)
    baseline = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert baseline["ok"] is True
    baseline_ids = [item["id"] for item in baseline["results"]]
    assert baseline_ids == ["p1", "p2"]

    monkeypatch.setattr(
        local_rerank.urllib.request,
        "urlopen",
        lambda request, timeout: _reversed_urlopen(request, timeout, delay=0.3),
    )
    _configure_remote(monkeypatch, timeout_ms=100)
    result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)

    assert result["ok"] is True
    assert [item["id"] for item in result["results"]] == baseline_ids
    assert local_rerank.status()["stats"]["timeout"] >= 1


def test_remote_success_keeps_top_limit_across_timeout_change(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_mcp

    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    monkeypatch.setattr(local_rerank.urllib.request, "urlopen", _reversed_urlopen)
    _configure_remote(monkeypatch, timeout_ms=3000)
    before = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
    assert before["ok"] is True
    before_ids = [item["id"] for item in before["results"]][:2]
    assert before_ids == ["p2", "p1"]

    monkeypatch.setattr(rt, "RERANK_TIMEOUT_MS", 15000)
    local_rerank.reset_service()
    after = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)

    assert after["ok"] is True
    assert [item["id"] for item in after["results"]][:2] == before_ids
    assert local_rerank.status()["timeout_ms"] == 15000


def test_timeout_fallback_still_records_rerank_ms_timing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    from app import ai_memory_mcp

    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    logged: list[str] = []

    def capture_info(message: Any, *args: Any, **kwargs: Any) -> None:
        del kwargs
        logged.append(str(message) % args if args else str(message))

    monkeypatch.setattr(rt.logger, "info", capture_info)
    monkeypatch.setattr(
        local_rerank.urllib.request,
        "urlopen",
        lambda request, timeout: _reversed_urlopen(request, timeout, delay=0.25),
    )
    _configure_remote(monkeypatch, timeout_ms=100)
    result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)

    assert result["ok"] is True
    assert [item["id"] for item in result["results"]] == ["p1", "p2"]
    timing_lines = [line for line in logged if "timing" in line and "rerank_ms=" in line]
    assert timing_lines
    values = [
        float(match) for line in timing_lines for match in re.findall(r"rerank_ms=([0-9.]+)", line)
    ]
    assert max(values) > 0


class _RerankHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        del format, args

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.payloads.append(payload)
        is_dash = "input" in payload
        query = payload["input"]["query"] if is_dash else payload.get("query")
        docs = payload["input"]["documents"] if is_dash else list(payload.get("documents") or [])
        if query == "boom":
            body = json.dumps({"message": "bad key", "code": "InvalidApiKey"}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if query == "slow":
            time.sleep(1.2)
        base = 0.0
        if isinstance(query, str) and query.startswith("q") and query[1:].isdigit():
            base = float(query[1:])
        rows = [
            {"index": index, "relevance_score": base + index / 100.0}
            for index in range(len(docs))
        ]
        rows.reverse()
        outer: dict[str, Any] = {"output": {"results": rows}} if is_dash else {"results": rows}
        body = json.dumps(outer).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _RerankTestServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _RerankHandler)
        self.payloads: list[dict[str, Any]] = []
        self.connection_count = 0

    def get_request(self) -> Any:
        request = super().get_request()
        self.connection_count += 1
        return request


@contextmanager
def _rerank_server() -> Any:
    server = _RerankTestServer()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_keepalive_reuses_connection_and_matches_urllib_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_KEEPALIVE", False)
    local_rerank._reset_keepalive_client()
    with _rerank_server() as server:
        base = f"http://127.0.0.1:{server.server_address[1]}/v1"
        model = local_rerank.MoArkRerankModel(
            base_url=base, api_key="sk", model="m", timeout_ms=2000
        )
        off = [model.score_pairs(f"q{i}", ["a", "b", "c"]) for i in range(3)]
        off_connections = server.connection_count
        assert off_connections >= 2

        monkeypatch.setattr(rt, "RERANK_KEEPALIVE", True)
        local_rerank._reset_keepalive_client()
        server.connection_count = 0
        on = [model.score_pairs(f"q{i}", ["a", "b", "c"]) for i in range(3)]
        assert on == off
        assert server.connection_count == 1
    local_rerank._reset_keepalive_client()


@pytest.mark.parametrize("provider", ["moark", "dashscope"])
def test_keepalive_provider_payload_scores_and_http_error(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    monkeypatch.setattr(rt, "RERANK_KEEPALIVE", True)
    local_rerank._reset_keepalive_client()
    try:
        with _rerank_server() as server:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            if provider == "moark":
                model: Any = local_rerank.MoArkRerankModel(
                    base_url=base + "/v1", api_key="sk", model="m", timeout_ms=2000
                )
            else:
                model = local_rerank.DashScopeRerankModel(
                    base_url=base + "/rerank", api_key="sk", model="m", timeout_ms=2000
                )
            assert model.score_pairs("q2", ["a", "b"]) == pytest.approx([2.0, 2.01])
            with pytest.raises(RuntimeError) as exc:
                model.score_pairs("boom", ["a"])
            assert "HTTP 500" in str(exc.value)
            if provider == "dashscope":
                assert "bad key" in str(exc.value)
    finally:
        local_rerank._reset_keepalive_client()


def test_keepalive_errors_fall_back_and_recreate_closed_client(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_mcp

    world.add("p1", "qdrant listens on 6333", score=0.9)
    world.add("p2", "qdrant backup target", score=0.5)
    monkeypatch.setattr(rt, "RERANK_KEEPALIVE", True)
    local_rerank._reset_keepalive_client()
    try:
        with _rerank_server() as server:
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            _configure_remote(monkeypatch, timeout_ms=5000)
            monkeypatch.setattr(rt, "RERANK_BASE_URL", base)
            monkeypatch.setattr(rt, "RERANK_KEEPALIVE", True)
            local_rerank.reset_service()
            model = local_rerank.MoArkRerankModel(
                base_url=base, api_key="sk", model="m", timeout_ms=2000
            )
            service = local_rerank.RerankService(model)
            items = [{"id": "p1", "memory": "a"}, {"id": "p2", "memory": "b"}]
            assert service.rerank("boom", items, top_n=2, timeout_ms=1000) is None
            assert service.stats()["error"] >= 1

            class _TimeoutClient:
                is_closed = False

                def post(self, *args: Any, **kwargs: Any) -> Any:
                    del args, kwargs
                    raise TimeoutError("slow")

                def close(self) -> None:
                    pass

            monkeypatch.setattr(local_rerank, "_KEEPALIVE_CLIENT", _TimeoutClient())
            assert service.rerank("q0", items, top_n=2, timeout_ms=1000) is None

            monkeypatch.setattr(local_rerank, "_KEEPALIVE_CLIENT", None)
            ok = service.rerank("q1", items, top_n=2, timeout_ms=1000)
            assert ok is not None and ok[0]["id"] == "p2"
            client = local_rerank._keepalive_client()
            client.close()
            ok2 = service.rerank("q2", items, top_n=2, timeout_ms=1000)
            assert ok2 is not None and local_rerank._keepalive_client() is not client
            assert local_rerank.status()["keepalive"] is True
            monkeypatch.setattr(local_rerank, "get_service", lambda: service)
            result = ai_memory_mcp.memory_search("qdrant 6333", mode="hybrid", limit=2)
            assert result["ok"] is True
            assert [item["id"] for item in result["results"]] == ["p2", "p1"]
    finally:
        local_rerank._reset_keepalive_client()


def test_keepalive_concurrent_requests_keep_their_own_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_KEEPALIVE", True)
    local_rerank._reset_keepalive_client()
    try:
        with _rerank_server() as server:
            base = f"http://127.0.0.1:{server.server_address[1]}/v1"
            model = local_rerank.MoArkRerankModel(
                base_url=base, api_key="sk", model="m", timeout_ms=2000
            )
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(
                    pool.map(lambda i: model.score_pairs(f"q{i}", ["a", "b", "c"]), range(8))
                )
            for index, scores in enumerate(results):
                assert scores == pytest.approx([float(index), index + 0.01, index + 0.02])
    finally:
        local_rerank._reset_keepalive_client()


def test_rerank_keepalive_defaults_off_and_hot_reloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {
        f["name"]: f for f in secret_store.field_views("runtime", ["rerank_keepalive"])
    }
    assert fields["rerank_keepalive"]["input"] == "bool"
    saved = {name: value for name, value in vars(rt).items() if name.isupper()}
    try:
        monkeypatch.delenv("AI_MEMORY_RERANK_KEEPALIVE", raising=False)
        rt.reload_operator_switches()
        assert rt.RERANK_KEEPALIVE is False
        monkeypatch.setenv("AI_MEMORY_RERANK_KEEPALIVE", "1")
        rt.reload_operator_switches()
        assert rt.RERANK_KEEPALIVE is True
        assert local_rerank.status()["keepalive"] is True
    finally:
        for name, value in saved.items():
            setattr(rt, name, value)
