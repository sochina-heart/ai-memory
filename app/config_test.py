"""Live connectivity checks for saved or draft service profiles.

Only the authenticated dashboard calls this. Every probe has a short timeout,
never writes anything, and redacts secret values from the message it returns.
"""

from __future__ import annotations

import asyncio
import base64
import ftplib
import logging
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

TIMEOUT_S = 4.0
_MODEL_KINDS = frozenset({"llm", "embedding", "rerank"})
logger = logging.getLogger("ai-memory-mcp")


class ProbeError(Exception):
    """The probe reached a verdict; the message is safe to show in the page."""


def probe(kind: str, public: Mapping[str, Any], secret: Mapping[str, str]) -> dict[str, Any]:
    """Return {ok, message, ms}. Only this shape leaves the server."""
    started = time.monotonic()
    try:
        message = _dispatch(kind, public, secret)
        return {"ok": True, "message": message, "ms": _elapsed(started)}
    except ProbeError as exc:
        return {"ok": False, "message": _redact(str(exc), secret), "ms": _elapsed(started)}
    except Exception as exc:  # noqa: BLE001 - the page needs a verdict, not a trace
        detail = f"{type(exc).__name__}: {exc}"
        return {"ok": False, "message": _redact(detail, secret), "ms": _elapsed(started)}


def _dispatch(kind: str, public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    if kind in _MODEL_KINDS:
        return _models(public, secret)
    if kind == "qdrant":
        return _qdrant(public, secret)
    if kind == "neo4j":
        return _neo4j(public, secret)
    if kind in {"redis", "garnet"}:
        return _redis(_text(secret, "url"))
    if kind == "nats":
        return _nats(_text(secret, "url"))
    if kind in {"cache", "queue"}:
        backend = _text(public, "backend", "memory")
        url = _text(secret, "url")
        if backend in {"memory", "sqlite"}:
            return f"{backend.upper()} 是进程内后端，无需建立外部连接"
        if backend in {"redis", "garnet"}:
            return _redis(url)
        if backend == "nats":
            return _nats(url)
        raise ProbeError(f"没有见过的后端：{backend}")
    if kind == "storage":
        return _storage(public, secret)
    raise ProbeError(f"{kind} 暂不支持测试连接")


def _checked_http_base(value: str, label: str) -> str:
    """Only http(s) URLs reach urlopen; file:// and other schemes are refused."""
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ProbeError(f"{label}只能使用 http:// 或 https:// 地址")
    return value


def _models(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    base = _text(public, "base_url").rstrip("/")
    if not base:
        raise ProbeError("接口地址为空")
    base = _checked_http_base(base, "接口地址")
    request = urllib.request.Request(f"{base}/models", headers={"Accept": "application/json"})
    api_key = _text(secret, "api_key")
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    try:
        # nosemgrep
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ProbeError("密钥被拒绝（401/403）") from exc
        raise ProbeError(f"接口返回 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProbeError(f"连不上接口地址（{_reason(exc)}）") from exc
    return f"接口可用（HTTP {status}）"


def _qdrant(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    host = _text(public, "host") or "127.0.0.1"
    https = _as_bool(public, "https")
    if "://" in host:
        base = _checked_http_base(host.rstrip("/"), "Qdrant 地址")
    else:
        scheme = "https" if https else "http"
        base = f"{scheme}://{host}:{_as_int(public, 'port', 6333)}"
    headers = {"Accept": "application/json"}
    api_key = _text(secret, "api_key")
    if api_key:
        headers["api-key"] = api_key
    context = ssl.create_default_context()
    ca = _text(public, "ca")
    if https and ca:
        context = ssl.create_default_context(cafile=ca)
        if not _as_bool(public, "tls_verify_hostname", True):
            logger.warning(
                "Qdrant probe disabled TLS hostname verification "
                "(tls_verify_hostname=false); "
                "a certificate for another name from this CA will be accepted"
            )
            context.check_hostname = False
    request = urllib.request.Request(f"{base}/collections", headers=headers)
    try:
        # nosemgrep
        with urllib.request.urlopen(request, timeout=TIMEOUT_S, context=context) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ProbeError("密钥被拒绝（401/403）") from exc
        raise ProbeError(f"Qdrant 返回 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProbeError(f"连不上 Qdrant（{_reason(exc)}）") from exc
    return f"Qdrant 可用（HTTP {status}）"


def _neo4j(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    uri = _text(public, "uri")
    if not uri:
        raise ProbeError("连接串为空")
    try:
        from neo4j import GraphDatabase
    except ImportError:
        return _tcp(uri, 7687, "Neo4j")
    if GraphDatabase is None:
        return _tcp(uri, 7687, "Neo4j")
    driver = GraphDatabase.driver(
        uri,
        auth=(_text(public, "user") or "neo4j", _text(secret, "password")),
        connection_timeout=TIMEOUT_S,
    )
    try:
        driver.verify_connectivity()
    except Exception as exc:  # noqa: BLE001 - driver raises many types
        raise ProbeError(f"Neo4j 连接失败（{_reason(exc)}）") from exc
    finally:
        driver.close()
    return "Neo4j 可用"


def _redis(url: str) -> str:
    if not url:
        raise ProbeError("地址为空")
    try:
        import redis
    except ImportError:
        return _tcp(url, 6379, "Redis")
    client = redis.Redis.from_url(url, socket_connect_timeout=TIMEOUT_S, socket_timeout=TIMEOUT_S)
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001 - redis raises many types
        raise ProbeError(f"Redis 连接失败（{_reason(exc)}）") from exc
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - closing must never mask the verdict
            pass
    return "连接成功（PING 有响应）"


def _nats(url: str) -> str:
    if not url:
        raise ProbeError("地址为空")
    try:
        import nats
    except ImportError:
        return _tcp(url, 4222, "NATS")

    async def connect() -> None:
        client = await nats.connect(
            url,
            connect_timeout=2.0,
            allow_reconnect=False,
            max_reconnect_attempts=0,
        )
        await client.close()

    try:
        # 接口可能正好运行在 ASGI 服务器的事件循环线程里, asyncio.run 不能在那里再开循环
        _run_in_thread(connect)
    except ProbeError:
        raise
    except Exception as exc:  # noqa: BLE001 - nats raises many types
        raise ProbeError(f"NATS 连接失败（{_reason(exc)}）") from exc
    return "NATS 可用"


def _storage(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    provider = _text(public, "provider") or "s3"
    if provider in {"s3", "oss", "minio"}:
        return _s3(public, secret, provider)
    if provider == "ftp":
        return _ftp(public, secret)
    if provider == "webdav":
        return _webdav(public, secret)
    raise ProbeError(f"没有见过的对象存储实现：{provider}")


def _s3(public: Mapping[str, Any], secret: Mapping[str, str], provider: str) -> str:
    from app import backup

    endpoint = _text(public, "endpoint")
    bucket = _text(public, "bucket")
    access_key = _text(secret, "access_key")
    secret_key = _text(secret, "secret_key")
    if not endpoint or not bucket:
        raise ProbeError("端点和桶都要填写")
    if not access_key or not secret_key:
        raise ProbeError("访问键和私密键都要填写")
    settings = backup.BackupSettings(
        target="s3",
        interval=0,
        keep=1,
        directory="",
        prefix="",
        s3_endpoint=endpoint,
        s3_bucket=bucket,
        s3_region=_text(public, "region") or "us-east-1",
        s3_access_key=access_key,
        s3_secret_key=secret_key,
        s3_prefix=_text(public, "prefix"),
        s3_path_style=_as_bool(public, "path_style", provider != "s3"),
        ftp_host="",
        ftp_port=21,
        ftp_user="",
        ftp_password="",
        ftp_dir="/",
        ftp_passive=True,
        webdav_url="",
        webdav_user="",
        webdav_password="",
        tls=_as_bool(public, "https", True),
        chunk_bytes=1,
        key="",
    )
    request = backup.s3_signed_request(
        settings,
        method="HEAD",
        name="",
        body=b"",
        now=datetime.now(UTC),
        content_type="application/octet-stream",
        bucket_root=True,
    )
    try:
        opener = urllib.request.build_opener(backup._NoRedirect)
        with opener.open(request, timeout=TIMEOUT_S) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ProbeError("凭据被拒绝或桶不可访问（403）") from exc
        if exc.code == 404:
            raise ProbeError("桶不存在（404）") from exc
        raise ProbeError(f"对象存储返回 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProbeError(f"连不上对象存储（{_reason(exc)}）") from exc
    return f"{provider.upper()} 可用（HTTP {status}）"


def _ftp(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    from app import backup

    host = _text(public, "host")
    if not host:
        raise ProbeError("主机为空")
    settings = backup.BackupSettings(
        target="ftp",
        interval=0,
        keep=1,
        directory="",
        prefix="",
        s3_endpoint="",
        s3_bucket="",
        s3_region="",
        s3_access_key="",
        s3_secret_key="",
        s3_prefix="",
        s3_path_style=True,
        ftp_host=host,
        ftp_port=_as_int(public, "port", 21),
        ftp_user=_text(secret, "user"),
        ftp_password=_text(secret, "password"),
        ftp_dir=_text(public, "directory") or "/",
        ftp_passive=_as_bool(public, "passive", True),
        webdav_url="",
        webdav_user="",
        webdav_password="",
        tls=_as_bool(public, "https", True),
        chunk_bytes=1,
        key="",
    )
    client = backup.ftp_client(settings.tls)
    try:
        client.connect(settings.ftp_host, settings.ftp_port, timeout=TIMEOUT_S)
        client.login(settings.ftp_user, settings.ftp_password)
        if isinstance(client, ftplib.FTP_TLS):
            client.prot_p()
        client.set_pasv(settings.ftp_passive)
        if settings.ftp_dir:
            client.cwd(settings.ftp_dir)
    except Exception as exc:  # noqa: BLE001 - ftplib raises many types
        raise ProbeError(f"FTP 连接失败（{_reason(exc)}）") from exc
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    return "FTP 可用"


def _webdav(public: Mapping[str, Any], secret: Mapping[str, str]) -> str:
    from app import backup

    url = _text(public, "url")
    if not url:
        raise ProbeError("地址为空")
    base = backup.apply_scheme(url, _as_bool(public, "https", True)).rstrip("/")
    base = _checked_http_base(base, "WebDAV 地址")
    headers = {"Depth": "0"}
    user = _text(secret, "user")
    password = _text(secret, "password")
    if user:
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    request = urllib.request.Request(base, headers=headers, method="PROPFIND")
    try:
        # nosemgrep
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ProbeError("凭据被拒绝（401/403）") from exc
        if exc.code == 404:
            raise ProbeError("地址不存在（404）") from exc
        raise ProbeError(f"WebDAV 返回 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProbeError(f"连不上 WebDAV（{_reason(exc)}）") from exc
    return f"WebDAV 可用（HTTP {status}）"


def _tcp(url: str, default_port: int, label: str) -> str:
    host, port = _host_port(url, default_port)
    if not host:
        raise ProbeError("地址为空")
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_S):
            pass
    except OSError as exc:
        raise ProbeError(f"{label} 端口连不上（{_reason(exc)}）") from exc
    return f"{label} 端口可达（TCP {host}:{port}）"


def _host_port(url: str, default_port: int) -> tuple[str, int]:
    text = url.strip()
    if "://" not in text:
        text = f"//{text}"
    parts = urllib.parse.urlsplit(text)
    host = parts.hostname or ""
    try:
        port = parts.port or default_port
    except ValueError:
        port = default_port
    return host, port


def _run_in_thread(factory: Any) -> None:
    """Run one async connect on a fresh thread so an outer loop never conflicts."""
    outcome: dict[str, BaseException] = {}

    def worker() -> None:
        try:
            asyncio.run(factory())
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="ai-memory-connect-probe", daemon=True)
    thread.start()
    thread.join(TIMEOUT_S + 1)
    if thread.is_alive():
        raise ProbeError("NATS 连接超时")
    error = outcome.get("error")
    if error is not None:
        raise error


def _elapsed(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _text(values: Mapping[str, Any], key: str, default: str = "") -> str:
    raw = values.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool):
        return "true" if raw else "false"
    return str(raw).strip()


def _as_int(values: Mapping[str, Any], key: str, default: int) -> int:
    text = _text(values, key)
    if not text:
        return default
    try:
        return int(text)
    except ValueError as exc:
        raise ProbeError(f"{key} 不是整数") from exc


def _as_bool(values: Mapping[str, Any], key: str, default: bool = False) -> bool:
    text = _text(values, key).lower()
    if not text:
        return default
    return text in {"1", "true", "yes", "on"}


def _reason(exc: BaseException) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return text[:160]


def _redact(text: str, secret: Mapping[str, str]) -> str:
    cleaned = text
    for value in secret.values():
        if value and len(value) >= 3:
            cleaned = cleaned.replace(value, "***")
    return cleaned[:300]
