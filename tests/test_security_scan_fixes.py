"""安全扫描修复回归：探活与远程重排地址只允许 http(s)，拒绝 file://。"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
from pathlib import Path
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


def _has_usedforsecurity_false(node: Any) -> bool:
    return any(
        keyword.arg == "usedforsecurity"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is False
        for keyword in node.keywords
    )


def _is_weak_hash_call(node: ast.Call) -> bool:
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "hashlib"
    ):
        return False
    if func.attr in {"md5", "sha1"}:
        return True
    return (
        func.attr == "new"
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value in {"md5", "sha1"}
    )


def test_weak_hash_calls_explicitly_mark_non_security_use() -> None:
    root = Path(__file__).resolve().parents[1]
    violations: list[str] = []
    for target in (root / "app", root / "cli", root / "scripts", root / "guard_service.py"):
        files = [target] if target.is_file() else target.rglob("*.py")
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _is_weak_hash_call(node):
                    if not _has_usedforsecurity_false(node):
                        violations.append(f"{path.relative_to(root)}:{node.lineno}")
    assert violations == []


def test_weak_hash_fingerprints_keep_legacy_digests() -> None:
    from app import ai_memory_background

    text = "legacy fingerprint"
    expected_md5 = hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()
    payload: dict[str, Any] = {"data": "old", "hash": "old", "norm_hash": "old"}
    ai_memory_background._put_payload_text(payload, text)
    assert payload["hash"] == expected_md5

    match_filter = rt._text_match_filter(text)
    assert match_filter.should[1].match.value == expected_md5

    spec = importlib.util.spec_from_file_location(
        "ai_memory_cli_scan_fix", Path(__file__).resolve().parents[1] / "cli" / "ai-memory.py"
    )
    assert spec is not None and spec.loader is not None
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    expected_sha1 = hashlib.sha1(b"cache-key", usedforsecurity=False).hexdigest()[:16]
    assert cli._state_file("cache-key").name == f"{expected_sha1}.json"
