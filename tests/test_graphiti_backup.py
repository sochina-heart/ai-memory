"""Graphiti 图库备份：SSH 来源校验、dump 选择、MANIFEST、隔离恢复与线上保护。"""

from __future__ import annotations

import io
import shlex
import tarfile
from pathlib import Path
from typing import Any

import pytest

from app import backup as backup_lib
from app import graphiti_backup
from app.backup_artifacts import ArtifactSpec, ArtifactStore, open_backup_file

DUMP_BYTES = b"test neo4j dump payload" * 4
MANIFEST_TEXT = "version=1\ncollection=test_graph\n"
_REAL_SOURCE = graphiti_backup.GraphitiSource


def _config(tmp_path: Path) -> graphiti_backup.GraphitiBackupConfig:
    key = tmp_path / "dev_id_ed25519"
    key.write_text("test-private-key", encoding="utf-8")
    return graphiti_backup.GraphitiBackupConfig(
        host="10.147.17.10",
        user="root",
        port=2222,
        key_path=key,
        root="/opt/graphiti-backups",
        restore_root="/opt/graphiti-restore",
        restore_home="/opt/neo4j-graphiti-restore",
    )


def _settings(tmp_path: Path):
    return backup_lib.load_settings(
        {
            "AI_MEMORY_BACKUP_PREFIX": "dev",
            "AI_MEMORY_BACKUP_TARGET": "",
            "AI_MEMORY_BACKUP_KEY": "test-graphiti-key",
        },
        directory=str(tmp_path / "backups"),
    )


def _store(tmp_path: Path, settings: backup_lib.BackupSettings) -> ArtifactStore:
    return ArtifactStore(
        settings,
        ArtifactSpec(
            kind="graphiti",
            suffix=graphiti_backup.ARTIFACT_SUFFIX,
            directory=Path(settings.directory) / "graphiti",
            keep=5,
        ),
    )


class _FakeSource:
    def __init__(self, config: graphiti_backup.GraphitiBackupConfig, *, files=None, output=""):
        self.config = config
        self.files: dict[str, bytes] = files or {}
        self.output = output
        self.commands: list[str] = []
        self.uploads: list[tuple[str, bytes]] = []
        self.restores: list[str] = []

    def _run(self, command: str, destination: Path | None = None) -> bytes:
        self.commands.append(command)
        if command.startswith("find "):
            return self.output.encode()
        if command.startswith("cat "):
            path = shlex.split(command)[1]
            if path not in self.files:
                raise backup_lib.BackupError("missing remote dump file")
            body = self.files[path]
            if destination is not None:
                destination.write_bytes(body)
                return b""
            return body
        if "GRAPHITI_RESTORE_HOME=" in command:
            self.restores.append(command)
            return b"restored into isolated home\n"
        return b""

    def latest(self) -> graphiti_backup.RemoteDump:
        return _REAL_SOURCE.latest(self)  # type: ignore[arg-type]

    def download(self, path: str, destination: Path) -> int:
        return _REAL_SOURCE.download(self, path, destination)  # type: ignore[arg-type]

    def read_text(self, path: str) -> str:
        return _REAL_SOURCE.read_text(self, path)  # type: ignore[arg-type]

    def upload(self, source: Path, destination: str) -> None:
        if not graphiti_backup._within(destination, self.config.restore_root):
            raise backup_lib.BackupError("graphiti restore path is outside the staging root")
        self.uploads.append((destination, source.read_bytes()))

    def restore(self, dump: str) -> str:
        return _REAL_SOURCE.restore(self, dump)  # type: ignore[arg-type]


def _install_source(monkeypatch: pytest.MonkeyPatch, source: _FakeSource) -> None:
    monkeypatch.setattr(graphiti_backup, "GraphitiSource", lambda config: source)


def test_ssh_source_validates_host_user_port_and_paths(tmp_path: Path) -> None:
    config = _config(tmp_path)
    env = {
        "AI_MEMORY_GRAPHITI_BACKUP_HOST": config.host,
        "AI_MEMORY_GRAPHITI_BACKUP_USER": "root",
        "AI_MEMORY_GRAPHITI_BACKUP_PORT": "2222",
        "AI_MEMORY_GRAPHITI_BACKUP_KEY": str(config.key_path),
    }
    built = graphiti_backup.config_from_env(env)
    assert built.host == config.host
    assert built.port == 2222
    assert built.root == "/opt/graphiti-backups"
    assert built.restore_home == "/opt/neo4j-graphiti-restore"
    assert graphiti_backup.config_from_env({}, graphiti_uri="bolt://neo4j.example:7687").host == (
        "neo4j.example"
    )

    source = graphiti_backup.GraphitiSource(config)
    command = source._ssh("find /opt/graphiti-backups")
    assert "BatchMode=yes" in command
    assert "StrictHostKeyChecking=yes" in command
    assert "root@10.147.17.10" in command
    assert command[command.index("-p") + 1] == "2222"

    for change in (
        {"host": "-evil"},
        {"host": "bad;host"},
        {"user": "root;id"},
        {"port": 0},
        {"port": 70000},
        {"root": "relative/path"},
        {"restore_root": "/opt/evil;rm"},
        {"restore_home": "/opt/evil space"},
        {"key_path": tmp_path / "missing.key"},
    ):
        with pytest.raises(backup_lib.BackupError):
            graphiti_backup.GraphitiSource(_replace(config, **change))

    with pytest.raises(backup_lib.BackupError, match="graphiti backup host is not configured"):
        graphiti_backup.config_from_env({}, graphiti_uri="")
    with pytest.raises(backup_lib.BackupError, match="graphiti backup port is invalid"):
        graphiti_backup.config_from_env({**env, "AI_MEMORY_GRAPHITI_BACKUP_PORT": "abc"})


def _replace(config: graphiti_backup.GraphitiBackupConfig, **changes: Any):
    from dataclasses import replace

    return replace(config, **changes)


@pytest.mark.parametrize(
    "output",
    [
        "",
        "1700000000.0 /opt/graphiti-backups/20270101-040000/other.dump\n",
        "1700000000.0 /opt/graphiti-backups/bad-stamp/neo4j.dump\n",
        "1700000000.0 /tmp/20270101-040000/neo4j.dump\n",
        "not-a-number /opt/graphiti-backups/20270101-040000/neo4j.dump\n",
    ],
)
def test_latest_rejects_empty_or_invalid_dump_selection(tmp_path: Path, output: str) -> None:
    source = _FakeSource(_config(tmp_path), output=output)
    with pytest.raises(backup_lib.BackupError):
        source.latest()


def test_latest_selects_newest_dump_and_rejects_paths_outside_roots(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    source = _FakeSource(
        config,
        output="1700000000.0 /opt/graphiti-backups/20270101-040000/neo4j.dump\n",
        files={
            "/opt/graphiti-backups/20270101-040000/neo4j.dump": DUMP_BYTES,
            "/opt/graphiti-backups/20270101-040000/MANIFEST": MANIFEST_TEXT.encode(),
        },
    )

    dump = source.latest()
    assert dump.path == "/opt/graphiti-backups/20270101-040000/neo4j.dump"
    assert dump.manifest == "/opt/graphiti-backups/20270101-040000/MANIFEST"
    assert dump.modified == 1700000000.0
    assert source.download(dump.path, tmp_path / "dev-neo4j.dump") == len(DUMP_BYTES)
    assert source.read_text(dump.manifest) == MANIFEST_TEXT

    for bad in ("/tmp/evil.dump", "/opt/graphiti-backups2/neo4j.dump"):
        with pytest.raises(backup_lib.BackupError, match="outside the backup root"):
            source.download(bad, tmp_path / "dev-bad.dump")
        with pytest.raises(backup_lib.BackupError, match="outside the backup root"):
            source.read_text(bad)
    with pytest.raises(backup_lib.BackupError, match="outside the staging root"):
        source.upload(tmp_path / "dev-neo4j.dump", "/tmp/evil/neo4j.dump")
    with pytest.raises(backup_lib.BackupError, match="outside the staging root"):
        source.restore("/opt/graphiti-backups/20270101-040000/neo4j.dump")
    with pytest.raises(backup_lib.BackupError, match="outside the staging root"):
        source.restore("/opt/graphiti-restore/20270101-040000/MANIFEST")


def test_run_graphiti_backup_packages_dump_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    remote_dump = "/opt/graphiti-backups/20270101-040000/neo4j.dump"
    source = _FakeSource(
        config,
        output=f"1700000000.0 {remote_dump}\n",
        files={
            remote_dump: DUMP_BYTES,
            "/opt/graphiti-backups/20270101-040000/MANIFEST": MANIFEST_TEXT.encode(),
        },
    )
    _install_source(monkeypatch, source)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)

    result = graphiti_backup.run_graphiti_backup(settings, store, config)

    assert result["name"].startswith("dev-graphiti-")
    assert result["remote_dump"] == remote_dump
    assert result["dump_bytes"] == len(DUMP_BYTES)
    source_meta = store.load_source(result["name"])
    assert source_meta["manifest"] == MANIFEST_TEXT
    assert source_meta["remote_manifest"] == "/opt/graphiti-backups/20270101-040000/MANIFEST"

    artifact = store.local_path(result["name"])
    sealed = artifact.read_bytes()
    assert sealed.startswith(b"MEM0ART1")
    assert not sealed.startswith(b"ustar")
    plain = tmp_path / "dev-graphiti.tar"
    assert open_backup_file(artifact, plain, settings.key) > 0
    with tarfile.open(plain, mode="r:") as archive:
        assert archive.getnames() == ["neo4j.dump", "MANIFEST"]
        assert archive.extractfile("neo4j.dump").read() == DUMP_BYTES
        assert archive.extractfile("MANIFEST").read() == MANIFEST_TEXT.encode()


def test_restore_stages_remote_files_into_isolated_home_without_touching_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    plain_tar = tmp_path / "dev-graphiti.tar"
    with tarfile.open(plain_tar, mode="w") as archive:
        for name, body in (
            ("neo4j.dump", DUMP_BYTES),
            ("MANIFEST", MANIFEST_TEXT.encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    name = "dev-graphiti-20270101T040000Z.tar"
    store.publish_file(name, plain_tar)
    source = _FakeSource(config)
    _install_source(monkeypatch, source)

    plan = graphiti_backup.restore_graphiti_backup(
        settings, store, config, name=name, confirm=False
    )
    assert plan["dry_run"] is True
    assert plan["restore_home"] == "/opt/neo4j-graphiti-restore"
    assert plan["rollback"] == "the live Graphiti home is never overwritten by this restore"
    assert source.uploads == []
    assert source.restores == []

    restored = graphiti_backup.restore_graphiti_backup(
        settings, store, config, name=name, confirm=True
    )
    assert restored["dry_run"] is False
    assert restored["remote_dump"].startswith("/opt/graphiti-restore/")
    assert restored["remote_dump"].endswith("/neo4j.dump")
    assert restored["restore_output"] == "restored into isolated home\n"
    assert [path for path, _ in source.uploads] == [
        restored["remote_dump"],
        restored["remote_dump"].replace("/neo4j.dump", "/MANIFEST"),
    ]
    assert dict(source.uploads)[restored["remote_dump"]] == DUMP_BYTES
    assert len(source.restores) == 1
    assert "GRAPHITI_RESTORE_HOME=/opt/neo4j-graphiti-restore" in source.restores[0]
    assert "/opt/backup-graphiti.sh restore" in source.restores[0]
    assert "/opt/neo4j-graphiti-restore" not in Path(config.restore_root).parts


def test_restore_rejects_artifact_with_unsafe_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    unsafe = tmp_path / "dev-unsafe.tar"
    with tarfile.open(unsafe, mode="w") as archive:
        body = b"evil"
        info = tarfile.TarInfo("../evil")
        info.size = len(body)
        archive.addfile(info, io.BytesIO(body))
    name = "dev-graphiti-20270101T040000Z.tar"
    store.publish_file(name, unsafe)
    source = _FakeSource(config)
    _install_source(monkeypatch, source)

    with pytest.raises(backup_lib.BackupError, match="unsafe member"):
        graphiti_backup.restore_graphiti_backup(settings, store, config, name=name, confirm=True)
    assert source.uploads == []
    assert source.restores == []


def test_ssh_source_rejects_roots_with_parent_segments(tmp_path: Path) -> None:
    config = _config(tmp_path)
    for change in (
        {"root": "/opt/../etc"},
        {"restore_root": "/opt/graphiti-restore/../etc"},
        {"restore_home": "/opt/../etc"},
    ):
        with pytest.raises(backup_lib.BackupError):
            graphiti_backup.GraphitiSource(_replace(config, **change))


def test_source_rejects_parent_segment_and_escaping_paths(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = _FakeSource(
        config,
        output="1700000000.0 /opt/graphiti-backups/../etc/20270101-040000/neo4j.dump\n",
    )
    with pytest.raises(backup_lib.BackupError):
        source.latest()

    for bad in (
        "/opt/graphiti-backups/../etc/neo4j.dump",
        "/opt/graphiti-backups/20270101-040000/../20270101-040000/neo4j.dump",
        "/opt/graphiti-backups/20270101-040000/../20270101-040000/../../etc/passwd",
    ):
        with pytest.raises(backup_lib.BackupError, match="outside the backup root"):
            source.download(bad, tmp_path / "dev-bad.dump")
        with pytest.raises(backup_lib.BackupError, match="outside the backup root"):
            source.read_text(bad)

    staging = tmp_path / "dev-staging.dump"
    staging.write_bytes(b"payload")
    real_source = graphiti_backup.GraphitiSource(config)
    with pytest.raises(backup_lib.BackupError, match="outside the staging root"):
        real_source.upload(staging, "/opt/graphiti-restore/../etc/neo4j.dump")
    with pytest.raises(backup_lib.BackupError, match="outside the staging root"):
        source.restore("/opt/graphiti-restore/../etc/neo4j.dump")


def test_valid_remote_paths_are_still_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    staging = tmp_path / "dev-upload.dump"
    staging.write_bytes(b"payload")

    class _Completed:
        returncode = 0
        stdout = b"restored into isolated home\n"
        stderr = b""

    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> _Completed:
        commands.append(command)
        return _Completed()

    monkeypatch.setattr(graphiti_backup.subprocess, "run", fake_run)
    source = graphiti_backup.GraphitiSource(config)
    source.upload(staging, "/opt/graphiti-restore/20270101-040000/neo4j.dump")
    assert source.restore("/opt/graphiti-restore/20270101-040000/neo4j.dump") == (
        "restored into isolated home\n"
    )
    assert len(commands) == 2
    assert "/opt/graphiti-restore/20270101-040000/neo4j.dump" in commands[0][-1]
