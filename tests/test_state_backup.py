"""状态与配置归档：SQLite 在线快照、清单、安全解压、停服门禁与逐文件回滚。"""

from __future__ import annotations

import io
import os
import sqlite3
import stat
import tarfile
from pathlib import Path
from typing import Any

import pytest

from app import backup as backup_lib
from app import state_backup
from app.backup_artifacts import ArtifactSpec, ArtifactStore


def _sqlite(path: Path, note: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("create table if not exists notes (note text)")
        connection.execute("delete from notes")
        connection.execute("insert into notes values (?)", (note,))


def _paths(root: Path, *, note: str = "archived") -> state_backup.StateBackupPaths:
    paths = state_backup.StateBackupPaths(
        sqlite=root / "data" / "ai-memory.sqlite",
        secrets=root / "data" / "secrets.sqlite",
        secrets_key=root / "data" / "secrets.key",
        env=root / ".env",
        certs=root / "certs",
        data=root / "data",
    )
    _sqlite(paths.sqlite, note)
    _sqlite(paths.secrets, "secret-row")
    paths.secrets_key.write_bytes(b"test-wrapping-key")
    paths.env.write_text("AI_MEMORY_TEST=archived\n", encoding="utf-8")
    paths.certs.mkdir(parents=True, exist_ok=True)
    (paths.certs / "server.crt").write_bytes(b"test certificate")
    (paths.data / "eval-questions.json").write_text("[]", encoding="utf-8")
    (paths.data / "graphiti-dead-letter-1.jsonl").write_text("{}\n", encoding="utf-8")
    (paths.data / "report.txt").write_text("runtime report stays out", encoding="utf-8")
    return paths


def _settings(tmp_path: Path, *, target: str = ""):
    return backup_lib.load_settings(
        {
            "AI_MEMORY_BACKUP_PREFIX": "dev",
            "AI_MEMORY_BACKUP_TARGET": target,
            "AI_MEMORY_BACKUP_KEY": "test-state-key",
            "AI_MEMORY_S3_ENDPOINT": "https://s3.example",
            "AI_MEMORY_S3_BUCKET": "test-bucket",
            "AI_MEMORY_S3_ACCESS_KEY": "AKID",
            "AI_MEMORY_S3_SECRET_KEY": "secret",
        },
        directory=str(tmp_path / "backups"),
    )


def _store(tmp_path: Path, settings: backup_lib.BackupSettings) -> ArtifactStore:
    return ArtifactStore(
        settings,
        ArtifactSpec(
            kind="state",
            suffix=state_backup.ARCHIVE_SUFFIX,
            directory=Path(settings.directory) / "state",
            keep=5,
        ),
    )


def _tar_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


def test_build_state_archive_snapshots_sqlite_and_lists_required_and_optional_files(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path / "source")

    archive_bytes, manifest = state_backup.build_state_archive(
        paths, created_at="2027-01-01T04:00:00+00:00"
    )

    assert manifest["created_at"] == "2027-01-01T04:00:00+00:00"
    assert manifest["missing"] == [
        "config/embed.json",
        "config/graphiti-inflight.json",
        "config/graphiti_queue.json",
        "config/reembed.json",
    ]
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        names = archive.getnames()
        assert "manifest.json" in names
        assert "ai-memory.sqlite" in names
        assert "secrets.sqlite" in names
        assert "secrets.key" in names
        assert "env" in names
        assert "certs/server.crt" in names
        assert "config/eval-questions.json" in names
        assert "config/graphiti-dead-letter-1.jsonl" in names
        assert "report.txt" not in names
        assert "data/report.txt" not in names
        snapshot = archive.extractfile("ai-memory.sqlite").read()
    with sqlite3.connect(":memory:") as restored:
        restored.deserialize(snapshot)
        assert restored.execute("select note from notes").fetchone() == ("archived",)


def test_build_state_archive_requires_sqlite_and_secrets_key(tmp_path: Path) -> None:
    paths = _paths(tmp_path / "source")
    paths.sqlite.unlink()
    with pytest.raises(backup_lib.BackupError, match="requires data/ai-memory.sqlite"):
        state_backup.build_state_archive(paths)

    paths = _paths(tmp_path / "source2")
    paths.secrets_key.unlink()
    with pytest.raises(backup_lib.BackupError, match="requires the secrets wrapping key"):
        state_backup.build_state_archive(paths)


def test_stage_rejects_unsafe_members_and_invalid_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    store.spec.directory.mkdir(parents=True, exist_ok=True)
    name = "dev-state-20270101T040000Z.tar.gz"

    for bad_name in ("../evil.txt", "/etc/passwd", "certs/../../evil", "report.txt"):
        artifact = tmp_path / "bad.tar.gz"
        artifact.write_bytes(_tar_bytes({bad_name: b"bad"}))
        with pytest.raises(backup_lib.BackupError, match="unsafe member"):
            state_backup.stage_state_backup(
                store, name, settings.key, tmp_path / "stage", artifact=artifact
            )

    broken = tmp_path / "broken.tar.gz"
    broken.write_bytes(_tar_bytes({"ai-memory.sqlite": b"not sqlite"}))
    with pytest.raises(backup_lib.BackupError, match="SQLite database is invalid"):
        state_backup.stage_state_backup(
            store, name, settings.key, tmp_path / "stage", artifact=broken
        )


def test_restore_gate_and_per_file_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _paths(tmp_path / "source")
    settings = _settings(tmp_path)
    store = _store(tmp_path, settings)
    archive, _manifest = state_backup.build_state_archive(source)
    name = "dev-state-20270101T040000Z.tar.gz"
    store.publish(name, backup_lib.seal_archive(archive, settings.key))

    live = _paths(tmp_path / "live", note="live-before")
    live.env.write_text("AI_MEMORY_TEST=live\n", encoding="utf-8")
    (live.certs / "server.crt").write_bytes(b"live certificate")
    (live.data / "eval-questions.json").write_text("[\"live\"]", encoding="utf-8")
    live.secrets_key.write_bytes(b"live-wrapping-key")
    os.chmod(live.secrets_key, 0o644)
    os.chmod(live.env, 0o644)

    plan = state_backup.restore_state_backup(settings, store, live, name=name, confirm=False)
    assert plan["dry_run"] is True
    assert live.env.read_text(encoding="utf-8") == "AI_MEMORY_TEST=live\n"

    with pytest.raises(backup_lib.BackupError, match="service to be stopped"):
        state_backup.restore_state_backup(settings, store, live, name=name, confirm=True)
    assert live.env.read_text(encoding="utf-8") == "AI_MEMORY_TEST=live\n"

    restored = state_backup.restore_state_backup(
        settings, store, live, name=name, confirm=True, service_stopped=True
    )
    assert restored["dry_run"] is False
    assert "ai-memory.sqlite" in restored["files"]
    assert "config/eval-questions.json" in restored["files"]
    assert live.env.read_text(encoding="utf-8") == "AI_MEMORY_TEST=archived\n"
    assert (live.certs / "server.crt").read_bytes() == b"test certificate"
    assert (live.data / "eval-questions.json").read_text(encoding="utf-8") == "[]"
    assert stat.S_IMODE(live.env.stat().st_mode) == 0o600
    assert stat.S_IMODE(live.secrets_key.stat().st_mode) == 0o600

    rollback = Path(restored["rollback"])
    assert rollback.parent == Path(settings.directory) / "restore-rollback"
    assert (rollback / "ai-memory.sqlite").is_file()
    assert (rollback / "secrets.sqlite").is_file()
    assert (rollback / "secrets.key").read_bytes() == b"live-wrapping-key"
    assert (rollback / "env").read_text(encoding="utf-8") == "AI_MEMORY_TEST=live\n"
    assert (rollback / "certs" / "server.crt").read_bytes() == b"live certificate"
    assert (rollback / "config" / "eval-questions.json").read_text(encoding="utf-8") == '["live"]'
    with sqlite3.connect(live.sqlite) as connection:
        assert connection.execute("select note from notes").fetchone() == ("archived",)
    with sqlite3.connect(rollback / "ai-memory.sqlite") as connection:
        assert connection.execute("select note from notes").fetchone() == ("live-before",)
    assert not list(live.data.glob("*.restore-tmp"))


def test_run_state_backup_resumes_pending_artifact_without_rebuilding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path / "source")
    settings = _settings(tmp_path, target="s3")
    store = _store(tmp_path, settings)
    built: list[int] = []
    real_build = state_backup.build_state_archive
    fail_upload = True

    def counting_build(paths: state_backup.StateBackupPaths) -> tuple[bytes, dict[str, Any]]:
        built.append(1)
        return real_build(paths)

    def flaky_upload(
        settings: backup_lib.BackupSettings,
        name: str,
        body: bytes,
        **kwargs: Any,
    ) -> str:
        del settings, name, body, kwargs
        if fail_upload:
            raise backup_lib.BackupError("test upload interrupted")
        return "test-remote/state"

    monkeypatch.setattr(state_backup, "build_state_archive", counting_build)
    monkeypatch.setattr(backup_lib, "upload", flaky_upload)

    with pytest.raises(backup_lib.BackupError, match="upload interrupted"):
        state_backup.run_state_backup(settings, store, paths)
    assert len(built) == 1

    fail_upload = False
    result = state_backup.run_state_backup(settings, store, paths)
    assert result["resumed"] is True
    assert result["name"].startswith("dev-state-")
    assert len(built) == 1
