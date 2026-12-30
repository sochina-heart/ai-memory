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
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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


def load_settings(env: Mapping[str, str], *, directory: str) -> BackupSettings:
    return BackupSettings(
        target=normalize_target(_text(env, "AI_MEMORY_BACKUP_TARGET")),
        interval=max(0, _int(env, "AI_MEMORY_BACKUP_INTERVAL", 0)),
        keep=max(1, _int(env, "AI_MEMORY_BACKUP_KEEP", 7)),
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
    )


def remote_key_error(settings: BackupSettings) -> str | None:
    """Refuse a remote upload of plaintext. Download and listing stay allowed."""
    if settings.target == "" or settings.key:
        return None
    return "remote backup requires AI_MEMORY_BACKUP_KEY"


def requirement_error(settings: BackupSettings) -> str | None:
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


_ARCHIVE_MAGIC = b"MEM0BAK1"


def _aes_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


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


def prune_local(directory: Path, keep: int) -> None:
    files = sorted(directory.glob("*.tar.gz"), key=lambda item: item.stat().st_mtime, reverse=True)
    kept = {path.name for path in files[: max(1, keep)]}
    for old in files[max(1, keep) :]:
        old.unlink(missing_ok=True)
        state = directory / f"{old.name}.upload.json"
        if state.is_file():
            state.unlink(missing_ok=True)
        checksum = directory / f"{old.name}.sha256"
        checksum.unlink(missing_ok=True)
    # Drop orphan upload state whose archive is already gone and not kept.
    for state in directory.glob("*.tar.gz.upload.json"):
        name = state.name[: -len(".upload.json")]
        if name not in kept and not (directory / name).is_file():
            state.unlink(missing_ok=True)


def owned_archive_name(name: str, prefix: str = "") -> bool:
    """True when basename matches this service's `{prefix}-*.tar.gz` pattern."""
    label = (prefix or "ai-memory").strip("/") or "ai-memory"
    base = Path(name).name
    return base.startswith(f"{label}-") and base.endswith(".tar.gz")


def pending_upload_name(directory: Path, prefix: str = "") -> str | None:
    """Reuse the newest incomplete multipart / chunked upload name, if any."""
    states = sorted(
        directory.glob("*.tar.gz.upload.json"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for state in states:
        name = state.name[: -len(".upload.json")]
        if owned_archive_name(name, prefix):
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


def store_ftp(ftp: Any, directory: str, name: str, body: bytes) -> str:
    folder = _enter_ftp_dir(ftp, directory)
    ftp.storbinary(f"STOR {name}", io.BytesIO(body))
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
    """Upload in chunks. REST resumes a later chunk after a dropped connection."""
    folder = _enter_ftp_dir(ftp, directory)
    position = max(0, offset)
    step = max(1, chunk)
    while position < len(body):
        end = min(len(body), position + step)
        if position:
            ftp.voidcmd(f"REST {position}")
        ftp.storbinary(f"STOR {name}", io.BytesIO(body[position:end]))
        position = end
        if on_progress is not None:
            on_progress(position)
    if folder == "/":
        return "/" + name
    return folder + "/" + name


Opener = Callable[[urllib.request.Request], Any]
FtpFactory = Callable[[], Any]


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
    problem = requirement_error(settings)
    if problem:
        raise BackupError(problem)
    moment = now or datetime.now(UTC)
    sender = opener or _urlopen
    if settings.target == "s3":
        if len(body) > settings.chunk_bytes:
            return _upload_s3_multipart(settings, name, body, sender, moment, state_path)
        # Single PUT must not resume multipart parts / stale state from a prior attempt.
        if state_path is not None and state_path.is_file():
            abandon_upload_state(settings, name, state_path, opener=sender, now=moment)
        request = s3_object_request(settings, name, body, now=moment)
        _send(sender, request, "s3")
        return public_url(request.full_url)
    if settings.target == "webdav":
        _send(sender, webdav_mkcol(settings), "webdav", ignore={301, 405})
        if len(body) > settings.chunk_bytes:
            return _upload_webdav_chunks(settings, name, body, sender, state_path)
        if state_path is not None and state_path.is_file():
            abandon_upload_state(settings, name, state_path, opener=sender, now=moment)
        request = webdav_request(settings, name, body)
        _send(sender, request, "webdav")
        return public_url(request.full_url)
    if settings.target == "ftp":
        factory = ftp_factory or (lambda: _connect_ftp(settings))
        ftp = factory()
        try:
            if len(body) > settings.chunk_bytes:
                digest = _sha256_hex(body)
                if state_path is not None and state_path.is_file():
                    prior = _load_json(state_path)
                    if prior and prior.get("sha256") != digest:
                        _clear_state(state_path)
                offset = _state_offset(state_path)

                def _remember(position: int) -> None:
                    _save_json(state_path, {"offset": position, "sha256": digest})

                remote = store_ftp_chunks(
                    ftp,
                    settings.ftp_dir,
                    name,
                    body,
                    settings.chunk_bytes,
                    offset,
                    _remember,
                )
                _clear_state(state_path)
                return remote
            if state_path is not None and state_path.is_file():
                _clear_state(state_path)
            return store_ftp(ftp, settings.ftp_dir, name, body)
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
    body: bytes,
    opener: Opener,
    now: datetime,
    state_path: Path | None,
) -> str:
    digest = _sha256_hex(body)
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
    for index, (start, end) in enumerate(chunk_spans(len(body), settings.chunk_bytes), start=1):
        if index in parts:
            continue
        request = s3_signed_request(
            settings,
            method="PUT",
            name=name,
            body=body[start:end],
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
    body: bytes,
    opener: Opener,
    state_path: Path | None,
) -> str:
    digest = _sha256_hex(body)
    url = _webdav_url(settings, name)
    if state_path is not None and state_path.is_file():
        state = _load_json(state_path)
        if state and state.get("sha256") != digest:
            # Delete the remote partial first; a shorter retry must not leave an old tail.
            delete_remote_archive(settings, name, opener=opener)
            _clear_state(state_path)
    offset = _state_offset(state_path)
    total = len(body)
    while offset < total:
        end = min(total, offset + settings.chunk_bytes)
        headers = _webdav_headers(settings)
        headers["Content-Type"] = "application/gzip"
        headers["Content-Range"] = f"bytes {offset}-{end - 1}/{total}"
        request = urllib.request.Request(url, data=body[offset:end], headers=headers, method="PUT")
        _exchange(opener, request, "webdav")
        offset = end
        _save_json(state_path, {"offset": offset, "sha256": digest})
    _clear_state(state_path)
    return public_url(url)


def _content_length(headers: Any) -> int:
    raw = _header(headers, "Content-Length")
    return int(raw) if raw.isdigit() else -1


def download(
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


def delete_remote_archive(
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


def prune_remote(
    settings: BackupSettings,
    keep: int,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Delete remote archives beyond keep (newest-first by name). Return deleted names."""
    if not settings.target:
        return []
    names = sorted(
        [
            name
            for name in list_remote_archives(
                settings, opener=opener, ftp_factory=ftp_factory, now=now
            )
            if owned_archive_name(name, settings.prefix)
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
    return deleted


def list_remote_archives(
    settings: BackupSettings,
    *,
    opener: Opener | None = None,
    ftp_factory: FtpFactory | None = None,
    now: datetime | None = None,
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
        return [Path(name).name for name in names if owned_archive_name(str(name), settings.prefix)]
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
            Path(key).name for key in keys if owned_archive_name(Path(key).name, settings.prefix)
        ]
    request = urllib.request.Request(
        _webdav_url(settings),
        headers={**_webdav_headers(settings), "Depth": "1"},
        method="PROPFIND",
    )
    _status, _headers, payload = _exchange(sender, request, "webdav")
    hrefs = _xml_texts(payload, "href")
    names = [Path(urllib.parse.urlparse(href).path).name for href in hrefs]
    return [name for name in names if owned_archive_name(name, settings.prefix)]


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


def record_success(path: Path, when: datetime, *, name: str = "", remote: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "version": 1,
        "last_ok": when.astimezone(UTC).isoformat(),
        "name": name,
        "remote": remote,
    }
    path.write_text(json.dumps(document))


def snapshot_status(state_path: Path) -> dict[str, Any]:
    """Latest Qdrant snapshot metadata; missing or corrupt state stays empty."""
    body = _load_json(state_path)
    last_ok = body.get("last_ok")
    last_attempt = body.get("last_attempt")
    return {
        "last_ok": last_ok if isinstance(last_ok, str) and last_ok else None,
        "last_attempt": last_attempt if isinstance(last_attempt, str) else None,
        "name": body.get("name") if isinstance(body.get("name"), str) else "",
        "bytes": int(body.get("bytes") or 0) if isinstance(body.get("bytes"), (int, float)) else 0,
        "last_error": body.get("last_error") if isinstance(body.get("last_error"), str) else "",
    }


def snapshot_due(state_path: Path, days: int, *, now: datetime | None = None) -> bool:
    if days <= 0:
        return False
    moment = now or datetime.now(UTC)
    last = parse_iso(str(snapshot_status(state_path).get("last_ok") or ""))
    if last is None:
        return True
    return (moment - last).total_seconds() >= days * 86400


def record_snapshot(
    state_path: Path,
    when: datetime,
    *,
    ok: bool,
    name: str = "",
    size: int = 0,
    error: str = "",
) -> None:
    previous = snapshot_status(state_path)
    stamp = when.astimezone(UTC).isoformat()
    document = {
        "version": 1,
        "last_attempt": stamp,
        "last_ok": stamp if ok else previous.get("last_ok"),
        "name": name if ok else previous.get("name", ""),
        "bytes": int(size) if ok else previous.get("bytes", 0),
        "last_error": "" if ok else str(error)[:200],
    }
    _save_json(state_path, document)


def create_collection_snapshot(
    client: Any,
    collection: str,
    *,
    keep: int = 2,
    timeout_s: float = 300.0,
    poll_s: float = 5.0,
) -> Any:
    """Ask Qdrant for a collection snapshot, wait for it, and prune old ones."""
    before = {snap.name for snap in client.list_snapshots(collection_name=collection)}
    client.create_snapshot(collection_name=collection, wait=False)
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    target = None
    last_error = ""
    while True:
        try:
            snapshots = client.list_snapshots(collection_name=collection)
        except Exception as exc:  # noqa: BLE001 - transient disconnect while Qdrant writes
            last_error = f"{type(exc).__name__}: {exc}"
            snapshots = []
        fresh = [snap for snap in snapshots if snap.name not in before]
        if fresh:
            target = max(
                fresh,
                key=lambda snap: (
                    str(getattr(snap, "creation_time", "") or ""),
                    str(snap.name),
                ),
            )
            break
        if time.monotonic() >= deadline:
            detail = f" ({last_error})" if last_error else ""
            raise BackupError(f"qdrant snapshot timed out{detail}")
        time.sleep(max(0.1, float(poll_s)))
    snapshots = client.list_snapshots(collection_name=collection)
    ordered = sorted(
        snapshots,
        key=lambda snap: (
            str(getattr(snap, "creation_time", "") or ""),
            str(snap.name),
        ),
        reverse=True,
    )
    keep_count = max(1, int(keep))
    for old in ordered[keep_count:]:
        if old.name == target.name:
            continue
        try:
            client.delete_snapshot(collection_name=collection, snapshot_name=old.name, wait=True)
        except Exception:
            logger.warning("qdrant old snapshot delete failed name=%s", old.name, exc_info=True)
    return target


def archive_snapshot(
    collection: str,
    snapshot_name: str,
    directory: Path,
    *,
    base_url: str,
    api_key: str = "",
    ssl_context: ssl.SSLContext | None = None,
    opener: Callable[[urllib.request.Request], Any] | None = None,
    timeout: float = 300.0,
    keep: int = 2,
) -> tuple[Path, int]:
    """Download one Qdrant snapshot into the NAS backup directory and prune old copies."""
    name = Path(snapshot_name).name
    if not name or not name.endswith(".snapshot"):
        raise BackupError("qdrant snapshot name is invalid")
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise BackupError("qdrant snapshot archive needs a base URL")
    url = (
        f"{base}/collections/{urllib.parse.quote(collection, safe='')}"
        f"/snapshots/{urllib.parse.quote(name, safe='')}"
    )
    headers = {"User-Agent": "ai-memory-backup/1"}
    if api_key:
        headers["api-key"] = api_key
    request = urllib.request.Request(url, headers=headers, method="GET")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    part = directory / (name + ".part")
    try:
        if opener is not None:
            response = opener(request)
        else:
            response = urllib.request.urlopen(  # nosemgrep
                request, context=ssl_context, timeout=timeout
            )
        with response:
            with part.open("wb") as out:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        part.replace(target)
    except Exception as exc:  # noqa: BLE001 - keep caller state on download failure
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise BackupError(f"qdrant snapshot archive failed: {type(exc).__name__}") from exc
    copies = sorted(
        directory.glob("*.snapshot"), key=lambda path: path.stat().st_mtime, reverse=True
    )
    keep_count = max(1, int(keep))
    for old in copies[keep_count:]:
        if old != target:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                logger.warning("qdrant snapshot archive prune failed path=%s", old, exc_info=True)
    return target, target.stat().st_size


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
