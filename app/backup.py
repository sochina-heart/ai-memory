"""Snapshot memories and upload the archive to FTP, S3, or WebDAV.

The archive holds payload text and the SQLite history file. Vectors stay in
Qdrant. Remote credentials are read from the environment and are not logged.
"""

from __future__ import annotations

import base64
import ftplib
import hashlib
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import ssl
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _defused_fromstring

logger = logging.getLogger("ai-memory-mcp")

_TARGETS = {
    "ftp": "ftp",
    "s3": "s3",
    "oss": "s3",
    "webdav": "webdav",
    "webdev": "webdav",
}


class BackupError(Exception):
    def __init__(self, message: str, *, local: str = "") -> None:
        super().__init__(message)
        self.local = local


# Restore reads the whole archive into memory. Cap the compressed blob, the
# member count, and each member so a poisoned remote object cannot OOM the process.
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 8
MAX_MEMBER_BYTES = 64 * 1024 * 1024
_ARCHIVE_NAMES = frozenset({"memories.json", "history.db", "graph.json"})


@dataclass(frozen=True)
class BackupTarget:
    """One independent upload destination."""

    target: str
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_prefix: str = "ai-memory"
    s3_path_style: bool = True
    ftp_host: str = ""
    ftp_port: int = 21
    ftp_user: str = ""
    ftp_password: str = ""
    ftp_dir: str = "/"
    ftp_passive: bool = True
    webdav_url: str = ""
    webdav_user: str = ""
    webdav_password: str = ""
    tls: bool = True


@dataclass(frozen=True)
class BackupSettings:
    target: str
    interval: int
    keep: int
    directory: str
    prefix: str
    s3_endpoint: str
    s3_bucket: str
    s3_region: str
    s3_access_key: str
    s3_secret_key: str
    s3_prefix: str
    s3_path_style: bool
    ftp_host: str
    ftp_port: int
    ftp_user: str
    ftp_password: str
    ftp_dir: str
    ftp_passive: bool
    webdav_url: str
    webdav_user: str
    webdav_password: str
    tls: bool
    chunk_bytes: int
    key: str
    tls_ca_file: str = ""
    replicas: tuple[BackupTarget, ...] = ()


def normalize_target(value: str) -> str:
    text = (value or "").strip().lower()
    if not text or text in {"local", "none", "off"}:
        return ""
    try:
        return _TARGETS[text]
    except KeyError as exc:
        allowed = "ftp, s3, oss, webdav, webdev"
        raise BackupError(f"AI_MEMORY_BACKUP_TARGET must be one of: {allowed}") from exc


def _text(env: Mapping[str, str], name: str, default: str = "") -> str:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip()


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise BackupError(f"{name} must be an integer") from exc


def _flag(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _port(value: Any, default: int) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise BackupError("AI_MEMORY_BACKUP_REPLICAS_JSON has an invalid port") from exc


def _load_replicas(env: Mapping[str, str]) -> tuple[BackupTarget, ...]:
    raw = _text(env, "AI_MEMORY_BACKUP_REPLICAS_JSON")
    if not raw:
        return ()
    try:
        items = json.loads(raw)
    except ValueError as exc:
        raise BackupError("AI_MEMORY_BACKUP_REPLICAS_JSON must be a JSON list") from exc
    if not isinstance(items, list):
        raise BackupError("AI_MEMORY_BACKUP_REPLICAS_JSON must be a JSON list")
    replicas: list[BackupTarget] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise BackupError("AI_MEMORY_BACKUP_REPLICAS_JSON contains an invalid item")
        target = normalize_target(str(item.get("target") or ""))
        if not target:
            continue
        replicas.append(
            BackupTarget(
                target=target,
                s3_endpoint=str(item.get("s3_endpoint") or ""),
                s3_bucket=str(item.get("s3_bucket") or ""),
                s3_region=str(item.get("s3_region") or "us-east-1"),
                s3_access_key=str(item.get("s3_access_key") or ""),
                s3_secret_key=str(item.get("s3_secret_key") or ""),
                s3_prefix=str(item.get("s3_prefix") or "ai-memory"),
                s3_path_style=_flag(item.get("s3_path_style"), True),
                ftp_host=str(item.get("ftp_host") or ""),
                ftp_port=_port(item.get("ftp_port"), 21),
                ftp_user=str(item.get("ftp_user") or ""),
                ftp_password=str(item.get("ftp_password") or ""),
                ftp_dir=str(item.get("ftp_dir") or "/"),
                ftp_passive=_flag(item.get("ftp_passive"), True),
                webdav_url=str(item.get("webdav_url") or ""),
                webdav_user=str(item.get("webdav_user") or ""),
                webdav_password=str(item.get("webdav_password") or ""),
                tls=_flag(item.get("tls"), True),
            )
        )
    return tuple(replicas)


def load_settings(env: Mapping[str, str], *, directory: str) -> BackupSettings:
    replicas = _load_replicas(env)
    return BackupSettings(
        target=normalize_target(_text(env, "AI_MEMORY_BACKUP_TARGET")),
        interval=max(0, _int(env, "AI_MEMORY_BACKUP_INTERVAL", 0)),
        keep=max(1, _int(env, "AI_MEMORY_BACKUP_KEEP", 5)),
        directory=_text(env, "AI_MEMORY_BACKUP_DIR", directory),
        prefix=_text(env, "AI_MEMORY_BACKUP_PREFIX", "ai-memory"),
        s3_endpoint=_text(env, "AI_MEMORY_S3_ENDPOINT"),
        s3_bucket=_text(env, "AI_MEMORY_S3_BUCKET"),
        s3_region=_text(env, "AI_MEMORY_S3_REGION", "us-east-1"),
        s3_access_key=_text(env, "AI_MEMORY_S3_ACCESS_KEY"),
        s3_secret_key=_text(env, "AI_MEMORY_S3_SECRET_KEY"),
        s3_prefix=_text(env, "AI_MEMORY_S3_PREFIX", "ai-memory"),
        s3_path_style=_bool(env, "AI_MEMORY_S3_PATH_STYLE", True),
        ftp_host=_text(env, "AI_MEMORY_FTP_HOST"),
        ftp_port=_int(env, "AI_MEMORY_FTP_PORT", 21),
        ftp_user=_text(env, "AI_MEMORY_FTP_USER"),
        ftp_password=_text(env, "AI_MEMORY_FTP_PASSWORD"),
        ftp_dir=_text(env, "AI_MEMORY_FTP_DIR", "/"),
        ftp_passive=_bool(env, "AI_MEMORY_FTP_PASSIVE", True),
        webdav_url=_text(env, "AI_MEMORY_WEBDAV_URL"),
        webdav_user=_text(env, "AI_MEMORY_WEBDAV_USER"),
        webdav_password=_text(env, "AI_MEMORY_WEBDAV_PASSWORD"),
        tls=_bool(env, "AI_MEMORY_BACKUP_TLS", True),
        chunk_bytes=max(1, _int(env, "AI_MEMORY_BACKUP_CHUNK_BYTES", 8 * 1024 * 1024)),
        key=_text(env, "AI_MEMORY_BACKUP_KEY"),
        tls_ca_file=_text(env, "AI_MEMORY_BACKUP_CA_FILE"),
        replicas=replicas,
    )


def _target_settings(settings: BackupSettings, replica: BackupTarget) -> BackupSettings:
    """View the same backup policy through one independent destination."""
    return replace(
        settings,
        target=replica.target,
        s3_endpoint=replica.s3_endpoint,
        s3_bucket=replica.s3_bucket,
        s3_region=replica.s3_region,
        s3_access_key=replica.s3_access_key,
        s3_secret_key=replica.s3_secret_key,
        s3_prefix=replica.s3_prefix,
        s3_path_style=replica.s3_path_style,
        ftp_host=replica.ftp_host,
        ftp_port=replica.ftp_port,
        ftp_user=replica.ftp_user,
        ftp_password=replica.ftp_password,
        ftp_dir=replica.ftp_dir,
        ftp_passive=replica.ftp_passive,
        webdav_url=replica.webdav_url,
        webdav_user=replica.webdav_user,
        webdav_password=replica.webdav_password,
        tls=replica.tls,
        replicas=(),
    )


def _all_targets(settings: BackupSettings) -> list[BackupSettings]:
    targets: list[BackupSettings] = []
    if settings.target:
        targets.append(replace(settings, replicas=()))
    for replica in settings.replicas:
        if replica.target:
            targets.append(_target_settings(settings, replica))
    return targets


def remote_key_error(settings: BackupSettings) -> str | None:
    """Refuse a remote upload of plaintext. Download and listing stay allowed."""
    if not _all_targets(settings) or settings.key:
        return None
    return "remote backup requires AI_MEMORY_BACKUP_KEY"


def _requirement_error_one(settings: BackupSettings) -> str | None:
    if settings.target == "":
        return None
    if settings.target == "s3":
        missing = [
            name
            for name, value in (
                ("AI_MEMORY_S3_ENDPOINT", settings.s3_endpoint),
                ("AI_MEMORY_S3_BUCKET", settings.s3_bucket),
                ("AI_MEMORY_S3_ACCESS_KEY", settings.s3_access_key),
                ("AI_MEMORY_S3_SECRET_KEY", settings.s3_secret_key),
            )
            if not value
        ]
        if missing:
            return "S3 backup is missing " + ", ".join(missing)
        return None
    if settings.target == "ftp":
        if not settings.ftp_host:
            return "FTP backup is missing AI_MEMORY_FTP_HOST"
        return None
    if not settings.webdav_url:
        return "WebDAV backup is missing AI_MEMORY_WEBDAV_URL"
    return None


def requirement_error(settings: BackupSettings) -> str | None:
    for index, target in enumerate(_all_targets(settings)):
        problem = _requirement_error_one(target)
        if problem:
            return problem if index == 0 else f"backup replica {index}: {problem}"
    return None


_DAILY_AT = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_daily_at(value: str) -> tuple[int, int] | None:
    """`HH:MM` local time. Blank means unset; anything else is a configuration error."""
    text = (value or "").strip()
    if not text:
        return None
    match = _DAILY_AT.fullmatch(text)
    if match is None:
        raise BackupError("AI_MEMORY_BACKUP_AT must be HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise BackupError("AI_MEMORY_BACKUP_AT must be HH:MM")
    return hour, minute


def seconds_until_local_at(now: datetime, hour: int, minute: int) -> float:
    """Seconds until the next local `hour:minute`, so a sleep loop never spins."""
    local = now.astimezone() if now.tzinfo is not None else now
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return max(0.0, (target - local).total_seconds())


def archive_name(prefix: str, when: datetime) -> str:
    stamp = when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    label = (prefix or "ai-memory").strip("/") or "ai-memory"
    return f"{label}-{stamp}.tar.gz"


def artifact_name(prefix: str, kind: str, when: datetime, suffix: str) -> str:
    """Name one non-memory backup artifact with an explicit kind and suffix."""
    stamp = when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    label = (prefix or "ai-memory").strip("/") or "ai-memory"
    marker = kind.strip("-") or "artifact"
    return f"{label}-{marker}-{stamp}{suffix}"


def build_archive(
    memories: Sequence[Mapping[str, Any]],
    history: bytes | None,
    *,
    created_at: str,
    graph: Mapping[str, Any] | None = None,
) -> bytes:
    """Pack memories, the history DB, and the Neo4j projection into one tarball."""
    document = {
        "version": 1,
        "created_at": created_at,
        "count": len(memories),
        "memories": list(memories),
    }
    payload = json.dumps(document, ensure_ascii=False, default=str).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        _add_bytes(archive, "memories.json", payload)
        if history:
            _add_bytes(archive, "history.db", history)
        if graph is not None:
            graph_bytes = json.dumps(graph, ensure_ascii=False, default=str).encode()
            _add_bytes(archive, "graph.json", graph_bytes)
    return buffer.getvalue()


ARCHIVE_MAGIC = b"MEM0BAK1"
_ARCHIVE_MAGIC = ARCHIVE_MAGIC


def _aes_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encryption_key(secret: str) -> bytes:
    """Derive the AES-256 key shared by in-memory and streaming backup formats."""
    return _aes_key(secret)


def seal_archive(blob: bytes, secret: str) -> bytes:
    """Encrypt a finished tarball. An empty secret leaves the bytes unchanged."""
    if not secret:
        return blob
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    sealed = AESGCM(_aes_key(secret)).encrypt(nonce, blob, _ARCHIVE_MAGIC)
    return _ARCHIVE_MAGIC + nonce + sealed


def open_archive(blob: bytes, secret: str) -> bytes:
    """Return the tarball. Legacy gzip bytes pass through. A bad key fails closed."""
    if not blob.startswith(_ARCHIVE_MAGIC):
        return blob
    if not secret:
        raise BackupError("backup is encrypted; set AI_MEMORY_BACKUP_KEY")
    header = len(_ARCHIVE_MAGIC) + 12
    if len(blob) < header + 16:
        raise BackupError("backup archive is truncated")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        return AESGCM(_aes_key(secret)).decrypt(
            blob[len(_ARCHIVE_MAGIC) : header],
            blob[header:],
            _ARCHIVE_MAGIC,
        )
    except Exception as exc:
        raise BackupError("backup key is wrong or the archive is damaged") from exc


def _add_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mtime = 0
    archive.addfile(info, io.BytesIO(payload))


def read_archive(
    blob: bytes,
    *,
    max_blob_bytes: int = MAX_ARCHIVE_BYTES,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_member_bytes: int = MAX_MEMBER_BYTES,
) -> dict[str, bytes]:
    """Read the three known members. Other names, links, and oversized blobs are refused."""
    if len(blob) > max_blob_bytes:
        raise BackupError("backup archive is too large")
    found: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
        members = archive.getmembers()
        if len(members) > max_members:
            raise BackupError("backup archive has too many members")
        for member in members:
            name = Path(member.name).name
            if name not in _ARCHIVE_NAMES or not member.isfile():
                continue
            if member.size < 0 or member.size > max_member_bytes:
                raise BackupError(f"backup member {name} is too large")
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            payload = extracted.read(max_member_bytes + 1)
            if len(payload) > max_member_bytes:
                raise BackupError(f"backup member {name} is too large")
            found[name] = payload
    return found


def read_sqlite_snapshot(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        with tempfile.NamedTemporaryFile() as temporary:
            destination = sqlite3.connect(temporary.name)
            try:
                source.backup(destination)
            finally:
                destination.close()
            temporary.seek(0)
            return temporary.read()
    finally:
        source.close()


def prune_local(
    directory: Path,
    keep: int,
    *,
    prefix: str = "",
    kind: str = "",
    suffix: str = ".tar.gz",
) -> None:
    files = sorted(
        (
            path
            for path in directory.glob(f"*{suffix}")
            if not kind
            or owned_archive_name(path.name, prefix=prefix, kind=kind, suffix=suffix)
        ),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    kept = {path.name for path in files[: max(1, keep)]}
    for old in files[max(1, keep) :]:
        old.unlink(missing_ok=True)
        for state in directory.glob(f"{old.name}.*"):
            if state.is_file():
                state.unlink(missing_ok=True)
    # Drop orphan upload state whose archive is already gone and not kept.
    for state in directory.glob(f"*{suffix}.upload.json"):
        name = state.name[: -len(".upload.json")]
        if name not in kept and not (directory / name).is_file():
            state.unlink(missing_ok=True)


def owned_archive_name(
    name: str,
    prefix: str = "",
    *,
    kind: str = "",
    suffix: str = ".tar.gz",
) -> bool:
    """True when basename matches this service's artifact pattern."""
    label = (prefix or "ai-memory").strip("/") or "ai-memory"
    marker = f"{kind.strip('-')}-" if kind.strip("-") else ""
    base = Path(name).name
    return base.startswith(f"{label}-{marker}") and base.endswith(suffix)


def pending_upload_name(
    directory: Path,
    prefix: str = "",
    *,
    kind: str = "",
    suffix: str = ".tar.gz",
) -> str | None:
    """Reuse the newest incomplete multipart / chunked upload name, if any."""
    states = sorted(
        directory.glob(f"*{suffix}.upload.json"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for state in states:
        name = state.name[: -len(".upload.json")]
        if owned_archive_name(name, prefix, kind=kind, suffix=suffix):
            return name
    return None


def upload_state_matches(state_path: Path | None, body: bytes) -> bool:
    """True when resume state was written for exactly these archive bytes."""
    if state_path is None or not state_path.is_file():
        return False
    state = _load_json(state_path)
    return bool(state) and state.get("sha256") == _sha256_hex(body)


def abandon_upload_state(
    settings: BackupSettings,
    name: str,
    state_path: Path,
    *,
    opener: Opener | None = None,
    now: datetime | None = None,
) -> None:
    """Drop a stale resume state. Abort S3 multipart / delete WebDAV partials first.

    Raises BackupError when a remote abort/delete fails so the upload_id is kept
    for the next retry. Local state is only cleared after remote cleanup succeeds.
    """
    if not state_path.is_file():
        return
    state = _load_json(state_path)
    upload_id = str(state.get("upload_id") or "")
    moment = now or datetime.now(UTC)
    sender = opener or _urlopen
    if settings.target == "s3" and upload_id:
        if not _abort_s3_multipart(settings, name, upload_id, sender, moment):
            raise BackupError("s3 abort of stale multipart failed")
    elif settings.target == "webdav":
        delete_remote_archive(settings, name, opener=sender, now=moment)
    _clear_state(state_path)


def _sha256_hex(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def _uri_encode(value: str) -> str:
    return urllib.parse.quote(value, safe="-_.~")


def _host_netloc(parts: urllib.parse.SplitResult) -> str:
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port is not None else host


def apply_scheme(url: str, tls: bool) -> str:
    """Force http or https. A missing scheme follows the switch.

    Userinfo is dropped so credentials never end up in request URLs, logs, or
    backup state; configure the dedicated user/password settings instead.
    """
    raw = (url or "").strip()
    if "://" not in raw:
        raw = "https://" + raw
    parts = urllib.parse.urlsplit(raw)
    scheme = "https" if tls else "http"
    return urllib.parse.urlunsplit((scheme, _host_netloc(parts), parts.path, parts.query, ""))


def chunk_spans(size: int, chunk: int) -> list[tuple[int, int]]:
    step = max(1, chunk)
    spans: list[tuple[int, int]] = []
    start = 0
    while start < size:
        end = min(size, start + step)
        spans.append((start, end))
        start = end
    return spans


def _canonical_query(query: Mapping[str, str]) -> str:
    return "&".join(f"{_uri_encode(key)}={_uri_encode(query[key])}" for key in sorted(query))


def s3_signed_request(
    settings: BackupSettings,
    *,
    method: str,
    name: str,
    body: bytes,
    now: datetime,
    content_type: str,
    query: Mapping[str, str] | None = None,
    bucket_root: bool = False,
) -> urllib.request.Request:
    """SigV4 request. AI_MEMORY_BACKUP_TLS chooses http or https."""
    endpoint = apply_scheme(settings.s3_endpoint, settings.tls)
    parts = urllib.parse.urlsplit(endpoint)
    scheme = parts.scheme
    host = parts.netloc
    base = parts.path.rstrip("/")
    key = _object_key(settings.s3_prefix, name)
    encoded_key = "/".join(_uri_encode(segment) for segment in key.split("/") if segment)
    path_style = settings.s3_path_style or bool(base)
    if bucket_root:
        canonical_uri = "/" + _uri_encode(settings.s3_bucket) if path_style else "/"
        url_host = host if path_style else f"{settings.s3_bucket}.{host}"
    elif path_style:
        segments = [
            segment
            for segment in (base.strip("/"), _uri_encode(settings.s3_bucket), encoded_key)
            if segment
        ]
        canonical_uri = "/" + "/".join(segments)
        url_host = host
    else:
        canonical_uri = "/" + encoded_key
        url_host = f"{settings.s3_bucket}.{host}"
    amz_date = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    payload_hash = _sha256_hex(body)
    signed = {
        "content-type": content_type,
        "host": url_host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    canonical_headers = "".join(f"{header}:{signed[header]}\n" for header in sorted(signed))
    signed_headers = ";".join(sorted(signed))
    canonical_query = _canonical_query(query or {})
    canonical_request = "\n".join(
        [
            method,
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    scope = f"{date_stamp}/{settings.s3_region}/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, _sha256_hex(canonical_request.encode())]
    )
    signing_key = _hmac(
        _hmac(
            _hmac(_hmac(f"AWS4{settings.s3_secret_key}".encode(), date_stamp), settings.s3_region),
            "s3",
        ),
        "aws4_request",
    )
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (
        "AWS4-HMAC-SHA256 "
        f"Credential={settings.s3_access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, "
        f"Signature={signature}"
    )
    url = f"{scheme}://{url_host}{canonical_uri}"
    if canonical_query:
        url = f"{url}?{canonical_query}"
    headers = {
        "Content-Type": content_type,
        "Host": url_host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": authorization,
    }
    data = None if method in {"GET", "HEAD"} else body
    return urllib.request.Request(url, data=data, headers=headers, method=method)


def s3_object_request(
    settings: BackupSettings,
    name: str,
    body: bytes,
    *,
    now: datetime,
) -> urllib.request.Request:
    """Build a path-style or virtual-hosted SigV4 PUT for an S3-compatible bucket."""
    return s3_signed_request(
        settings,
        method="PUT",
        name=name,
        body=body,
        now=now,
        content_type="application/gzip",
    )


def _object_key(prefix: str, name: str) -> str:
    folder = prefix.strip("/")
    if not folder:
        return name
    return f"{folder}/{name}"


def _webdav_url(settings: BackupSettings, name: str = "") -> str:
    base = apply_scheme(settings.webdav_url, settings.tls).rstrip("/")
    if not name:
        return base
    return base + "/" + urllib.parse.quote(name)


def _webdav_headers(settings: BackupSettings) -> dict[str, str]:
    headers: dict[str, str] = {}
    if settings.webdav_user:
        token = f"{settings.webdav_user}:{settings.webdav_password}".encode()
        headers["Authorization"] = "Basic " + _b64(token)
    return headers


def webdav_request(settings: BackupSettings, name: str, body: bytes) -> urllib.request.Request:
    headers = _webdav_headers(settings)
    headers["Content-Type"] = "application/gzip"
    return urllib.request.Request(
        _webdav_url(settings, name), data=body, headers=headers, method="PUT"
    )


def webdav_mkcol(settings: BackupSettings) -> urllib.request.Request:
    return urllib.request.Request(
        _webdav_url(settings), headers=_webdav_headers(settings), method="MKCOL"
    )


def _b64(payload: bytes) -> str:
    return base64.b64encode(payload).decode()


def ftp_client(tls: bool, *, ca_file: str = "") -> ftplib.FTP:
    """Plain FTP when the switch is off, explicit TLS when it is on.

    FTPS always verifies the server certificate and hostname. A private CA can
    be supplied with AI_MEMORY_BACKUP_CA_FILE instead of disabling checks.
    """
    if tls:
        context = ssl.create_default_context()
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
        return ftplib.FTP_TLS(context=context)
    # nosemgrep
    return ftplib.FTP()


def public_url(url: str) -> str:
    """URL safe for logs and state files: no userinfo, query, or fragment."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, _host_netloc(parts), parts.path, "", ""))


def _enter_ftp_dir(ftp: Any, directory: str) -> str:
    try:
        ftp.cwd("/")
    except Exception:
        # Some servers refuse CWD /; the absolute paths built below still work.
        logger.debug("ftp cwd / failed", exc_info=True)
    parts = [part for part in directory.replace("\\", "/").split("/") if part]
    for part in parts:
        try:
            ftp.cwd(part)
        except Exception:
            ftp.mkd(part)
            ftp.cwd(part)
    folder = "/" + "/".join(parts)
    return folder


class _BodySource:
    """Size, digest, and random-access reads for one upload body."""

    def __init__(
        self,
        size: int,
        digest: str,
        reader: Callable[[int, int], bytes],
    ) -> None:
        self.size = size
        self.digest = digest
        self._reader = reader

    def read(self, start: int, end: int) -> bytes:
        return self._reader(start, end)


def _bytes_source(body: bytes) -> _BodySource:
    return _BodySource(len(body), _sha256_hex(body), lambda start, end: body[start:end])


def _file_source(path: Path) -> _BodySource:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        while chunk := reader.read(1024 * 1024):
            digest.update(chunk)

    def read(start: int, end: int) -> bytes:
        with path.open("rb") as reader:
            reader.seek(start)
            return reader.read(max(0, end - start))

    return _BodySource(path.stat().st_size, digest.hexdigest(), read)


def store_ftp(ftp: Any, directory: str, name: str, body: bytes) -> str:
    folder = _enter_ftp_dir(ftp, directory)
    ftp.storbinary(f"STOR {name}", io.BytesIO(body))
    if folder == "/":
        return "/" + name
    return folder + "/" + name


def _store_ftp_source(
    ftp: Any,
    directory: str,
    name: str,
    source: _BodySource,
    chunk: int,
    offset: int = 0,
    on_progress: Callable[[int], None] | None = None,
) -> str:
    """Upload in chunks. REST resumes a later chunk after a dropped connection."""
    folder = _enter_ftp_dir(ftp, directory)
    position = max(0, offset)
    step = max(1, chunk)
    while position < source.size:
        end = min(source.size, position + step)
        if position:
            # REST answers 350, which voidcmd rejects because it only accepts 2xx.
            ftp.sendcmd(f"REST {position}")
        ftp.storbinary(f"STOR {name}", io.BytesIO(source.read(position, end)))
        position = end
        if on_progress is not None:
            on_progress(position)
    if folder == "/":
        return "/" + name
    return folder + "/" + name


def store_ftp_chunks(
    ftp: Any,
    directory: str,
    name: str,
    body: bytes,
    chunk: int,
    offset: int = 0,
    on_progress: Callable[[int], None] | None = None,
) -> str:
    """Byte-compatible wrapper kept for existing callers."""
    return _store_ftp_source(
        ftp, directory, name, _bytes_source(body), chunk, offset, on_progress
    )


Opener = Callable[[urllib.request.Request], Any]
FtpFactory = Callable[[], Any]


def _upload_source_single(
    settings: BackupSettings,
    name: str,
    source: _BodySource,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    state_path: Path | None = None,
) -> str:
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    moment = now or datetime.now(UTC)
    sender = opener or _urlopen
    if settings.target == "s3":
        if source.size > settings.chunk_bytes:
            return _upload_s3_multipart(settings, name, source, sender, moment, state_path)
        # Single PUT must not resume multipart parts / stale state from a prior attempt.
        if state_path is not None and state_path.is_file():
            abandon_upload_state(settings, name, state_path, opener=sender, now=moment)
        request = s3_object_request(settings, name, source.read(0, source.size), now=moment)
        _send(sender, request, "s3")
        return public_url(request.full_url)
    if settings.target == "webdav":
        _send(sender, webdav_mkcol(settings), "webdav", ignore={301, 405})
        if source.size > settings.chunk_bytes:
            return _upload_webdav_chunks(settings, name, source, sender, state_path)
        if state_path is not None and state_path.is_file():
            abandon_upload_state(settings, name, state_path, opener=sender, now=moment)
        request = webdav_request(settings, name, source.read(0, source.size))
        _send(sender, request, "webdav")
        return public_url(request.full_url)
    if settings.target == "ftp":
        factory = ftp_factory or (lambda: _connect_ftp(settings))
        ftp = factory()
        try:
            if source.size > settings.chunk_bytes:
                if state_path is not None and state_path.is_file():
                    prior = _load_json(state_path)
                    if prior and prior.get("sha256") != source.digest:
                        _clear_state(state_path)
                offset = _state_offset(state_path)

                def _remember(position: int) -> None:
                    _save_json(state_path, {"offset": position, "sha256": source.digest})

                remote = _store_ftp_source(
                    ftp,
                    settings.ftp_dir,
                    name,
                    source,
                    settings.chunk_bytes,
                    offset,
                    _remember,
                )
                _clear_state(state_path)
                return remote
            if state_path is not None and state_path.is_file():
                _clear_state(state_path)
            return store_ftp(ftp, settings.ftp_dir, name, source.read(0, source.size))
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("ftp upload failed") from exc
        finally:
            quit_ftp = getattr(ftp, "quit", None)
            if quit_ftp is not None:
                try:
                    quit_ftp()
                except Exception:
                    logger.debug("ftp quit failed", exc_info=True)
    raise BackupError("backup target is not configured")


def _upload_source(
    settings: BackupSettings,
    name: str,
    source: _BodySource,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    state_path: Path | None = None,
) -> str:
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    targets = _all_targets(settings)
    if not targets:
        raise BackupError("backup target is not configured")
    primary_remote = ""
    errors: list[str] = []
    for index, target in enumerate(targets):
        target_state = state_path
        if target_state is not None and index:
            target_state = target_state.with_name(f"{target_state.name}.replica{index}")
        try:
            remote = _upload_source_single(
                target,
                name,
                source,
                opener=opener,
                ftp_factory=ftp_factory,
                now=now,
                state_path=target_state,
            )
        except BackupError as exc:
            errors.append(str(exc) if index == 0 else f"backup replica {index}: {exc}")
            continue
        if index == 0:
            primary_remote = remote
    if errors:
        raise BackupError("; ".join(errors))
    return primary_remote


def upload(
    settings: BackupSettings,
    name: str,
    body: bytes,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    state_path: Path | None = None,
) -> str:
    """Upload one in-memory artifact."""
    return _upload_source(
        settings,
        name,
        _bytes_source(body),
        opener=opener,
        ftp_factory=ftp_factory,
        now=now,
        state_path=state_path,
    )


def upload_file(
    settings: BackupSettings,
    name: str,
    path: Path,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    state_path: Path | None = None,
) -> str:
    """Upload one file without reading the whole artifact into memory."""
    return _upload_source(
        settings,
        name,
        _file_source(path),
        opener=opener,
        ftp_factory=ftp_factory,
        now=now,
        state_path=state_path,
    )


def _connect_ftp(settings: BackupSettings) -> ftplib.FTP:
    ftp = ftp_client(settings.tls, ca_file=settings.tls_ca_file)
    try:
        ftp.connect(settings.ftp_host, settings.ftp_port, timeout=60)
        ftp.login(settings.ftp_user, settings.ftp_password)
        if isinstance(ftp, ftplib.FTP_TLS):
            ftp.prot_p()
    except Exception as exc:
        raise BackupError("ftp connection failed") from exc
    ftp.set_pasv(settings.ftp_passive)
    return ftp


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_301(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raise BackupError(f"remote storage redirected ({code})")

    http_error_302 = http_error_301
    http_error_303 = http_error_301
    http_error_307 = http_error_301
    http_error_308 = http_error_301


def _urlopen(request: urllib.request.Request) -> Any:
    opener = urllib.request.build_opener(_NoRedirect)
    return opener.open(request, timeout=120)


def _send(
    opener: Opener,
    request: urllib.request.Request,
    label: str,
    *,
    ignore: set[int] | None = None,
) -> None:
    _exchange(opener, request, label, ignore=ignore)


def _exchange(
    opener: Opener,
    request: urllib.request.Request,
    label: str,
    *,
    ignore: set[int] | None = None,
) -> tuple[int, Any, bytes]:
    try:
        with opener(request) as response:
            status = int(getattr(response, "status", None) or response.getcode())
            headers = getattr(response, "headers", {})
            reader = getattr(response, "read", None)
            payload = reader() if reader else b""
    except BackupError:
        raise
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        payload = exc.read() if hasattr(exc, "read") else b""
        if status in (ignore or set()):
            return status, exc.headers, payload
        raise BackupError(f"{label} upload failed ({status})") from exc
    except Exception as exc:
        raise BackupError(f"{label} upload failed") from exc
    if status in (ignore or set()):
        return status, headers, payload
    if status >= 300:
        raise BackupError(f"{label} upload failed ({status})")
    return status, headers, payload


def _header(headers: Any, name: str) -> str:
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    value = getter(name) or getter(name.lower()) or ""
    return str(value).strip()


def _load_json(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_json(path: Path | None, payload: Mapping[str, Any]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def _clear_state(path: Path | None) -> None:
    if path is not None and path.is_file():
        path.unlink()


def _state_offset(path: Path | None) -> int:
    raw = _load_json(path).get("offset", 0)
    return raw if isinstance(raw, int) and raw >= 0 else 0


def _xml_root(blob: bytes) -> ET.Element:
    try:
        return _defused_fromstring(blob)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise BackupError("remote storage returned invalid XML") from exc


def _xml_texts(blob: bytes, name: str) -> list[str]:
    if not blob:
        return []
    root = _xml_root(blob)
    found: list[str] = []
    for element in root.iter():
        if element.tag.endswith(name) and element.text and element.text.strip():
            found.append(element.text.strip())
    return found


def _xml_parts(blob: bytes) -> dict[int, str]:
    if not blob:
        return {}
    root = _xml_root(blob)
    found: dict[int, str] = {}
    for part in root.iter():
        if not part.tag.endswith("Part"):
            continue
        number = ""
        etag = ""
        for child in list(part):
            if child.tag.endswith("PartNumber") and child.text:
                number = child.text.strip()
            elif child.tag.endswith("ETag") and child.text:
                etag = child.text.strip()
        if number.isdigit() and etag:
            found[int(number)] = etag
    return found


def _complete_xml(parts: Mapping[int, str]) -> bytes:
    root = ET.Element("CompleteMultipartUpload")
    for number in sorted(parts):
        etag = parts[number].strip()
        if not etag.startswith('"'):
            etag = f'"{etag}"'
        part = ET.SubElement(root, "Part")
        ET.SubElement(part, "PartNumber").text = str(number)
        ET.SubElement(part, "ETag").text = etag
    return ET.tostring(root, encoding="utf-8")


def _abort_s3_multipart(
    settings: BackupSettings,
    name: str,
    upload_id: str,
    opener: Opener,
    now: datetime,
) -> bool:
    """Abort a multipart upload. 404 counts as success; other failures return False."""
    if not upload_id:
        return True
    request = s3_signed_request(
        settings,
        method="DELETE",
        name=name,
        body=b"",
        now=now,
        content_type="application/octet-stream",
        query={"uploadId": upload_id},
    )
    try:
        _exchange(opener, request, "s3", ignore={404})
        return True
    except BackupError:
        return False


def _upload_s3_multipart(
    settings: BackupSettings,
    name: str,
    source: _BodySource,
    opener: Opener,
    now: datetime,
    state_path: Path | None,
) -> str:
    digest = source.digest
    state = _load_json(state_path)
    upload_id = str(state.get("upload_id") or "")
    saved = state.get("parts") if isinstance(state.get("parts"), dict) else {}
    parts = {int(key): str(value) for key, value in saved.items() if str(key).isdigit()}
    # Never resume parts from a different archive blob — that yields a corrupt object.
    # Missing sha256 (legacy state) also counts as a mismatch.
    if state and state.get("sha256") != digest:
        if upload_id and not _abort_s3_multipart(settings, name, upload_id, opener, now):
            # Keep state so the next attempt can retry abort instead of leaking parts.
            raise BackupError("s3 abort of stale multipart failed")
        _clear_state(state_path)
        state = {}
        upload_id = ""
        parts = {}
    if not upload_id:
        request = s3_signed_request(
            settings,
            method="POST",
            name=name,
            body=b"",
            now=now,
            content_type="application/octet-stream",
            query={"uploads": ""},
        )
        _status, _headers, payload = _exchange(opener, request, "s3")
        upload_ids = _xml_texts(payload, "UploadId")
        if not upload_ids:
            raise BackupError("s3 upload failed")
        upload_id = upload_ids[0]
        _save_json(state_path, {"upload_id": upload_id, "parts": {}, "sha256": digest})
    else:
        listed = s3_signed_request(
            settings,
            method="GET",
            name=name,
            body=b"",
            now=now,
            content_type="application/octet-stream",
            query={"uploadId": upload_id},
        )
        try:
            _status, _headers, payload = _exchange(opener, listed, "s3")
            parts.update(_xml_parts(payload))
        except BackupError:
            pass
    for index, (start, end) in enumerate(chunk_spans(source.size, settings.chunk_bytes), start=1):
        if index in parts:
            continue
        request = s3_signed_request(
            settings,
            method="PUT",
            name=name,
            body=source.read(start, end),
            now=now,
            content_type="application/octet-stream",
            query={"partNumber": str(index), "uploadId": upload_id},
        )
        _status, headers, _payload = _exchange(opener, request, "s3")
        etag = _header(headers, "ETag")
        if not etag:
            raise BackupError("s3 upload failed")
        parts[index] = etag
        _save_json(
            state_path,
            {
                "upload_id": upload_id,
                "parts": {str(key): value for key, value in parts.items()},
                "sha256": digest,
            },
        )
    complete = s3_signed_request(
        settings,
        method="POST",
        name=name,
        body=_complete_xml(parts),
        now=now,
        content_type="application/xml",
        query={"uploadId": upload_id},
    )
    _exchange(opener, complete, "s3")
    _clear_state(state_path)
    stored = s3_object_request(settings, name, b"", now=now)
    return public_url(stored.full_url)


def _upload_webdav_chunks(
    settings: BackupSettings,
    name: str,
    source: _BodySource,
    opener: Opener,
    state_path: Path | None,
) -> str:
    digest = source.digest
    url = _webdav_url(settings, name)
    if state_path is not None and state_path.is_file():
        state = _load_json(state_path)
        if state and state.get("sha256") != digest:
            # Delete the remote partial first; a shorter retry must not leave an old tail.
            delete_remote_archive(settings, name, opener=opener)
            _clear_state(state_path)
    offset = _state_offset(state_path)
    total = source.size
    while offset < total:
        end = min(total, offset + settings.chunk_bytes)
        headers = _webdav_headers(settings)
        headers["Content-Type"] = "application/gzip"
        headers["Content-Range"] = f"bytes {offset}-{end - 1}/{total}"
        request = urllib.request.Request(
            url, data=source.read(offset, end), headers=headers, method="PUT"
        )
        _exchange(opener, request, "webdav")
        offset = end
        _save_json(state_path, {"offset": offset, "sha256": digest})
    _clear_state(state_path)
    return public_url(url)


def _content_length(headers: Any) -> int:
    raw = _header(headers, "Content-Length")
    return int(raw) if raw.isdigit() else -1


def _download_target(
    settings: BackupSettings,
    name: str,
    dest: Path,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
) -> Path:
    """Download one archive in chunks. A partial file resumes on the next call."""
    if dest.is_file():
        return dest
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    if settings.target == "ftp":
        factory = ftp_factory or (lambda: _connect_ftp(settings))
        ftp = factory()
        try:
            _download_ftp(ftp, settings, name, dest)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("ftp download failed") from exc
        finally:
            quit_ftp = getattr(ftp, "quit", None)
            if quit_ftp is not None:
                try:
                    quit_ftp()
                except Exception:
                    logger.debug("ftp quit failed", exc_info=True)
        return dest
    _download_http(settings, name, dest, opener or _urlopen, now or datetime.now(UTC))
    return dest


def download(
    settings: BackupSettings,
    name: str,
    dest: Path,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
) -> Path:
    """Download from the first reachable target; partial files resume per target."""
    if dest.is_file():
        return dest
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    targets = _all_targets(settings)
    if not targets:
        raise BackupError("backup target is not configured")
    errors: list[str] = []
    for index, target in enumerate(targets):
        try:
            return _download_target(
                target,
                name,
                dest,
                opener=opener,
                ftp_factory=ftp_factory,
                now=now,
            )
        except BackupError as exc:
            dest.with_name(dest.name + ".partial").unlink(missing_ok=True)
            errors.append(str(exc) if index == 0 else f"backup replica {index}: {exc}")
    raise BackupError("; ".join(errors) or "download failed")


def _download_http(
    settings: BackupSettings,
    name: str,
    dest: Path,
    opener: Opener,
    now: datetime,
) -> None:
    partial = dest.with_name(dest.name + ".partial")
    offset = partial.stat().st_size if partial.exists() else 0
    total = _remote_length(settings, name, opener, now)
    if offset > total:
        raise BackupError("download failed")
    while offset < total:
        end = min(total, offset + settings.chunk_bytes) - 1
        data = _read_range(settings, name, opener, now, offset, end)
        expected = end - offset + 1
        if len(data) != expected:
            raise BackupError("download failed")
        with partial.open("ab") as handle:
            handle.write(data)
        offset += len(data)
    if total == 0:
        partial.write_bytes(b"")
    partial.replace(dest)


def _remote_length(settings: BackupSettings, name: str, opener: Opener, now: datetime) -> int:
    if settings.target == "s3":
        request = s3_signed_request(
            settings,
            method="HEAD",
            name=name,
            body=b"",
            now=now,
            content_type="application/octet-stream",
        )
    else:
        request = urllib.request.Request(
            _webdav_url(settings, name), headers=_webdav_headers(settings), method="HEAD"
        )
    _status, headers, _payload = _exchange(opener, request, settings.target or "backup")
    length = _content_length(headers)
    if length < 0:
        raise BackupError("download failed")
    return length


def _read_range(
    settings: BackupSettings,
    name: str,
    opener: Opener,
    now: datetime,
    start: int,
    end: int,
) -> bytes:
    if settings.target == "s3":
        request = s3_signed_request(
            settings,
            method="GET",
            name=name,
            body=b"",
            now=now,
            content_type="application/octet-stream",
        )
        request.add_header("Range", f"bytes={start}-{end}")
    else:
        headers = _webdav_headers(settings)
        headers["Range"] = f"bytes={start}-{end}"
        request = urllib.request.Request(_webdav_url(settings, name), headers=headers, method="GET")
    _status, _headers, payload = _exchange(opener, request, settings.target or "backup")
    return payload


def _download_ftp(ftp: Any, settings: BackupSettings, name: str, dest: Path) -> None:
    _enter_ftp_dir(ftp, settings.ftp_dir)
    total = ftp.size(name)
    if not isinstance(total, int) or total < 0:
        raise BackupError("ftp download failed")
    partial = dest.with_name(dest.name + ".partial")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset > total:
        raise BackupError("ftp download failed")
    if offset < total:
        with partial.open("ab") as handle:

            def callback(data: bytes) -> None:
                handle.write(data)

            ftp.retrbinary(
                f"RETR {name}",
                callback,
                blocksize=settings.chunk_bytes,
                rest=offset if offset else None,
            )
    if total == 0 and not partial.exists():
        partial.write_bytes(b"")
    if partial.stat().st_size != total:
        raise BackupError("ftp download failed")
    partial.replace(dest)


def _delete_remote_target(
    settings: BackupSettings,
    name: str,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
) -> None:
    """Remove one remote archive. Missing objects are treated as success."""
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    moment = now or datetime.now(UTC)
    if settings.target == "ftp":
        factory = ftp_factory or (lambda: _connect_ftp(settings))
        ftp = factory()
        try:
            _enter_ftp_dir(ftp, settings.ftp_dir)
            try:
                ftp.delete(name)
            except ftplib.error_perm as exc:
                # 550 = no such file; anything else is a real failure.
                if not str(exc).startswith("550"):
                    raise BackupError("ftp delete failed") from exc
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("ftp delete failed") from exc
        finally:
            quit_ftp = getattr(ftp, "quit", None)
            if quit_ftp is not None:
                try:
                    quit_ftp()
                except Exception:
                    logger.debug("ftp quit failed", exc_info=True)
        return
    sender = opener or _urlopen
    if settings.target == "s3":
        request = s3_signed_request(
            settings,
            method="DELETE",
            name=name,
            body=b"",
            now=moment,
            content_type="application/octet-stream",
        )
        _exchange(sender, request, "s3", ignore={404})
        return
    request = urllib.request.Request(
        _webdav_url(settings, name),
        headers=_webdav_headers(settings),
        method="DELETE",
    )
    _exchange(sender, request, "webdav", ignore={404})


def _prune_remote_target(
    settings: BackupSettings,
    keep: int,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    kind: str = "",
    suffix: str = ".tar.gz",
    companions: tuple[str, ...] = (),
) -> list[str]:
    """Delete remote archives beyond keep (newest-first by name). Return deleted names."""
    if not settings.target:
        return []
    names = sorted(
        [
            name
            for name in list_remote_archives(
                settings,
                opener=opener,
                ftp_factory=ftp_factory,
                now=now,
                kind=kind,
                suffix=suffix,
            )
            if owned_archive_name(name, settings.prefix, kind=kind, suffix=suffix)
        ],
        reverse=True,
    )
    deleted: list[str] = []
    for old in names[max(1, keep) :]:
        try:
            delete_remote_archive(settings, old, opener=opener, ftp_factory=ftp_factory, now=now)
        except BackupError:
            continue
        deleted.append(old)
        for companion in companions:
            try:
                delete_remote_archive(
                    settings,
                    f"{old}{companion}",
                    opener=opener,
                    ftp_factory=ftp_factory,
                    now=now,
                )
            except BackupError:
                logger.warning("remote backup companion prune failed name=%s", old)
    return deleted


def _list_remote_target(
    settings: BackupSettings,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    kind: str = "",
    suffix: str = ".tar.gz",
) -> list[str]:
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    moment = now or datetime.now(UTC)
    if settings.target == "ftp":
        factory = ftp_factory or (lambda: _connect_ftp(settings))
        ftp = factory()
        try:
            _enter_ftp_dir(ftp, settings.ftp_dir)
            names = ftp.nlst()
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("ftp download failed") from exc
        finally:
            quit_ftp = getattr(ftp, "quit", None)
            if quit_ftp is not None:
                try:
                    quit_ftp()
                except Exception:
                    logger.debug("ftp quit failed", exc_info=True)
        return [
            Path(name).name
            for name in names
            if owned_archive_name(str(name), settings.prefix, kind=kind, suffix=suffix)
        ]
    sender = opener or _urlopen
    if settings.target == "s3":
        prefix = settings.s3_prefix.strip("/")
        keys: list[str] = []
        token = ""
        while True:
            query: dict[str, str] = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            request = s3_signed_request(
                settings,
                method="GET",
                name="",
                body=b"",
                now=moment,
                content_type="application/octet-stream",
                query=query,
                bucket_root=True,
            )
            _status, _headers, payload = _exchange(sender, request, "s3")
            keys.extend(_xml_texts(payload, "Key"))
            truncated = _xml_texts(payload, "IsTruncated")
            if truncated and truncated[0].lower() == "true":
                next_tokens = _xml_texts(payload, "NextContinuationToken")
                if not next_tokens:
                    break
                token = next_tokens[0]
                continue
            break
        return [
            Path(key).name
            for key in keys
            if owned_archive_name(
                Path(key).name, settings.prefix, kind=kind, suffix=suffix
            )
        ]
    request = urllib.request.Request(
        _webdav_url(settings),
        headers={**_webdav_headers(settings), "Depth": "1"},
        method="PROPFIND",
    )
    _status, _headers, payload = _exchange(sender, request, "webdav")
    hrefs = _xml_texts(payload, "href")
    names = [Path(urllib.parse.urlparse(href).path).name for href in hrefs]
    return [
        name
        for name in names
        if owned_archive_name(name, settings.prefix, kind=kind, suffix=suffix)
    ]


def delete_remote_archive(
    settings: BackupSettings,
    name: str,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
) -> None:
    """Remove one object from every configured target; missing objects are success."""
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    targets = _all_targets(settings)
    if not targets:
        raise BackupError("backup target is not configured")
    errors: list[str] = []
    for index, target in enumerate(targets):
        try:
            _delete_remote_target(
                target, name, opener=opener, ftp_factory=ftp_factory, now=now
            )
        except BackupError as exc:
            errors.append(str(exc) if index == 0 else f"backup replica {index}: {exc}")
    if errors:
        raise BackupError("; ".join(errors))


def prune_remote(
    settings: BackupSettings,
    keep: int,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    kind: str = "",
    suffix: str = ".tar.gz",
    companions: tuple[str, ...] = (),
) -> list[str]:
    """Delete remote archives beyond keep on every configured target."""
    deleted: list[str] = []
    errors: list[str] = []
    succeeded = 0
    for index, target in enumerate(_all_targets(settings)):
        try:
            names = _prune_remote_target(
                target,
                keep,
                opener=opener,
                ftp_factory=ftp_factory,
                now=now,
                kind=kind,
                suffix=suffix,
                companions=companions,
            )
        except BackupError as exc:
            errors.append(str(exc) if index == 0 else f"backup replica {index}: {exc}")
            continue
        succeeded += 1
        for name in names:
            if name not in deleted:
                deleted.append(name)
    if errors and not succeeded:
        raise BackupError("; ".join(errors))
    if errors:
        logger.warning("remote backup prune partially failed: %s", "; ".join(errors))
    return deleted


def list_remote_archives(
    settings: BackupSettings,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
    kind: str = "",
    suffix: str = ".tar.gz",
) -> list[str]:
    """Union names visible in any configured target."""
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    targets = _all_targets(settings)
    if not targets:
        return []
    names: set[str] = set()
    errors: list[str] = []
    succeeded = 0
    for index, target in enumerate(targets):
        try:
            found = _list_remote_target(
                target,
                opener=opener,
                ftp_factory=ftp_factory,
                now=now,
                kind=kind,
                suffix=suffix,
            )
        except BackupError as exc:
            errors.append(str(exc) if index == 0 else f"backup replica {index}: {exc}")
            continue
        succeeded += 1
        names.update(found)
    if errors and not succeeded:
        raise BackupError("; ".join(errors))
    if errors:
        logger.warning("remote backup list partially failed: %s", "; ".join(errors))
    return sorted(names)


def newest_archive(names: Sequence[str]) -> str:
    chosen = [Path(name).name for name in names if Path(name).name.endswith(".tar.gz")]
    if not chosen:
        raise BackupError("no backup archive")
    return max(chosen)


def parse_iso(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def last_success(path: Path) -> datetime | None:
    """When the last backup finished, remote upload included."""
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    raw = document.get("last_ok") if isinstance(document, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    return parse_iso(raw)


def suite_last_success(path: Path) -> datetime | None:
    """Newest successful kind in one unified backup-suite state file."""
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    kinds = document.get("kinds") if isinstance(document, dict) else None
    if not isinstance(kinds, dict):
        return None
    stamps = [
        stamp
        for entry in kinds.values()
        if isinstance(entry, dict) and entry.get("ok") is True
        if (stamp := parse_iso(entry.get("at", ""))) is not None
    ]
    return max(stamps) if stamps else None


def record_success(path: Path, when: datetime, *, name: str = "", remote: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "version": 1,
        "last_ok": when.astimezone(UTC).isoformat(),
        "name": name,
        "remote": remote,
    }
    path.write_text(json.dumps(document))


def newest_archive_time(directory: Path) -> datetime | None:
    """Fallback while no state file exists: the freshest local archive wins."""
    try:
        stamps = [path.stat().st_mtime for path in directory.glob("*.tar.gz")]
    except OSError:
        return None
    if not stamps:
        return None
    return datetime.fromtimestamp(max(stamps), UTC)


def checksum_path(directory: Path, name: str) -> Path:
    return directory / f"{Path(name).name}.sha256"


def write_checksum(directory: Path, name: str, body: bytes) -> str:
    """Store the archive sha256 beside the file. The tarball bytes stay unchanged."""
    digest = _sha256_hex(body)
    path = checksum_path(directory, name)
    path.write_text(f"{digest}  {Path(name).name}\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return digest


def read_checksum(directory: Path, name: str) -> str | None:
    path = checksum_path(directory, name)
    if not path.is_file():
        return None
    token = path.read_text(encoding="utf-8").strip().split()
    if not token:
        return None
    return token[0]


def verify_archive_bytes(body: bytes, recorded: str | None, *, key: str = "") -> dict[str, Any]:
    """Check the sidecar digest and that memories.json opens. Does not restore."""
    digest = _sha256_hex(body)
    if recorded is None:
        checksum = "missing"
    elif recorded == digest:
        checksum = "match"
    else:
        checksum = "mismatch"
    result: dict[str, Any] = {"ok": checksum == "match", "sha256": digest, "checksum": checksum}
    if checksum == "mismatch":
        result["error"] = "checksum mismatch"
        return result
    try:
        members = read_archive(open_archive(body, key))
    except BackupError as exc:
        result["ok"] = False
        result["error"] = str(exc)
        return result
    if "memories.json" not in members:
        result["ok"] = False
        result["error"] = "archive is missing memories.json"
        return result
    try:
        document = json.loads(members["memories.json"])
    except json.JSONDecodeError:
        result["ok"] = False
        result["error"] = "memories.json is not valid JSON"
        return result
    memories = document.get("memories") if isinstance(document, dict) else None
    result["count"] = len(memories) if isinstance(memories, list) else 0
    result["members"] = sorted(members)
    if checksum == "missing":
        result["ok"] = False
        result["error"] = "checksum file is missing"
    return result


def drill_report(
    memories: Sequence[Mapping[str, Any]], current: Mapping[str, str]
) -> dict[str, Any]:
    """Compare an archive with live text. Ids only. Nothing is written back."""
    missing: list[str] = []
    conflicts: list[str] = []
    unchanged = 0
    for action in replay_actions(memories, current):
        operation = str(action.get("op") or "")
        memory_id = str(action.get("id") or "")
        if operation == "skip":
            unchanged += 1
        elif operation == "add" and memory_id:
            missing.append(memory_id)
        elif operation == "update" and memory_id:
            conflicts.append(memory_id)
    return {
        "missing": missing[:200],
        "missing_count": len(missing),
        "conflicts": conflicts[:200],
        "conflict_count": len(conflicts),
        "unchanged": unchanged,
        "archive_count": unchanged + len(missing) + len(conflicts),
        "wrote": False,
    }


def archive_memories(blob: bytes, *, key: str = "") -> list[dict[str, Any]]:
    document = json.loads(read_archive(open_archive(blob, key))["memories.json"])
    memories = document.get("memories") or []
    return [row for row in memories if isinstance(row, dict)]


def replay_actions(
    memories: Sequence[Mapping[str, Any]], current: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Plan a one-click restore. Existing identical text is left alone."""
    actions: list[dict[str, Any]] = []
    for row in memories:
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        text = ""
        for key in ("data", "memory", "text"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
        memory_id = str(row.get("id") or "")
        if not memory_id or not text:
            continue
        previous = current.get(memory_id)
        if previous is None:
            operation = "add"
        elif previous != text:
            operation = "update"
        else:
            operation = "skip"
        actions.append({"op": operation, "id": memory_id, "text": text, "payload": dict(payload)})
    return actions
