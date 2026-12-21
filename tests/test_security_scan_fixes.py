"""安全扫描修复回归：探活与远程重排地址只允许 http(s)，拒绝 file://。"""

from __future__ import annotations

from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import config_test, local_rerank


class _FakeResponse:
    status = 200

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


def _forbid_urlopen(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("invalid URL must not reach urlopen")

    monkeypatch.setattr(config_test.urllib.request, "urlopen", fail)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.test/models",
        "gopher://example.test/",
        "http://",
    ],
)
def test_model_probe_refuses_non_http_urls(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    _forbid_urlopen(monkeypatch)
    with pytest.raises(config_test.ProbeError):
        config_test._models({"base_url": url}, {})


def test_qdrant_probe_refuses_non_http_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_urlopen(monkeypatch)
    with pytest.raises(config_test.ProbeError):
        config_test._qdrant({"host": "file:///etc/passwd", "port": 6333}, {})


def test_webdav_probe_refuses_file_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_urlopen(monkeypatch)
    with pytest.raises(config_test.ProbeError):
        config_test._webdav({"url": "file:///srv/data"}, {})


def test_http_probe_url_is_still_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_urlopen(request: Any, **kwargs: Any) -> _FakeResponse:
        seen.append(request.full_url)
        return _FakeResponse()

    monkeypatch.setattr(config_test.urllib.request, "urlopen", fake_urlopen)
    assert config_test._models({"base_url": "https://llm.example/v1/"}, {}) == (
        "接口可用（HTTP 200）"
    )
    assert seen == ["https://llm.example/v1/models"]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x/y", "http://"])
def test_remote_rerank_providers_refuse_non_http_endpoints(url: str) -> None:
    with pytest.raises(RuntimeError):
        local_rerank.MoArkRerankModel(base_url=url, api_key="k", model="m")
    with pytest.raises(RuntimeError):
        local_rerank.DashScopeRerankModel(base_url=url, api_key="k", model="m")


def test_create_eval_model_reports_bad_remote_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "RERANK_PROVIDER", "moark")
    monkeypatch.setattr(rt, "RERANK_BASE_URL", "file:///etc/passwd")
    monkeypatch.setattr(rt, "RERANK_MODEL", "m")
    monkeypatch.setattr(rt, "RERANK_API_KEY", "k")
    with pytest.raises(RuntimeError, match="http"):
        local_rerank.create_eval_model("")
