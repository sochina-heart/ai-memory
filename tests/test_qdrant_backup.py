"""Qdrant 快照备份：长超时、流式 gzip、加密、服务端清理、复用与回滚快照。"""

from __future__ import annotations

import gzip
import io
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from app import backup as backup_lib
from app import qdrant_backup
from app.backup_artifacts import ArtifactSpec, ArtifactStore, gunzip_file, open_backup_file

SNAPSHOT_BYTES = b"test qdrant collection snapshot payload" * 4


def _settings(tmp_path: Path, *, target: str = "", key: str = "test-qdrant-key"):
    return backup_lib.load_settings(
        {
            "AI_MEMORY_BACKUP_PREFIX": "dev",
            "AI_MEMORY_BACKUP_TARGET": target,
            "AI_MEMORY_BACKUP_KEY": key,
            "AI_MEMORY_S3_ENDPOINT": "https://s3.example",
            "AI_MEMORY_S3_BUCKET": "test-bucket",
            "AI_MEMORY_S3_ACCESS_KEY": "AKID",
            "AI_MEMORY_S3_SECRET_KEY": "secret",
        },
        directory=str(tmp_path),
    )


def _store(tmp_path: Path, settings: backup_lib.BackupSettings) -> ArtifactStore:
    return ArtifactStore(
        settings,
        ArtifactSpec(
            kind="qdrant",
            suffix=qdrant_backup.ARTIFACT_SUFFIX,
            directory=tmp_path / "qdrant",
            keep=5,
        ),
    )


def _config() -> qdrant_backup.QdrantBackupConfig:
    return qdrant_backup.QdrantBackupConfig(
        base_url="http://127.0.0.1:9",
        api_key="test-key",
        collection="dev_collection",
    )


class _Client:
    def __init__(self, config: qdrant_backup.QdrantBackupConfig) -> None:
        self.config = config
        self.events: list[str] = []
        self.snapshots: set[str] = set()
        self.created_count = 0
        self.downloads = 0
        self.fail_upload = False

    def create(self) -> qdrant_backup.SnapshotInfo:
        self.created_count += 1
        name = f"dev-snapshot-{self.created_count}.snapshot"
        self.events.append(f"create:{name}")
        self.snapshots.add(name)
        return qdrant_backup.SnapshotInfo(name=name, size=len(SNAPSHOT_BYTES), checksum="abc")

    def list(self) -> list[str]:
        return sorted(self.snapshots)

    def download(self, name: str, destination: Path) -> int:
        del name
        self.downloads += 1
        self.events.append("download")
        destination.write_bytes(SNAPSHOT_BYTES)
        return len(SNAPSHOT_BYTES)

    def upload(self, snapshot_path: Path, *, priority: str = "snapshot") -> None:
        del priority
        self.events.append("upload")
        assert snapshot_path.read_bytes() == SNAPSHOT_BYTES
        if self.fail_upload:
            raise backup_lib.BackupError("test qdrant upload refused")

    def delete(self, name: str) -> None:
        self.events.append(f"delete:{name}")
        self.snapshots.discard(name)


def _install_client(
    monkeypatch: pytest.MonkeyPatch,
) -> _Client:
    client = _Client(_config())
    monkeypatch.setattr(
        qdrant_backup, "QdrantSnapshotClient", lambda config: client
    )
    return client


class _Response:
    def __init__(self, body: bytes) -> None:
        self.buffer = io.BytesIO(body)

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self.buffer.read(size)


def test_create_and_download_use_long_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, float]] = []

    def fake_urlopen(request: urllib.request.Request, *, timeout: float, context: Any = None):
        del context
        method = request.get_method() or ""
        seen.append((method, timeout))
        if method == "POST":
            body = json.dumps(
                {"result": {"name": "dev-created.snapshot", "size": 7, "checksum": "abc"}}
            ).encode()
            return _Response(body)
        if method == "GET":
            if request.full_url.endswith("/snapshots"):
                payload = json.dumps({"result": [{"name": "dev-created.snapshot"}]})
                return _Response(payload.encode())
            return _Response(SNAPSHOT_BYTES)
        return _Response(b"{}")

    monkeypatch.setattr(qdrant_backup.urllib.request, "urlopen", fake_urlopen)
    client = qdrant_backup.QdrantSnapshotClient(_config())

    info = client.create()
    size = client.download(info.name, tmp_path / "dev-created.snapshot")

    assert info.name == "dev-created.snapshot"
    assert size == len(SNAPSHOT_BYTES)
    assert seen == [("POST", 900.0), ("GET", 900.0)]

    seen.clear()
    custom = qdrant_backup.QdrantBackupConfig(
        base_url="http://127.0.0.1:9",
        api_key="",
        collection="dev_collection",
        create_timeout=60.0,
        transfer_timeout=120.0,
    )
    custom_client = qdrant_backup.QdrantSnapshotClient(custom)
    custom_client.create()
    custom_client.list()
    assert seen == [("POST", 60.0), ("GET", 120.0)]


def test_run_backup_streams_gzip_encrypts_and_cleans_server_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _install_client(monkeypatch)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)

    result = qdrant_backup.run_snapshot_backup(settings, _config(), store)

    assert result["snapshot"] == "dev-snapshot-1.snapshot"
    assert result["raw_bytes"] == len(SNAPSHOT_BYTES)
    assert result["compressed_bytes"] < len(SNAPSHOT_BYTES)
    assert result["name"].startswith("dev-qdrant-")
    assert client.events == [
        "create:dev-snapshot-1.snapshot",
        "download",
        "delete:dev-snapshot-1.snapshot",
    ]

    artifact = store.local_path(result["name"])
    sealed = artifact.read_bytes()
    assert sealed.startswith(backup_lib.ARCHIVE_MAGIC)
    assert not sealed.startswith(b"\x1f\x8b")
    compressed = tmp_path / "opened.snapshot.gz"
    plain = tmp_path / "opened.snapshot"
    assert open_backup_file(artifact, compressed, settings.key) == result["compressed_bytes"]
    assert compressed.read_bytes().startswith(b"\x1f\x8b")
    assert gunzip_file(compressed, plain) == len(SNAPSHOT_BYTES)
    assert plain.read_bytes() == SNAPSHOT_BYTES

    with pytest.raises(
        backup_lib.BackupError, match="backup key is wrong or the archive is damaged"
    ):
        open_backup_file(artifact, tmp_path / "wrong.snapshot.gz", "wrong-key")


def test_cleanup_only_deletes_snapshots_created_by_this_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _install_client(monkeypatch)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    store.spec.directory.mkdir(parents=True, exist_ok=True)
    qdrant_backup._save_cleanup(store, ["dev-snapshot-older.snapshot"])
    client.snapshots.update({"dev-snapshot-older.snapshot", "dev-manual.snapshot"})

    result = qdrant_backup.run_snapshot_backup(settings, _config(), store)

    assert "delete:dev-snapshot-older.snapshot" in client.events
    assert f"delete:{result['snapshot']}" in client.events
    assert "dev-manual.snapshot" in client.snapshots
    assert qdrant_backup._load_cleanup(store) == []
    assert client.events.count("create:dev-snapshot-1.snapshot") == 1


def test_failed_upload_reuses_local_artifact_without_redownloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _install_client(monkeypatch)
    settings = _settings(tmp_path, target="s3")
    store = _store(tmp_path, settings)
    uploaded: list[str] = []
    fail_once = True

    def flaky_upload(
        settings: backup_lib.BackupSettings,
        name: str,
        body: bytes,
        **kwargs: Any,
    ) -> str:
        del settings, body, kwargs
        if fail_once:
            raise backup_lib.BackupError("test upload interrupted")
        uploaded.append(name)
        return f"test-remote/{name}"

    monkeypatch.setattr(backup_lib, "upload", flaky_upload)

    with pytest.raises(backup_lib.BackupError, match="upload interrupted") as raised:
        qdrant_backup.run_snapshot_backup(settings, _config(), store)
    first_name = Path(raised.value.local).name
    assert store.pending() is not None
    assert store.pending().name == first_name

    fail_once = False
    second = qdrant_backup.run_snapshot_backup(settings, _config(), store)

    assert second["name"] == first_name
    assert second["snapshot"] == "dev-snapshot-1.snapshot"
    assert client.downloads == 1
    assert client.events.count("create:dev-snapshot-1.snapshot") == 1
    assert uploaded == [first_name, f"{first_name}.sha256"]


def test_restore_creates_rollback_snapshot_before_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _install_client(monkeypatch)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    built = qdrant_backup.run_snapshot_backup(settings, _config(), store)
    client.events.clear()

    plan = qdrant_backup.restore_snapshot_backup(
        settings, _config(), store, name=built["name"], confirm=False
    )
    assert plan["dry_run"] is True
    assert plan["rollback"] == "create one server-side Qdrant snapshot before upload"
    assert client.events == []

    restored = qdrant_backup.restore_snapshot_backup(
        settings, _config(), store, name=built["name"], confirm=True
    )

    assert restored["dry_run"] is False
    assert restored["rollback_snapshot"] == "dev-snapshot-2.snapshot"
    assert client.events == ["create:dev-snapshot-2.snapshot", "upload"]


def test_restore_failure_names_the_rollback_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _install_client(monkeypatch)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    built = qdrant_backup.run_snapshot_backup(settings, _config(), store)
    client.fail_upload = True

    with pytest.raises(
        backup_lib.BackupError, match="rollback snapshot is dev-snapshot-2.snapshot"
    ):
        qdrant_backup.restore_snapshot_backup(
            settings, _config(), store, name=built["name"], confirm=True
        )


def test_gzip_and_gunzip_are_streaming_round_trips(tmp_path: Path) -> None:
    raw = tmp_path / "dev-raw.snapshot"
    compressed = tmp_path / "dev-raw.snapshot.gz"
    restored = tmp_path / "dev-restored.snapshot"
    raw.write_bytes(SNAPSHOT_BYTES)

    assert gzip.compress(SNAPSHOT_BYTES)[:2] == b"\x1f\x8b"
    from app.backup_artifacts import gzip_file

    assert gzip_file(raw, compressed) > 0
    assert gunzip_file(compressed, restored) == len(SNAPSHOT_BYTES)
    assert restored.read_bytes() == SNAPSHOT_BYTES
