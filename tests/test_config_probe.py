"""关掉 Qdrant TLS 主机名校验时必须留下告警。

两条路径各测一遍：配置页的「测试连接」（`app.config_test._qdrant`）和进程启动时
建客户端（`app.ai_memory_runtime._open_qdrant`）。都不连网：前者换掉 urlopen，
后者换掉 QdrantClient 和 require_dims。CA 用临时自签证书，够 create_default_context
打开即可。
"""

from __future__ import annotations

import logging
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import config_test

LOG = "ai-memory-mcp"
WARNING_PART = "hostname verification"


def _self_signed_pem(path: Path) -> Path:
    """写一张最小自签证书，供 `ssl.create_default_context(cafile=...)` 使用。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "qdrant-probe-test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return path


class _FakeResponse:
    status = 200

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False


@pytest.fixture()
def fake_urlopen(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """顶掉 urlopen，记下每次调用的参数，不建任何连接。"""
    calls: list[dict[str, Any]] = []

    def urlopen(request: Any, **kwargs: Any) -> _FakeResponse:
        calls.append({"request": request, **kwargs})
        return _FakeResponse()

    monkeypatch.setattr(config_test.urllib.request, "urlopen", urlopen)
    return calls


def _probe_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if WARNING_PART in record.getMessage()]


def test_qdrant_probe_warns_when_hostname_verification_is_off(
    tmp_path: Path, fake_urlopen: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    ca = _self_signed_pem(tmp_path / "qdrant-ca.pem")
    public = {
        "host": "qdrant.internal",
        "port": 6333,
        "https": True,
        "ca": str(ca),
        "tls_verify_hostname": False,
    }

    with caplog.at_level(logging.WARNING, logger=LOG):
        message = config_test._qdrant(public, {})

    assert message == "Qdrant 可用（HTTP 200）"
    assert len(fake_urlopen) == 1
    lines = _probe_lines(caplog)
    assert len(lines) == 1
    assert "tls_verify_hostname=false" in lines[0]
    # The warning must name the switch so the page can point at it.
    assert "TLS hostname verification" in lines[0]


def test_qdrant_probe_is_silent_with_hostname_verification_on(
    tmp_path: Path, fake_urlopen: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    ca = _self_signed_pem(tmp_path / "qdrant-ca.pem")
    # tls_verify_hostname 缺省就是 true。
    public = {"host": "qdrant.internal", "port": 6333, "https": True, "ca": str(ca)}

    with caplog.at_level(logging.WARNING, logger=LOG):
        message = config_test._qdrant(public, {})

    assert message == "Qdrant 可用（HTTP 200）"
    assert _probe_lines(caplog) == []
    context = fake_urlopen[0]["context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True


class _FakeQdrantClient:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


@pytest.fixture()
def qdrant_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """把运行时的 Qdrant 建连换成不连网的桩，返回 CA 路径。"""
    ca = _self_signed_pem(tmp_path / "qdrant-ca.pem")
    # `_open_qdrant` 读进程环境里的 API key；给一个假值，不连网。
    monkeypatch.setenv("AI_MEMORY_QDRANT_API_KEY", "test-qdrant-key")
    monkeypatch.setattr(rt, "QDRANT_HTTPS", True)
    monkeypatch.setattr(rt, "QDRANT_CA", str(ca))
    monkeypatch.setattr(rt, "VECTOR_STORE", "qdrant")
    monkeypatch.setattr(rt, "QdrantClient", _FakeQdrantClient)
    monkeypatch.setattr(rt.vectors_lib, "require_dims", lambda *_args, **_kwargs: None)
    # _open_qdrant 会写这个全局量；先交给 monkeypatch，结束后自动还原。
    monkeypatch.setattr(rt, "QDRANT_CLIENT", rt.QDRANT_CLIENT)
    return ca


def test_open_qdrant_warns_and_names_the_switch(
    qdrant_runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_TLS_VERIFY_HOSTNAME", False)

    with caplog.at_level(logging.WARNING, logger=LOG):
        client = rt._open_qdrant()

    assert isinstance(client, _FakeQdrantClient)
    assert rt.QDRANT_CLIENT is client
    assert client.kwargs["https"] is True
    lines = _probe_lines(caplog)
    assert len(lines) == 1
    assert "AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME" in lines[0]
    verify = client.kwargs["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert verify.check_hostname is False
    assert client.kwargs["grpc_options"]["root_certificates"] == qdrant_runtime.read_bytes()


def test_open_qdrant_is_silent_when_hostname_verification_stays_on(
    qdrant_runtime: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_TLS_VERIFY_HOSTNAME", True)

    with caplog.at_level(logging.WARNING, logger=LOG):
        client = rt._open_qdrant()

    assert _probe_lines(caplog) == []
    verify = client.kwargs["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert verify.check_hostname is True
