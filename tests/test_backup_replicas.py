"""对象存储主从副本：页面角色、导出、双写、报错、列表并集、下载回退与各自保留 5 份。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from app import backup as backup_lib
from app import secret_store
from app.backup_artifacts import ArtifactSpec, ArtifactStore

ROOT = Path(__file__).resolve().parents[1]
PRIMARY = "dev-primary"
REPLICA = "dev-replica"


class _ReplicaWorld:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, bytes]] = {PRIMARY: {}, REPLICA: {}}
        self.fail_bucket = ""
        self.states: list[str] = []

    @property
    def targets(self) -> list[dict[str, Any]]:
        return [
            {
                "target": "s3",
                "s3_endpoint": "https://s3.example",
                "s3_bucket": REPLICA,
                "s3_region": "us-east-1",
                "s3_prefix": "dev",
                "s3_path_style": True,
                "s3_access_key": "AKID",
                "s3_secret_key": "secret",
                "tls": True,
            }
        ]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(backup_lib, "_upload_source_single", self.upload_single)
        monkeypatch.setattr(backup_lib, "_download_target", self.download_target)
        monkeypatch.setattr(backup_lib, "_prune_remote_target", self.prune_target)
        monkeypatch.setattr(backup_lib, "_list_remote_target", self.list_target)

    def upload_single(
        self,
        settings: backup_lib.BackupSettings,
        name: str,
        source: Any,
        *,
        state_path: Path | None = None,
        **kwargs: Any,
    ) -> str:
        del kwargs
        bucket = settings.s3_bucket
        if state_path is not None:
            self.states.append(state_path.name)
        if bucket == self.fail_bucket:
            raise backup_lib.BackupError(f"test {bucket} upload failed")
        self.objects[bucket][name] = source.read(0, source.size)
        return f"test-remote/{bucket}/{name}"

    def download_target(
        self, settings: backup_lib.BackupSettings, name: str, dest: Path, **kwargs: Any
    ) -> Path:
        del kwargs
        bucket = settings.s3_bucket
        if bucket == self.fail_bucket or name not in self.objects[bucket]:
            raise backup_lib.BackupError(f"test {bucket} object missing: {name}")
        dest.write_bytes(self.objects[bucket][name])
        return dest

    def list_target(
        self, settings: backup_lib.BackupSettings, **kwargs: Any
    ) -> list[str]:
        del kwargs
        bucket = settings.s3_bucket
        if bucket == self.fail_bucket:
            raise backup_lib.BackupError(f"test {bucket} list failed")
        return sorted(self.objects[bucket])

    def prune_target(
        self,
        settings: backup_lib.BackupSettings,
        keep: int,
        *,
        companions: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> list[str]:
        del kwargs
        bucket = settings.s3_bucket
        if bucket == self.fail_bucket:
            raise backup_lib.BackupError(f"test {bucket} prune failed")
        names = sorted(
            name for name in self.objects[bucket] if name.endswith(".tar.gz")
        )
        old = names[: max(0, len(names) - max(1, keep))]
        for name in old:
            self.objects[bucket].pop(name, None)
            for companion in companions:
                self.objects[bucket].pop(name + companion, None)
        return old


def _env(*, replicas: list[dict[str, Any]] | None = None) -> dict[str, str]:
    env = {
        "AI_MEMORY_BACKUP_PREFIX": "dev",
        "AI_MEMORY_BACKUP_TARGET": "s3",
        "AI_MEMORY_BACKUP_KEY": "test-replica-key",
        "AI_MEMORY_S3_ENDPOINT": "https://s3.example",
        "AI_MEMORY_S3_BUCKET": PRIMARY,
        "AI_MEMORY_S3_ACCESS_KEY": "AKID",
        "AI_MEMORY_S3_SECRET_KEY": "secret",
    }
    if replicas is not None:
        env["AI_MEMORY_BACKUP_REPLICAS_JSON"] = json.dumps(replicas)
    return env


def _settings(
    tmp_path: Path, *, replicas: list[dict[str, Any]] | None = None
) -> backup_lib.BackupSettings:
    return backup_lib.load_settings(
        _env(replicas=replicas if replicas is not None else _ReplicaWorld().targets),
        directory=str(tmp_path),
    )


def test_storage_page_secondary_switch_and_role_display() -> None:
    page = (ROOT / "web" / "src" / "pages" / "StoragePage.tsx").read_text(encoding="utf-8")
    store = (ROOT / "app" / "secret_store.py").read_text(encoding="utf-8")

    assert 'FieldSpec("secondary", "从副本", input="bool", optional=True)' in store
    assert "if (field.name === 'secondary') return 'false'" in page
    assert "!asDefault && draft[field.name] === 'true'" in page
    assert "disabled={locked || (field.name === 'secondary' && asDefault)}" in page
    assert "const effectiveDraft = asDefault ? { ...draft, secondary: 'false' } : draft" in page
    assert "profile.selected\n                    ? '主'" in page
    assert "profile.public.secondary === true\n                      ? '从'" in page


def test_export_replicas_json_only_for_secondary_profiles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
    try:
        store.save(
            "storage",
            "dev-main",
            {
                "provider": "s3",
                "endpoint": "https://s3.example",
                "bucket": PRIMARY,
                "region": "us-east-1",
                "prefix": "dev",
                "path_style": True,
                "https": True,
            },
            {"access_key": "AKID", "secret_key": "secret"},
            select=True,
        )
        store.save(
            "storage",
            "dev-second",
            {
                "provider": "s3",
                "secondary": True,
                "endpoint": "https://s3-replica.example",
                "bucket": REPLICA,
                "prefix": "dev",
                "path_style": False,
                "https": True,
            },
            {"access_key": "AKID2", "secret_key": "secret2"},
            select=False,
        )
        store.save(
            "storage",
            "dev-unused",
            {
                "provider": "s3",
                "secondary": False,
                "endpoint": "https://s3-unused.example",
                "bucket": "dev-unused",
            },
            {"access_key": "AKID3", "secret_key": "secret3"},
            select=False,
        )
        exported = store.export_environ()
    finally:
        store.close()

    assert exported["AI_MEMORY_BACKUP_TARGET"] == "s3"
    assert exported["AI_MEMORY_S3_BUCKET"] == PRIMARY
    replicas = json.loads(exported["AI_MEMORY_BACKUP_REPLICAS_JSON"])
    assert len(replicas) == 1
    assert replicas[0]["s3_bucket"] == REPLICA
    assert replicas[0]["s3_endpoint"] == "https://s3-replica.example"
    assert replicas[0]["s3_access_key"] == "AKID2"
    assert replicas[0]["s3_path_style"] is False
    assert replicas[0]["target"] == "s3"

    settings = backup_lib.load_settings(exported, directory=str(tmp_path))
    assert len(settings.replicas) == 1
    assert settings.replicas[0].s3_bucket == REPLICA


@pytest.mark.parametrize(
    "raw",
    ["{bad", '{"target":"s3"}', "[1]", json.dumps([{"target": "s3", "ftp_port": "abc"}])],
)
def test_replicas_json_rejects_invalid_values(tmp_path: Path, raw: str) -> None:
    env = {**_env(), "AI_MEMORY_BACKUP_REPLICAS_JSON": raw}
    with pytest.raises(backup_lib.BackupError, match="AI_MEMORY_BACKUP_REPLICAS_JSON"):
        backup_lib.load_settings(env, directory=str(tmp_path))


def test_upload_writes_artifact_and_checksum_to_primary_and_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _ReplicaWorld()
    world.install(monkeypatch)
    settings = _settings(tmp_path)
    store = ArtifactStore(
        settings,
        ArtifactSpec(
            kind="qdrant",
            suffix=".snapshot.gz",
            directory=tmp_path / "qdrant",
            keep=5,
        ),
    )
    name = "dev-qdrant-20270101T040000Z.snapshot.gz"
    body = b"test dual-write snapshot"

    result = store.publish(name, body, source={"collection": "dev_collection"})

    assert result["remote"] == f"test-remote/{PRIMARY}/{name}"
    for bucket in (PRIMARY, REPLICA):
        assert world.objects[bucket][name] == body
        checksum = world.objects[bucket][f"{name}.sha256"]
        assert checksum.startswith(hashlib.sha256(body).hexdigest().encode())
    state = store.upload_state_path(name)
    assert state.name in world.states
    assert f"{state.name}.replica1" in world.states


@pytest.mark.parametrize("bucket", [PRIMARY, REPLICA])
def test_either_target_failure_fails_backup_and_keeps_local_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bucket: str
) -> None:
    world = _ReplicaWorld()
    world.fail_bucket = bucket
    world.install(monkeypatch)
    settings = _settings(tmp_path)
    store = ArtifactStore(
        settings,
        ArtifactSpec(
            kind="qdrant",
            suffix=".snapshot.gz",
            directory=tmp_path / "qdrant",
            keep=5,
        ),
    )
    name = "dev-qdrant-20270101T040000Z.snapshot.gz"

    with pytest.raises(backup_lib.BackupError, match=f"test {bucket} upload failed") as raised:
        store.publish(name, b"test dual-write snapshot")

    assert Path(raised.value.local) == store.local_path(name)
    assert store.local_path(name).is_file()
    assert store.load_source(name)["uploaded"] is False
    assert store.pending() is not None


def test_list_is_union_and_download_falls_back_from_primary_to_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _ReplicaWorld()
    world.install(monkeypatch)
    settings = _settings(tmp_path)
    shared = "dev-20270101T040000Z.tar.gz"
    replica_only = "dev-20270102T040000Z.tar.gz"
    world.objects[PRIMARY][shared] = b"primary copy"
    world.objects[REPLICA][shared] = b"replica copy"
    world.objects[REPLICA][replica_only] = b"replica only"

    assert backup_lib.list_remote_archives(settings) == [shared, replica_only]

    dest = tmp_path / "dev-restored.tar.gz"
    assert backup_lib.download(settings, replica_only, dest) == dest
    assert dest.read_bytes() == b"replica only"

    world.fail_bucket = REPLICA
    with pytest.raises(backup_lib.BackupError, match="object missing"):
        backup_lib.download(settings, "dev-20270103T040000Z.tar.gz", tmp_path / "dev-absent.tar.gz")


def test_prune_keeps_five_on_each_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _ReplicaWorld()
    world.install(monkeypatch)
    settings = _settings(tmp_path)
    names = [f"dev-2027010{index}T040000Z.tar.gz" for index in range(7)]
    for bucket in (PRIMARY, REPLICA):
        for name in names:
            body = f"test {bucket} {name}".encode()
            world.objects[bucket][name] = body
            world.objects[bucket][f"{name}.sha256"] = hashlib.sha256(body).hexdigest().encode()

    deleted = backup_lib.prune_remote(settings, 5, companions=(".sha256",))

    assert deleted == names[:2]
    for bucket in (PRIMARY, REPLICA):
        assert sorted(k for k in world.objects[bucket] if k.endswith(".tar.gz")) == names[2:]
        for name in names[2:]:
            assert f"{name}.sha256" in world.objects[bucket]
        for name in names[:2]:
            assert name not in world.objects[bucket]
            assert f"{name}.sha256" not in world.objects[bucket]
