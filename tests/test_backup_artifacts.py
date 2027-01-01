"""ArtifactStore 的统一命名、原子写入、校验旁路、续传与保留策略。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app import backup as backup_lib
from app.backup_artifacts import ArtifactSpec, ArtifactStore, file_sha256


def _settings(tmp_path: Path, *, prefix: str = "dev", keep: int = 5) -> backup_lib.BackupSettings:
    return backup_lib.load_settings(
        {
            "AI_MEMORY_BACKUP_PREFIX": prefix,
            "AI_MEMORY_BACKUP_KEEP": str(keep),
            "AI_MEMORY_BACKUP_TARGET": "s3",
            "AI_MEMORY_S3_ENDPOINT": "https://s3.example",
            "AI_MEMORY_S3_BUCKET": "test-bucket",
            "AI_MEMORY_S3_ACCESS_KEY": "AKID",
            "AI_MEMORY_S3_SECRET_KEY": "secret",
            "AI_MEMORY_BACKUP_KEY": "test-backup-key",
        },
        directory=str(tmp_path),
    )


def _store(tmp_path: Path, *, keep: int = 5) -> ArtifactStore:
    return ArtifactStore(
        _settings(tmp_path, keep=keep),
        ArtifactSpec(
            kind="qdrant",
            suffix=".snapshot.gz",
            directory=tmp_path / "qdrant",
            keep=keep,
        ),
    )


class _Remote:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.uploads: list[tuple[str, Path | None]] = []
        self.prunes: list[tuple[int, str, str, tuple[str, ...]]] = []

    def upload(
        self,
        settings: backup_lib.BackupSettings,
        name: str,
        body: bytes,
        *,
        state_path: Path | None = None,
        **kwargs: Any,
    ) -> str:
        del settings, kwargs
        self.uploads.append((name, state_path))
        self.objects[name] = body
        if state_path is not None:
            state_path.unlink(missing_ok=True)
        return f"test-remote/{name}"

    def upload_file(
        self,
        settings: backup_lib.BackupSettings,
        name: str,
        path: Path,
        *,
        state_path: Path | None = None,
        **kwargs: Any,
    ) -> str:
        del kwargs
        return self.upload(settings, name, path.read_bytes(), state_path=state_path)

    def download(
        self, settings: backup_lib.BackupSettings, name: str, destination: Path
    ) -> Path:
        del settings
        if name not in self.objects:
            raise backup_lib.BackupError(f"test object is missing: {name}")
        destination.write_bytes(self.objects[name])
        return destination

    def prune_remote(
        self,
        settings: backup_lib.BackupSettings,
        keep: int,
        *,
        kind: str = "",
        suffix: str = ".tar.gz",
        companions: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> list[str]:
        del kwargs
        self.prunes.append((keep, kind, suffix, companions))
        names = sorted(
            name
            for name in self.objects
            if backup_lib.owned_archive_name(name, settings.prefix, kind=kind, suffix=suffix)
        )
        old = names[: max(0, len(names) - max(1, keep))]
        for name in old:
            self.objects.pop(name, None)
            for companion in companions:
                self.objects.pop(name + companion, None)
        return old

    def list_remote_archives(
        self,
        settings: backup_lib.BackupSettings,
        *,
        kind: str = "",
        suffix: str = ".tar.gz",
        **kwargs: Any,
    ) -> list[str]:
        del kwargs
        return sorted(
            name
            for name in self.objects
            if backup_lib.owned_archive_name(name, settings.prefix, kind=kind, suffix=suffix)
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backup_lib, "upload", self.upload)
        monkeypatch.setattr(backup_lib, "upload_file", self.upload_file)
        monkeypatch.setattr(backup_lib, "download", self.download)
        monkeypatch.setattr(backup_lib, "prune_remote", self.prune_remote)
        monkeypatch.setattr(backup_lib, "list_remote_archives", self.list_remote_archives)


def test_artifact_store_names_and_owns_only_matching_kind(tmp_path: Path) -> None:
    store = _store(tmp_path)

    name = store.name(datetime(2027, 1, 1, 4, 0, tzinfo=UTC))

    assert name == "dev-qdrant-20270101T040000Z.snapshot.gz"
    assert store.owns(name)
    assert not store.owns("dev-state-20270101T040000Z.tar.gz")
    assert not store.owns("test-qdrant-20270101T040000Z.snapshot.gz")
    assert not store.owns("dev-qdrant-20270101T040000Z.tar.gz")
    assert store.local_path(name) == tmp_path / "qdrant" / name
    assert store.checksum_path(name) == tmp_path / "qdrant" / f"{name}.sha256"


def test_write_local_is_atomic_and_publishes_protected_sha256_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    name = store.name(datetime(2027, 1, 1, 4, 0, tzinfo=UTC))
    body = b"test qdrant snapshot bytes"

    real_replace = os.replace

    def fail_replace(src: Path, dst: Path) -> None:
        del src, dst
        raise OSError("crash before publish")

    monkeypatch.setattr("app.backup_artifacts.os.replace", fail_replace)
    with pytest.raises(OSError, match="crash before publish"):
        store.write_local(name, body)
    assert not store.local_path(name).exists()
    assert (tmp_path / "qdrant" / f".{name}.tmp").exists()

    monkeypatch.setattr("app.backup_artifacts.os.replace", real_replace)
    store.write_local(name, body)

    assert store.local_path(name).read_bytes() == body
    assert not (tmp_path / "qdrant" / f".{name}.tmp").exists()
    checksum = store.checksum_path(name)
    assert stat.S_IMODE(checksum.stat().st_mode) == 0o600
    assert checksum.read_text(encoding="utf-8") == f"{hashlib.sha256(body).hexdigest()}  {name}\n"
    assert backup_lib.read_checksum(store.spec.directory, name) == file_sha256(
        store.local_path(name)
    )


def test_publish_uploads_artifact_and_checksum_then_marks_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote()
    remote.install(monkeypatch)
    store = _store(tmp_path)
    name = store.name(datetime(2027, 1, 1, 4, 0, tzinfo=UTC))
    body = b"snapshot payload"

    result = store.publish(name, body, source={"collection": "test_collection"})

    assert result["name"] == name
    assert result["remote"] == f"test-remote/{name}"
    assert result["bytes"] == len(body)
    assert remote.uploads[0] == (name, store.upload_state_path(name))
    assert remote.objects[name] == body
    assert remote.objects[f"{name}.sha256"] == store.checksum_path(name).read_bytes()
    source = store.load_source(name)
    assert source["uploaded"] is True
    assert source["collection"] == "test_collection"
    assert source["remote"] == f"test-remote/{name}"
    assert remote.prunes == [(5, "qdrant", ".snapshot.gz", (".sha256",))]


def test_publish_failure_keeps_local_artifact_and_resumes_next_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote()
    remote.install(monkeypatch)
    store = _store(tmp_path)
    name = store.name(datetime(2027, 1, 1, 4, 0, tzinfo=UTC))
    body = b"resumable snapshot"
    seen_states: list[Path | None] = []
    fail_next = True

    def flaky_upload(
        settings: backup_lib.BackupSettings,
        artifact_name: str,
        payload: bytes,
        *,
        state_path: Path | None = None,
        **kwargs: Any,
    ) -> str:
        del kwargs
        seen_states.append(state_path)
        if fail_next:
            state_path.write_text(json.dumps({"sha256": hashlib.sha256(payload).hexdigest()}))
            raise backup_lib.BackupError("test network interrupted")
        return remote.upload(settings, artifact_name, payload, state_path=state_path)

    monkeypatch.setattr(backup_lib, "upload", flaky_upload)

    with pytest.raises(backup_lib.BackupError, match="network interrupted") as raised:
        store.publish(name, body)
    assert raised.value.local == str(store.local_path(name))
    assert store.load_source(name)["uploaded"] is False

    pending = store.pending()
    assert pending is not None
    assert pending.name == name
    assert pending.body == body
    assert pending.local == store.local_path(name)

    fail_next = False
    store.publish(name, body)

    assert seen_states[:2] == [store.upload_state_path(name), store.upload_state_path(name)]
    assert seen_states[2] is None  # checksum sidecar upload
    assert store.load_source(name)["uploaded"] is True
    assert remote.objects[name] == body
    assert store.pending() is None


def test_download_rejects_damaged_or_missing_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote()
    remote.install(monkeypatch)
    store = _store(tmp_path)
    name = store.name(datetime(2027, 1, 1, 4, 0, tzinfo=UTC))
    body = b"verified snapshot"
    store.write_local(name, body)
    destination = tmp_path / "restore" / name

    assert store.download(name, destination) == destination
    assert destination.read_bytes() == body

    destination.write_bytes(b"corrupted snapshot")
    with pytest.raises(backup_lib.BackupError, match="checksum mismatch"):
        store.download(name, destination)

    local_only = ArtifactStore(
        backup_lib.load_settings(
            {"AI_MEMORY_BACKUP_PREFIX": "dev"}, directory=str(tmp_path)
        ),
        store.spec,
    )
    local_only.checksum_path(name).unlink()
    (tmp_path / "restore" / f"{name}.sha256").unlink()
    destination.unlink()
    with pytest.raises(backup_lib.BackupError, match="checksum is missing"):
        local_only.download(name, destination)


def test_local_prune_keeps_five_dev_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path, keep=5)

    for index in range(7):
        name = f"dev-qdrant-2027010{index}T040000Z.snapshot.gz"
        store.write_local(name, f"test snapshot {index}".encode())
        stamp = 1000 + index
        os.utime(store.local_path(name), (stamp, stamp))
        os.utime(store.checksum_path(name), (stamp, stamp))

    # prune_local 目前把 prefix 固定为 ai-memory；测试用 dev 前缀时显式绑定。
    real_owned = backup_lib.owned_archive_name
    monkeypatch.setattr(
        backup_lib,
        "owned_archive_name",
        lambda name, prefix="", **kw: real_owned(name, "dev", **kw),
    )
    backup_lib.prune_local(
        store.spec.directory,
        5,
        kind=store.spec.kind,
        suffix=store.spec.suffix,
    )

    assert store.list_local() == [
        f"dev-qdrant-2027010{index}T040000Z.snapshot.gz" for index in range(2, 7)
    ]
    assert sorted(path.name for path in store.spec.directory.glob("*.sha256")) == [
        f"{name}.sha256" for name in store.list_local()
    ]


def test_store_prune_keeps_five_remote_artifacts_and_checksums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote()
    remote.install(monkeypatch)
    store = _store(tmp_path, keep=5)
    local_calls: list[tuple[int, str, str]] = []
    real_prune_local = backup_lib.prune_local

    def spy_prune_local(
        directory: Path, keep: int, *, kind: str = "", suffix: str = ".tar.gz"
    ) -> None:
        local_calls.append((keep, kind, suffix))
        real_prune_local(directory, keep, kind=kind, suffix=suffix)

    monkeypatch.setattr(backup_lib, "prune_local", spy_prune_local)

    for index in range(7):
        name = f"dev-qdrant-2027010{index}T040000Z.snapshot.gz"
        body = f"test snapshot {index}".encode()
        remote.objects[name] = body
        remote.objects[f"{name}.sha256"] = hashlib.sha256(body).hexdigest().encode()

    store.prune()

    assert local_calls == [(5, "qdrant", ".snapshot.gz")]
    kept = [f"dev-qdrant-2027010{index}T040000Z.snapshot.gz" for index in range(2, 7)]
    assert remote.list_remote_archives(
        store.settings, kind=store.spec.kind, suffix=store.spec.suffix
    ) == kept
    for name in kept:
        assert f"{name}.sha256" in remote.objects
    for index in (0, 1):
        old = f"dev-qdrant-2027010{index}T040000Z.snapshot.gz"
        assert old not in remote.objects
        assert f"{old}.sha256" not in remote.objects


def test_available_is_union_of_local_and_remote_and_newest_picks_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = _Remote()
    remote.install(monkeypatch)
    store = _store(tmp_path)
    local = "dev-qdrant-20270101T040000Z.snapshot.gz"
    remote_only = "dev-qdrant-20270102T040000Z.snapshot.gz"
    store.write_local(local, b"local")
    remote.objects[remote_only] = b"remote"
    remote.objects["dev-state-20270103T040000Z.tar.gz"] = b"other kind"

    assert store.available() == [local, remote_only]
    assert store.newest() == remote_only
    assert store.pending(load_body=False) is None

    remote.objects.clear()
    store.local_path(local).unlink()
    store.checksum_path(local).unlink()
    with pytest.raises(backup_lib.BackupError, match="no qdrant backup artifact"):
        store.newest()
