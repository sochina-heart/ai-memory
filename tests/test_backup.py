import ftplib
import json
import os
import sqlite3
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import backup_history
from app.backup import (
    BackupError,
    BackupSettings,
    _sha256_hex,
    _xml_parts,
    _xml_root,
    _xml_texts,
    apply_scheme,
    archive_memories,
    archive_name,
    archive_snapshot,
    build_archive,
    chunk_spans,
    create_collection_snapshot,
    delete_remote_archive,
    download,
    ftp_client,
    last_success,
    load_settings,
    newest_archive,
    newest_archive_time,
    normalize_target,
    open_archive,
    owned_archive_name,
    parse_daily_at,
    pending_upload_name,
    prune_local,
    prune_remote,
    public_url,
    read_archive,
    read_sqlite_snapshot,
    record_snapshot,
    record_success,
    remote_key_error,
    replay_actions,
    requirement_error,
    s3_object_request,
    seal_archive,
    seconds_until_local_at,
    snapshot_due,
    snapshot_status,
    store_ftp,
    store_ftp_chunks,
    upload,
    webdav_request,
)


def _settings(**overrides: object) -> BackupSettings:
    values: dict[str, object] = {
        "target": "",
        "interval": 0,
        "keep": 7,
        "directory": "data/backups",
        "prefix": "ai-memory",
        "s3_endpoint": "",
        "s3_bucket": "",
        "s3_region": "us-east-1",
        "s3_access_key": "",
        "s3_secret_key": "",
        "s3_prefix": "ai-memory",
        "s3_path_style": True,
        "ftp_host": "",
        "ftp_port": 21,
        "ftp_user": "",
        "ftp_password": "",
        "ftp_dir": "/",
        "ftp_passive": True,
        "webdav_url": "",
        "webdav_user": "",
        "webdav_password": "",
        "tls": True,
        "chunk_bytes": 8 * 1024 * 1024,
        "key": "",
    }
    values.update(overrides)
    return BackupSettings(**values)  # type: ignore[arg-type]


def test_target_aliases_map_oss_and_webdev() -> None:
    assert normalize_target("oss") == "s3"
    assert normalize_target("webdev") == "webdav"
    assert normalize_target("") == ""
    with pytest.raises(BackupError):
        normalize_target("sftp")


def test_load_settings_keeps_each_transport() -> None:
    settings = load_settings(
        {
            "AI_MEMORY_BACKUP_TARGET": "oss",
            "AI_MEMORY_S3_ENDPOINT": "https://s3.example",
            "AI_MEMORY_S3_BUCKET": "mem",
            "AI_MEMORY_S3_ACCESS_KEY": "ak",
            "AI_MEMORY_S3_SECRET_KEY": "sk",
            "AI_MEMORY_FTP_HOST": "ftp.example",
            "AI_MEMORY_BACKUP_KEY": "backup-secret",
        },
        directory="/tmp/backups",
    )
    assert settings.target == "s3"
    assert settings.s3_bucket == "mem"
    assert settings.ftp_host == "ftp.example"
    assert settings.key == "backup-secret"
    assert requirement_error(settings) is None
    bare = _settings(
        target="s3",
        s3_endpoint="https://s3",
        s3_bucket="b",
        s3_access_key="a",
        s3_secret_key="s",
    )
    assert remote_key_error(bare) == "remote backup requires AI_MEMORY_BACKUP_KEY"
    assert remote_key_error(_settings(target="", key="")) is None
    missing = requirement_error(_settings(target="webdav"))
    assert missing == "WebDAV backup is missing AI_MEMORY_WEBDAV_URL"


def test_sealed_archive_is_not_a_tarball_and_opens_only_with_the_key() -> None:
    plain = build_archive(
        [{"id": "1", "payload": {"data": "用中文回复"}}],
        None,
        created_at="2026-11-29T00:00:00+00:00",
    )
    sealed = seal_archive(plain, "backup-secret")
    assert not sealed.startswith(b"\x1f\x8b")
    assert archive_memories(sealed, key="backup-secret")[0]["payload"]["data"] == "用中文回复"
    with pytest.raises(BackupError, match="AI_MEMORY_BACKUP_KEY"):
        open_archive(sealed, "")
    with pytest.raises(BackupError, match="wrong"):
        open_archive(sealed, "other-secret")
    assert open_archive(plain, "") == plain


def test_archive_round_trip_includes_history(tmp_path: Path) -> None:
    database = tmp_path / "history.db"
    with sqlite3.connect(database) as connection:
        connection.execute("create table events (id integer primary key, note text)")
        connection.execute("insert into events (note) values ('previous core')")
    blob = build_archive(
        [{"id": "1", "payload": {"data": "用中文回复", "core": True}}],
        read_sqlite_snapshot(database),
        created_at="2026-11-29T00:00:00+00:00",
    )
    files = read_archive(blob)
    document = json.loads(files["memories.json"])
    assert document["count"] == 1
    assert document["memories"][0]["payload"]["data"] == "用中文回复"
    name = archive_name("ai-memory", datetime(2026, 11, 29, tzinfo=UTC))
    assert name == "ai-memory-20261129T000000Z.tar.gz"
    with sqlite3.connect(":memory:") as restored:
        restored.deserialize(files["history.db"])
        note = restored.execute("select note from events").fetchone()
    assert note == ("previous core",)


def test_prune_local_keeps_the_newest_archives(tmp_path: Path) -> None:
    for index in range(4):
        path = tmp_path / f"ai-memory-{index}.tar.gz"
        path.write_bytes(b"x")
        timestamp = 1_000 + index
        path.touch()
        import os

        os.utime(path, (timestamp, timestamp))
    (tmp_path / "ai-memory-0.tar.gz.upload.json").write_text("{}")
    (tmp_path / "orphan.tar.gz.upload.json").write_text("{}")
    prune_local(tmp_path, 2)
    remaining = sorted(path.name for path in tmp_path.glob("*.tar.gz"))
    assert remaining == ["ai-memory-2.tar.gz", "ai-memory-3.tar.gz"]
    assert not (tmp_path / "ai-memory-0.tar.gz.upload.json").exists()
    assert not (tmp_path / "orphan.tar.gz.upload.json").exists()


def test_pending_upload_name_reuses_newest_state(tmp_path: Path) -> None:
    older = tmp_path / "ai-memory-20260101T000000Z.tar.gz.upload.json"
    newer = tmp_path / "ai-memory-20260102T000000Z.tar.gz.upload.json"
    older.write_text("{}")
    newer.write_text("{}")
    os.utime(older, (1_000, 1_000))
    os.utime(newer, (2_000, 2_000))
    assert pending_upload_name(tmp_path, "ai-memory") == "ai-memory-20260102T000000Z.tar.gz"
    assert pending_upload_name(tmp_path, "other") is None


def test_s3_put_uses_path_style_sigv4() -> None:
    settings = _settings(
        target="s3",
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_region="oss-cn-hangzhou",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    request = s3_object_request(
        settings,
        "ai-memory-20261129T000000Z.tar.gz",
        b"archive",
        now=datetime(2026, 11, 29, tzinfo=UTC),
    )
    assert request.full_url == "https://s3.example/mem/ai-memory/ai-memory-20261129T000000Z.tar.gz"
    assert request.get_method() == "PUT"
    authorization = request.headers["Authorization"]
    assert "Credential=AKID/20261129/oss-cn-hangzhou/s3/aws4_request" in authorization
    assert request.headers["X-amz-content-sha256"]
    virtual = s3_object_request(
        _settings(
            target="s3",
            s3_endpoint="https://s3.example",
            s3_bucket="mem",
            s3_access_key="AKID",
            s3_secret_key="secret",
            s3_path_style=False,
            s3_prefix="",
        ),
        "snap.tar.gz",
        b"archive",
        now=datetime(2026, 11, 29, tzinfo=UTC),
    )
    assert virtual.full_url == "https://mem.s3.example/snap.tar.gz"


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def getcode(self) -> int:
        return self.status


class _Opener:
    def __init__(self, statuses: list[int]) -> None:
        self.statuses = statuses
        self.requests: list[object] = []

    def __call__(self, request: object) -> _Response:
        self.requests.append(request)
        return _Response(self.statuses.pop(0))


def test_webdav_upload_creates_the_folder_then_puts() -> None:
    settings = _settings(
        target="webdav",
        webdav_url="https://dav.example/backups/",
        webdav_user="alice",
        webdav_password="secret",
    )
    request = webdav_request(settings, "ai-memory.tar.gz", b"abc")
    assert request.full_url == "https://dav.example/backups/ai-memory.tar.gz"
    assert request.headers["Authorization"].startswith("Basic ")
    opener = _Opener([405, 201])
    remote = upload(settings, "ai-memory.tar.gz", b"abc", opener=opener)
    assert remote == "https://dav.example/backups/ai-memory.tar.gz"
    assert [item.get_method() for item in opener.requests] == ["MKCOL", "PUT"]  # type: ignore[attr-defined]


class _FTP:
    def __init__(self) -> None:
        self.known = {"/"}
        self.paths: list[str] = []
        self.stored = b""
        self.quit_called = False

    def cwd(self, path: str) -> None:
        self.paths.append(path)
        if path not in self.known:
            raise OSError("550")

    def mkd(self, path: str) -> None:
        self.known.add(path)
        self.paths.append("mkd:" + path)

    def storbinary(self, command: str, stream: object) -> None:
        assert command == "STOR snap.tar.gz"
        self.stored = stream.read()  # type: ignore[attr-defined]

    def quit(self) -> None:
        self.quit_called = True


def test_ftp_upload_creates_directories_and_stores_the_body() -> None:
    ftp = _FTP()
    settings = _settings(target="ftp", ftp_host="ftp.example", ftp_dir="/backup/ai-memory")
    remote = upload(settings, "snap.tar.gz", b"payload", ftp_factory=lambda: ftp)
    assert remote == "/backup/ai-memory/snap.tar.gz"
    assert ftp.stored == b"payload"
    assert ftp.quit_called
    assert "mkd:backup" in ftp.paths


def test_store_ftp_uses_the_current_directory_when_dir_is_root() -> None:
    ftp = _FTP()
    assert store_ftp(ftp, "/", "snap.tar.gz", b"payload") == "/snap.tar.gz"


def test_tls_switch_rewrites_http_and_https() -> None:
    assert apply_scheme("https://s3.example/mem", False) == "http://s3.example/mem"
    assert apply_scheme("s3.example", True) == "https://s3.example"
    assert apply_scheme("https://user:pass@s3.example/mem", True) == "https://s3.example/mem"
    secure = ftp_client(True)
    assert isinstance(secure, ftplib.FTP_TLS)
    assert secure.context.verify_mode == ssl.CERT_REQUIRED
    assert secure.context.check_hostname is True
    assert type(ftp_client(False)) is ftplib.FTP
    assert (
        public_url("https://user:pass@dav.example:8443/a/b?token=x#frag")
        == "https://dav.example:8443/a/b"
    )
    request = s3_object_request(
        _settings(
            target="s3",
            tls=False,
            s3_endpoint="https://s3.example",
            s3_bucket="mem",
            s3_access_key="AKID",
            s3_secret_key="secret",
        ),
        "snap.tar.gz",
        b"archive",
        now=datetime(2026, 11, 29, tzinfo=UTC),
    )
    assert request.full_url.startswith("http://s3.example/")


class _Bytes:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    def __enter__(self) -> "_Bytes":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status


def test_prune_remote_deletes_old_archives() -> None:
    settings = _settings(
        target="s3",
        keep=2,
        prefix="ai-memory",
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    deleted: list[str] = []

    def opener(request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        url = request.full_url  # type: ignore[attr-defined]
        if method == "GET" and "list-type=2" in url:
            body = (
                b"<ListBucketResult>"
                b"<Contents><Key>ai-memory/ai-memory-1.tar.gz</Key></Contents>"
                b"<Contents><Key>ai-memory/ai-memory-2.tar.gz</Key></Contents>"
                b"<Contents><Key>ai-memory/ai-memory-3.tar.gz</Key></Contents>"
                b"<Contents><Key>ai-memory/other-app-9.tar.gz</Key></Contents>"
                b"</ListBucketResult>"
            )
            return _Bytes(200, body)
        if method == "DELETE":
            deleted.append(Path(url).name)
            return _Bytes(204, b"")
        return _Bytes(500, b"")

    removed = prune_remote(settings, 2, opener=opener)
    assert removed == ["ai-memory-1.tar.gz"]
    assert deleted == ["ai-memory-1.tar.gz"]
    assert owned_archive_name("ai-memory-1.tar.gz", "ai-memory")
    assert not owned_archive_name("other-app-9.tar.gz", "ai-memory")
    delete_remote_archive(settings, "gone.tar.gz", opener=lambda request: _Bytes(404, b""))


def test_s3_multipart_rejects_resume_when_blob_changes(tmp_path: Path) -> None:
    settings = _settings(
        target="s3",
        chunk_bytes=4,
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    state = tmp_path / "snap.tar.gz.upload.json"
    body_a = b"abcdefghij"
    calls: list[str] = []

    def opener(request: object) -> _Bytes:
        url = request.full_url  # type: ignore[attr-defined]
        method = request.get_method()  # type: ignore[attr-defined]
        calls.append(method)
        if method == "POST" and "uploads=" in url:
            return _Bytes(200, b"<Result><UploadId>UP-A</UploadId></Result>")
        if method == "PUT" and "partNumber=1" in url:
            return _Bytes(200, b"", {"ETag": '"p1"'})
        if method == "PUT":
            return _Bytes(500, b"")
        if method == "DELETE" and "uploadId=" in url:
            return _Bytes(204, b"")
        return _Bytes(500, b"")

    with pytest.raises(BackupError):
        upload(settings, "snap.tar.gz", body_a, opener=opener, state_path=state)
    assert json.loads(state.read_text())["sha256"] == _sha256_hex(body_a)

    body_b = b"zzzyxwvuts"
    uploaded: list[bytes] = []

    def opener_b(request: object) -> _Bytes:
        url = request.full_url  # type: ignore[attr-defined]
        method = request.get_method()  # type: ignore[attr-defined]
        calls.append("b-" + method)
        if method == "DELETE" and "uploadId=" in url:
            return _Bytes(204, b"")
        if method == "POST" and "uploads=" in url:
            return _Bytes(200, b"<Result><UploadId>UP-B</UploadId></Result>")
        if method == "PUT" and "partNumber=" in url:
            uploaded.append(request.data)  # type: ignore[attr-defined]
            return _Bytes(200, b"", {"ETag": f'"p{len(uploaded)}"'})
        if method == "POST" and "uploadId=" in url:
            return _Bytes(200, b"")
        return _Bytes(200, b"")

    remote = upload(settings, "snap.tar.gz", body_b, opener=opener_b, state_path=state)
    assert remote.startswith("https://s3.example/")
    assert b"".join(uploaded) == body_b
    assert not state.exists()
    assert "b-DELETE" in calls


def test_s3_single_put_after_failed_multipart_clears_state(tmp_path: Path) -> None:
    settings = _settings(
        target="s3",
        chunk_bytes=8,
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    state = tmp_path / "snap.tar.gz.upload.json"
    big = b"1234567890"

    def opener_multipart(request: object) -> _Bytes:
        url = request.full_url  # type: ignore[attr-defined]
        method = request.get_method()  # type: ignore[attr-defined]
        if method == "POST" and "uploads=" in url:
            return _Bytes(200, b"<Result><UploadId>UP-A</UploadId></Result>")
        if method == "PUT" and "partNumber=1" in url:
            return _Bytes(200, b"", {"ETag": '"p1"'})
        if method == "PUT" and "partNumber=2" in url:
            return _Bytes(500, b"")
        return _Bytes(500, b"")

    with pytest.raises(BackupError):
        upload(settings, "snap.tar.gz", big, opener=opener_multipart, state_path=state)
    assert state.is_file()

    small = b"tiny"
    methods: list[str] = []

    def opener_put(request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        url = request.full_url  # type: ignore[attr-defined]
        methods.append(method)
        if method == "DELETE" and "uploadId=" in url:
            return _Bytes(204, b"")
        if method == "PUT" and "uploadId=" not in url:
            return _Bytes(200, b"")
        return _Bytes(500, b"")

    remote = upload(settings, "snap.tar.gz", small, opener=opener_put, state_path=state)
    assert remote.startswith("https://s3.example/")
    assert not state.exists()
    assert "DELETE" in methods
    assert "PUT" in methods


def test_s3_multipart_digest_mismatch_keeps_state_when_abort_fails(tmp_path: Path) -> None:
    settings = _settings(
        target="s3",
        chunk_bytes=4,
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    state = tmp_path / "snap.tar.gz.upload.json"
    body_a = b"abcdefghij"
    body_b = b"zzzyxwvuts"
    state.write_text(
        json.dumps(
            {
                "upload_id": "UP-OLD",
                "parts": {"1": "etag1"},
                "sha256": _sha256_hex(body_a),
            }
        )
    )

    def opener(request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        url = request.full_url  # type: ignore[attr-defined]
        if method == "DELETE" and "uploadId=UP-OLD" in url:
            return _Bytes(403, b"forbidden")
        return _Bytes(500, b"")

    with pytest.raises(BackupError, match="abort"):
        upload(settings, "snap.tar.gz", body_b, opener=opener, state_path=state)

    saved = json.loads(state.read_text())
    assert saved["upload_id"] == "UP-OLD"
    assert saved["sha256"] == _sha256_hex(body_a)


class _WebDAVObject:
    def __init__(self) -> None:
        self.bytes = bytearray()
        self.methods: list[str] = []

    def opener(self, request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        self.methods.append(method)
        if method == "MKCOL":
            return _Bytes(405, b"")
        if method == "DELETE":
            self.bytes = bytearray()
            return _Bytes(204, b"")
        if method == "PUT":
            headers = request.headers  # type: ignore[attr-defined]
            chunk = request.data  # type: ignore[attr-defined]
            content_range = headers.get("Content-Range", "")
            if content_range.startswith("bytes "):
                spec, total_s = content_range.removeprefix("bytes ").split("/", 1)
                start_s, end_s = spec.split("-", 1)
                start, end, total = int(start_s), int(end_s), int(total_s)
                if len(self.bytes) < total:
                    self.bytes.extend(b"\x00" * (total - len(self.bytes)))
                self.bytes[start : end + 1] = chunk
            else:
                self.bytes = bytearray(chunk)
            return _Bytes(201, b"")
        return _Bytes(500, b"")


def test_webdav_chunked_upload_deletes_remote_when_digest_changes(tmp_path: Path) -> None:
    settings = _settings(
        target="webdav",
        chunk_bytes=4,
        webdav_url="https://dav.example/backups/",
        webdav_user="alice",
        webdav_password="secret",
    )
    state = tmp_path / "snap.tar.gz.upload.json"
    remote = _WebDAVObject()
    body_a = b"abcdefghij"

    fail_after_two = 0

    def opener_fail(request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        nonlocal fail_after_two
        if method == "PUT":
            fail_after_two += 1
            if fail_after_two >= 3:
                return _Bytes(500, b"")
        return remote.opener(request)

    with pytest.raises(BackupError):
        upload(settings, "snap.tar.gz", body_a, opener=opener_fail, state_path=state)
    assert state.is_file()
    assert json.loads(state.read_text())["offset"] == 8

    body_b = b"xy"
    upload(settings, "snap.tar.gz", body_b, opener=remote.opener, state_path=state)
    assert "DELETE" in remote.methods
    assert bytes(remote.bytes) == body_b
    assert not state.exists()


def test_s3_multipart_resumes_completed_parts(tmp_path: Path) -> None:
    body = b"abcdefghij"
    settings = _settings(
        target="s3",
        chunk_bytes=4,
        s3_endpoint="https://s3.example",
        s3_bucket="mem",
        s3_access_key="AKID",
        s3_secret_key="secret",
        s3_prefix="ai-memory",
    )
    state = tmp_path / "snap.upload.json"
    calls: list[str] = []

    def opener(request: object) -> _Bytes:
        url = request.full_url  # type: ignore[attr-defined]
        method = request.get_method()  # type: ignore[attr-defined]
        calls.append(method + " " + url)
        if "uploads=" in url:
            payload = b"<Result><UploadId>UP</UploadId></Result>"
            return _Bytes(200, payload)
        if "partNumber=1" in url:
            return _Bytes(200, b"", {"ETag": '"p1"'})
        if "partNumber=" in url:
            return _Bytes(500, b"")
        return _Bytes(500, b"")

    with pytest.raises(BackupError):
        upload(settings, "snap.tar.gz", body, opener=opener, state_path=state)
    assert "1" in json.loads(state.read_text())["parts"]

    def resume(request: object) -> _Bytes:
        url = request.full_url  # type: ignore[attr-defined]
        method = request.get_method()  # type: ignore[attr-defined]
        calls.append("resume " + method)
        if method == "GET":
            payload = b"<Result><Part><PartNumber>1</PartNumber><ETag>p1</ETag></Part></Result>"
            return _Bytes(200, payload)
        if "partNumber=2" in url:
            return _Bytes(200, b"", {"ETag": '"p2"'})
        if "partNumber=3" in url:
            return _Bytes(200, b"", {"ETag": '"p3"'})
        return _Bytes(200, b"")

    remote = upload(settings, "snap.tar.gz", body, opener=resume, state_path=state)
    assert remote.startswith("https://s3.example/")
    assert not state.exists()
    assert "resume PUT" in calls
    assert calls.count("resume PUT") == 2


def test_http_download_resumes_a_partial_file(tmp_path: Path) -> None:
    settings = _settings(
        target="webdav",
        chunk_bytes=4,
        webdav_url="https://dav.example/backups",
        webdav_user="alice",
        webdav_password="secret",
    )
    dest = tmp_path / "snap.tar.gz"
    partial = tmp_path / "snap.tar.gz.partial"
    partial.write_bytes(b"abcd")

    def opener(request: object) -> _Bytes:
        method = request.get_method()  # type: ignore[attr-defined]
        if method == "HEAD":
            return _Bytes(200, b"", {"Content-Length": "6"})
        assert request.headers["Range"] == "bytes=4-5"  # type: ignore[attr-defined]
        return _Bytes(206, b"ef")

    download(settings, "snap.tar.gz", dest, opener=opener)
    assert dest.read_bytes() == b"abcdef"
    assert not partial.exists()


def test_replay_actions_skip_identical_text() -> None:
    actions = replay_actions(
        [
            {"id": "1", "payload": {"data": "same"}},
            {"id": "2", "payload": {"data": "new"}},
            {"id": "3", "payload": {"data": "changed"}},
        ],
        {"1": "same", "3": "old"},
    )
    assert [item["op"] for item in actions] == ["skip", "add", "update"]
    assert newest_archive(["b.tar.gz", "a.tar.gz"]) == "b.tar.gz"
    assert chunk_spans(10, 4) == [(0, 4), (4, 8), (8, 10)]


class _ResumeFTP:
    def __init__(self) -> None:
        self.known = {"/"}
        self.chunks: list[tuple[int, bytes]] = []
        self.offset = 0

    def cwd(self, path: str) -> None:
        if path not in self.known:
            raise OSError("550")

    def mkd(self, path: str) -> None:
        self.known.add(path)

    def voidcmd(self, command: str) -> None:
        assert command.startswith("REST ")
        self.offset = int(command.split()[1])

    def storbinary(self, command: str, stream: object) -> None:
        self.chunks.append((self.offset, stream.read()))  # type: ignore[attr-defined]
        self.offset += len(self.chunks[-1][1])


def test_ftp_chunks_resume_with_rest() -> None:
    ftp = _ResumeFTP()
    store_ftp_chunks(ftp, "/", "snap.tar.gz", b"abcdefghij", 4, offset=4)
    assert ftp.chunks == [(4, b"efgh"), (8, b"ij")]


def test_parse_daily_at_accepts_hh_mm() -> None:
    assert parse_daily_at("") is None
    assert parse_daily_at("   ") is None
    assert parse_daily_at("1:00") == (1, 0)
    assert parse_daily_at("01:05") == (1, 5)
    assert parse_daily_at("23:59") == (23, 59)


@pytest.mark.parametrize("value", ["24:00", "1:60", "1:0", "01", "abc", "1:00:00"])
def test_parse_daily_at_rejects_bad_values(value: str) -> None:
    with pytest.raises(BackupError, match="AI_MEMORY_BACKUP_AT"):
        parse_daily_at(value)


def test_seconds_until_local_at_counts_to_the_next_occurrence() -> None:
    # Naive datetimes are already local, so the expected offsets do not depend on TZ.
    assert seconds_until_local_at(datetime(2026, 11, 29, 21, 0), 1, 0) == 4 * 3600
    assert seconds_until_local_at(datetime(2026, 11, 29, 0, 30), 1, 0) == 30 * 60
    assert seconds_until_local_at(datetime(2026, 11, 29, 1, 0), 1, 0) == 86400


def test_last_success_round_trips_the_state_file(tmp_path: Path) -> None:
    path = tmp_path / "backup-state.json"
    assert last_success(path) is None

    when = datetime(2026, 11, 29, 13, 25, 11, tzinfo=UTC)
    record_success(path, when, name="ai-memory-20261129T132511Z.tar.gz", remote="/ai-memory.tar.gz")

    assert last_success(path) == when
    assert json.loads(path.read_text())["name"] == "ai-memory-20261129T132511Z.tar.gz"


def test_last_success_ignores_a_broken_state_file(tmp_path: Path) -> None:
    path = tmp_path / "backup-state.json"
    path.write_text("not json")
    assert last_success(path) is None
    path.write_text(json.dumps({"last_ok": ""}))
    assert last_success(path) is None


def test_newest_archive_time_reads_the_fresh_mtime(tmp_path: Path) -> None:
    assert newest_archive_time(tmp_path) is None
    old = tmp_path / "ai-memory-old.tar.gz"
    new = tmp_path / "ai-memory-new.tar.gz"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    os.utime(old, (1_700_000_000, 1_700_000_000))
    os.utime(new, (1_700_003_600, 1_700_003_600))

    assert newest_archive_time(tmp_path) == datetime.fromtimestamp(1_700_003_600, UTC)


def test_build_archive_carries_the_graph_snapshot() -> None:
    with_graph = build_archive(
        [],
        None,
        created_at="2026-11-29T00:00:00+00:00",
        graph={"nodes": [{"labels": ["Memory"], "props": {"id": "m1"}}], "relationships": []},
    )
    members = read_archive(with_graph)
    assert "graph.json" in members
    assert json.loads(members["graph.json"])["nodes"][0]["props"]["id"] == "m1"

    without_graph = build_archive([], None, created_at="2026-11-29T00:00:00+00:00")
    assert "graph.json" not in read_archive(without_graph)


def test_read_archive_rejects_an_oversized_member() -> None:
    blob = build_archive(
        [{"id": "a", "payload": {"data": "qdrant listens on 6333"}}],
        None,
        created_at="2026-11-29T00:00:00+00:00",
    )
    with pytest.raises(BackupError, match="too"):
        read_archive(blob, max_member_bytes=32)


def test_backup_history_lists_newest_first_and_opens_one_row(tmp_path: Path) -> None:
    database = tmp_path / "ai-memory.sqlite"
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    first = backup_history.record(
        database,
        started_at=started,
        finished_at=started + timedelta(seconds=2),
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
        bytes=1024,
        count=3,
        local="/srv/backups/ai-memory-a.tar.gz",
    )
    second = backup_history.record(
        database,
        started_at=started + timedelta(hours=1),
        finished_at=started + timedelta(hours=1, seconds=1),
        reason="daily",
        ok=False,
        target="s3",
        error="upload failed",
    )

    assert first is not None
    assert second is not None
    listing = backup_history.listing(database, page=1, page_size=1)
    assert listing["pagination"] == {
        "page": 1,
        "page_size": 1,
        "total": 2,
        "total_pages": 2,
        "has_prev": False,
        "has_next": True,
    }
    assert [row["id"] for row in listing["records"]] == [second]
    assert listing["records"][0]["ok"] is False

    found = backup_history.detail(database, first)
    assert found is not None
    assert found["ok"] is True
    assert found["reason"] == "manual"
    assert found["local"] == "/srv/backups/ai-memory-a.tar.gz"
    assert found["remote"] == ""


def test_backup_history_filters_by_keyword_and_alias(tmp_path: Path) -> None:
    database = tmp_path / "ai-memory.sqlite"
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
    )
    backup_history.record(
        database,
        started_at=started + timedelta(hours=1),
        finished_at=started + timedelta(hours=1),
        reason="daily",
        ok=False,
        target="s3",
        name="ai-memory-b.tar.gz",
        error="upload failed",
    )

    by_name = backup_history.listing(database, query="ai-memory-a")
    assert by_name["pagination"]["total"] == 1
    assert [row["name"] for row in by_name["records"]] == ["ai-memory-a.tar.gz"]

    by_status = backup_history.listing(database, query="失败")
    assert [row["reason"] for row in by_status["records"]] == ["daily"]

    by_alias = backup_history.listing(database, matches=[("reason", "manual")])
    assert [row["name"] for row in by_alias["records"]] == ["ai-memory-a.tar.gz"]

    merged = backup_history.listing(
        database, query="ai-memory", matches=[("target", "s3")], page_size=1
    )
    assert merged["pagination"] == {
        "page": 1,
        "page_size": 1,
        "total": 2,
        "total_pages": 2,
        "has_prev": False,
        "has_next": True,
    }

    unmatched = backup_history.listing(database, query="%")
    assert unmatched["pagination"]["total"] == 0


def test_backup_history_structured_filters_combine_with_and(tmp_path: Path) -> None:
    database = tmp_path / "ai-memory.sqlite"
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    first = backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
    )
    backup_history.record(
        database,
        started_at=started + timedelta(days=1),
        finished_at=started + timedelta(days=1),
        reason="manual",
        ok=False,
        target="local",
        name="ai-memory-b.tar.gz",
    )
    backup_history.record(
        database,
        started_at=started + timedelta(days=2),
        finished_at=started + timedelta(days=2),
        reason="daily",
        ok=True,
        target="s3",
        name="ai-memory-c.tar.gz",
    )

    by_status = backup_history.listing(database, ok=True)
    assert [row["name"] for row in by_status["records"]] == [
        "ai-memory-c.tar.gz",
        "ai-memory-a.tar.gz",
    ]

    by_keyword = backup_history.listing(database, keyword="B.TAR")
    assert [row["name"] for row in by_keyword["records"]] == ["ai-memory-b.tar.gz"]
    no_cross_match = backup_history.listing(database, keyword="daily")
    assert no_cross_match["pagination"]["total"] == 0

    combined = backup_history.listing(
        database,
        query="ai-memory",
        ok=True,
        reason="manual",
        target="local",
        started_after="2026-12-05T00:00:00+00:00",
        started_before="2026-12-06T00:00:00+00:00",
    )
    assert [row["id"] for row in combined["records"]] == [first]

    impossible = backup_history.listing(database, reason="daily", ok=False)
    assert impossible["pagination"]["total"] == 0


def test_backup_history_write_failure_does_not_raise(tmp_path: Path) -> None:
    broken = tmp_path / "not-a-database"
    broken.write_text("not sqlite")
    written = backup_history.record(
        broken,
        started_at=datetime(2026, 12, 5, 1, 0, tzinfo=UTC),
        finished_at=datetime(2026, 12, 5, 1, 0, 1, tzinfo=UTC),
        reason="manual",
        ok=False,
        target="local",
        error="boom",
    )
    assert written is None


def test_remote_xml_still_parses_a_normal_list_parts_response() -> None:
    payload = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<ListPartsResult><Bucket>mem</Bucket><Key>a.tar.gz</Key>"
        b"<Part><PartNumber>2</PartNumber><ETag>&quot;etag-two&quot;</ETag></Part>"
        b"<Part><PartNumber>1</PartNumber><ETag>&quot;etag-one&quot;</ETag></Part>"
        b"</ListPartsResult>"
    )
    assert _xml_parts(payload) == {2: '"etag-two"', 1: '"etag-one"'}
    assert _xml_texts(payload, "Key") == ["a.tar.gz"]


def test_remote_xml_reads_a_list_bucket_result() -> None:
    payload = (
        b"<ListBucketResult><Contents><Key>ai-memory/a.tar.gz</Key></Contents>"
        b"<Contents><Key>ai-memory/b.tar.gz</Key></Contents>"
        b"<IsTruncated>false</IsTruncated></ListBucketResult>"
    )
    assert _xml_texts(payload, "Key") == ["ai-memory/a.tar.gz", "ai-memory/b.tar.gz"]
    assert _xml_texts(payload, "IsTruncated") == ["false"]


def test_remote_xml_malformed_document_raises_backup_error() -> None:
    with pytest.raises(BackupError) as excinfo:
        _xml_root(b"<ListPartsResult><Part>")
    assert str(excinfo.value) == "remote storage returned invalid XML"


def test_remote_xml_internal_entity_raises_backup_error() -> None:
    payload = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><lolz>&lol;</lolz>'
    with pytest.raises(BackupError) as excinfo:
        _xml_root(payload)
    assert str(excinfo.value) == "remote storage returned invalid XML"
    # The same refusal must reach the helpers that call it.
    with pytest.raises(BackupError):
        _xml_texts(payload, "lolz")
    with pytest.raises(BackupError):
        _xml_parts(payload)


def test_remote_xml_billion_laughs_raises_backup_error() -> None:
    payload = (
        b'<?xml version="1.0"?><!DOCTYPE lolz ['
        b'<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">'
        b"]><lolz>&lol3;</lolz>"
    )
    with pytest.raises(BackupError) as excinfo:
        _xml_root(payload)
    assert str(excinfo.value) == "remote storage returned invalid XML"


def test_qdrant_snapshot_state_due_and_prune(tmp_path: Path) -> None:
    state = tmp_path / "snapshot-state.json"
    now = datetime(2026, 12, 30, tzinfo=UTC)
    assert snapshot_due(state, 7, now=now) is True
    record_snapshot(state, now, ok=True, name="snap-1", size=123)
    assert snapshot_due(state, 7, now=now + timedelta(days=6)) is False
    assert snapshot_due(state, 7, now=now + timedelta(days=7)) is True
    record_snapshot(state, now + timedelta(days=8), ok=False, error="timeout")
    status = snapshot_status(state)
    assert status["last_ok"] == now.isoformat()
    assert status["last_error"] == "timeout"

    class Snap:
        def __init__(self, name: str, creation_time: str = "") -> None:
            self.name = name
            self.creation_time = creation_time
            self.size = 10

    class Client:
        def __init__(self) -> None:
            self.items = [Snap("old.snapshot", "2026-12-01")]
            self.deleted: list[str] = []

        def list_snapshots(self, collection_name: str) -> list[Snap]:
            return list(self.items)

        def create_snapshot(self, collection_name: str, wait: bool = True) -> None:
            assert wait is False
            self.items.append(Snap("new.snapshot", "2026-12-30"))

        def delete_snapshot(
            self, collection_name: str, snapshot_name: str, wait: bool = True
        ) -> None:
            self.deleted.append(snapshot_name)

    client = Client()
    snap = create_collection_snapshot(client, "ai-memory-v5", keep=1, timeout_s=1, poll_s=0.01)
    assert snap.name == "new.snapshot"
    assert client.deleted == ["old.snapshot"]


def test_archive_snapshot_downloads_and_prunes_old_copies(tmp_path: Path) -> None:
    old = tmp_path / "old.snapshot"
    old.write_bytes(b"old")
    os.utime(old, (1_600_000_000, 1_600_000_000))

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            if self.done:
                return b""
            self.done = True
            return b"new-snapshot"

        done = False

    seen: list[Any] = []

    def opener(request: Any) -> Response:
        seen.append(request)
        return Response()

    path, size = archive_snapshot(
        "ai-memory-v5",
        "new.snapshot",
        tmp_path,
        base_url="https://qdrant:6333/",
        api_key="secret",
        opener=opener,
        keep=1,
    )
    assert path == tmp_path / "new.snapshot"
    assert path.read_bytes() == b"new-snapshot"
    assert size == len(b"new-snapshot")
    assert not old.exists()
    assert seen[0].full_url == "https://qdrant:6333/collections/ai-memory-v5/snapshots/new.snapshot"
    assert seen[0].get_header("Api-key") == "secret"
