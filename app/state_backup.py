"""Consistent state and configuration archive for the default object storage.

The archive carries the auxiliary SQLite databases, the encrypted configuration
store and its wrapping key, the process environment file, certificates, and a
small allow-list of local configuration files. Runtime reports, exports, logs,
and rebuildable caches stay out.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import ArtifactStore, open_backup_file, write_bytes_atomic

ARCHIVE_SUFFIX = ".tar.gz"
_OPTIONAL_CONFIG_FILES = (
    "eval-questions.json",
    "embed.json",
    "reembed.json",
    "graphiti_queue.json",
    "graphiti-inflight.json",
)
_OPTIONAL_CONFIG_GLOBS = ("graphiti-dead-letter*.jsonl",)


@dataclass(frozen=True)
class StateBackupPaths:
    sqlite: Path
    secrets: Path
    secrets_key: Path
    env: Path
    certs: Path
    data: Path


def _add_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(payload)
    info.mtime = 0
    archive.addfile(info, io.BytesIO(payload))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        return False
    return True


def _regular_file(path: Path, root: Path) -> bool:
    return path.is_file() and not path.is_symlink() and _inside(path, root)


def build_state_archive(
    paths: StateBackupPaths,
    *,
    created_at: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Build one tar.gz and return its bytes plus a non-sensitive manifest."""
    moment = created_at or datetime.now(UTC).isoformat()
    members: list[tuple[str, bytes]] = []
    missing: list[str] = []

    if not paths.sqlite.is_file():
        raise backup_lib.BackupError("state backup requires data/ai-memory.sqlite")
    sqlite = backup_lib.read_sqlite_snapshot(paths.sqlite)
    if sqlite is None:
        raise backup_lib.BackupError("state backup could not snapshot ai-memory.sqlite")
    members.append(("ai-memory.sqlite", sqlite))

    if paths.secrets.is_file():
        secrets = backup_lib.read_sqlite_snapshot(paths.secrets)
        if secrets is None:
            raise backup_lib.BackupError("state backup could not snapshot secrets.sqlite")
        members.append(("secrets.sqlite", secrets))
        if not _regular_file(paths.secrets_key, paths.secrets_key.parent):
            raise backup_lib.BackupError("state backup requires the secrets wrapping key")
        members.append(("secrets.key", paths.secrets_key.read_bytes()))
    else:
        missing.append("secrets.sqlite")

    if _regular_file(paths.env, paths.env.parent):
        members.append(("env", paths.env.read_bytes()))
    else:
        missing.append("env")

    if paths.certs.is_dir():
        for path in sorted(paths.certs.rglob("*")):
            if not _regular_file(path, paths.certs):
                continue
            relative = path.relative_to(paths.certs).as_posix()
            members.append((f"certs/{relative}", path.read_bytes()))
    else:
        missing.append("certs")

    config_names = list(_OPTIONAL_CONFIG_FILES)
    for pattern in _OPTIONAL_CONFIG_GLOBS:
        config_names.extend(path.name for path in sorted(paths.data.glob(pattern)))
    for name in dict.fromkeys(config_names):
        path = paths.data / name
        if _regular_file(path, paths.data):
            members.append((f"config/{name}", path.read_bytes()))
        elif name in _OPTIONAL_CONFIG_FILES:
            missing.append(f"config/{name}")

    manifest = {
        "version": 1,
        "created_at": moment,
        "included": [{"name": name, "bytes": len(body)} for name, body in members],
        "missing": sorted(set(missing)),
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body in members:
            _add_bytes(archive, name, body)
        _add_bytes(
            archive,
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode(),
        )
    return buffer.getvalue(), manifest


_STATE_MEMBER_LIMIT = 64 * 1024 * 1024


def _state_member_allowed(name: str) -> bool:
    if name in {"ai-memory.sqlite", "secrets.sqlite", "secrets.key", "env", "manifest.json"}:
        return True
    return name.startswith(("certs/", "config/"))


def _sqlite_ok(path: Path) -> bool:
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        return connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.Error:
        return False
    finally:
        connection.close()


def stage_state_backup(
    store: ArtifactStore,
    name: str,
    secret: str,
    staging: Path,
    *,
    artifact: Path | None = None,
) -> dict[str, Any]:
    """Download, verify, decrypt, and safely extract one state artifact."""
    artifact = artifact or store.download(name, staging / name)
    plain = staging / "state.tar.gz"
    open_backup_file(artifact, plain, secret)
    files = staging / "files"
    files.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {}
    extracted: list[str] = []
    with tarfile.open(plain, mode="r:gz") as archive:
        for member in archive.getmembers():
            normalized = member.name.removeprefix("./")
            if (
                not _state_member_allowed(normalized)
                or normalized.startswith("/")
                or ".." in normalized.split("/")
                or not member.isfile()
                or member.size < 0
                or member.size > _STATE_MEMBER_LIMIT
            ):
                raise backup_lib.BackupError("state backup contains an unsafe member")
            reader = archive.extractfile(member)
            if reader is None:
                raise backup_lib.BackupError("state backup member cannot be read")
            body = reader.read(_STATE_MEMBER_LIMIT + 1)
            if len(body) > _STATE_MEMBER_LIMIT:
                raise backup_lib.BackupError("state backup member is too large")
            if normalized == "manifest.json":
                try:
                    manifest = json.loads(body)
                except ValueError as exc:
                    raise backup_lib.BackupError("state backup manifest is invalid") from exc
                continue
            write_bytes_atomic(files / normalized, body)
            extracted.append(normalized)
    if "ai-memory.sqlite" not in extracted or not _sqlite_ok(files / "ai-memory.sqlite"):
        raise backup_lib.BackupError("state backup SQLite database is invalid")
    if "secrets.sqlite" in extracted and not _sqlite_ok(files / "secrets.sqlite"):
        raise backup_lib.BackupError("state backup secrets database is invalid")
    return {"root": files, "manifest": manifest, "files": sorted(extracted)}


def _state_target(name: str, paths: StateBackupPaths) -> Path:
    if name == "ai-memory.sqlite":
        return paths.sqlite
    if name == "secrets.sqlite":
        return paths.secrets
    if name == "secrets.key":
        return paths.secrets_key
    if name == "env":
        return paths.env
    if name.startswith("certs/"):
        return paths.certs / name.removeprefix("certs/")
    if name.startswith("config/"):
        return paths.data / name.removeprefix("config/")
    raise backup_lib.BackupError("state backup member has no restore target")


def apply_state_stage(
    stage: Mapping[str, Any],
    paths: StateBackupPaths,
    rollback_root: Path,
) -> dict[str, Any]:
    """Atomically replace included files after preserving every current target."""
    files = Path(stage["root"])
    restored: list[str] = []
    rollback_root.mkdir(parents=True, exist_ok=True)
    for name in stage["files"]:
        source = files / name
        target = _state_target(name, paths)
        target.parent.mkdir(parents=True, exist_ok=True)
        rollback = rollback_root / name
        if target.is_file():
            rollback.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, rollback)
        temporary = target.with_name(f".{target.name}.restore-tmp")
        shutil.copy2(source, temporary)
        if name in {"secrets.key", "env"}:
            os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        restored.append(name)
    return {"restored": restored, "rollback": str(rollback_root)}


def restore_state_backup(
    settings: backup_lib.BackupSettings,
    store: ArtifactStore,
    paths: StateBackupPaths,
    *,
    name: str = "",
    confirm: bool = False,
    service_stopped: bool = False,
    artifact: Path | None = None,
) -> dict[str, Any]:
    """Plan or apply one state restore; live replacement requires a stopped service."""
    selected = name or store.newest()
    if not store.owns(selected):
        raise backup_lib.BackupError("state backup artifact name is not owned by this kind")
    plan = {
        "ok": True,
        "dry_run": not confirm,
        "kind": "state",
        "name": selected,
        "targets": [
            str(paths.sqlite),
            str(paths.secrets),
            str(paths.secrets_key),
            str(paths.env),
            str(paths.certs),
            str(paths.data),
        ],
        "rollback": "copy every current target into a timestamped rollback directory",
    }
    if not confirm:
        return plan
    if not service_stopped:
        raise backup_lib.BackupError("state restore requires the ai-memory service to be stopped")
    with tempfile.TemporaryDirectory(prefix="ai-memory-state-restore-") as temporary:
        root = Path(temporary)
        stage = stage_state_backup(store, selected, settings.key, root, artifact=artifact)
        rollback = (
            Path(settings.directory)
            / "restore-rollback"
            / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        )
        applied = apply_state_stage(stage, paths, rollback)
    plan.update({"dry_run": False, **applied, "files": stage["files"]})
    return plan


def run_state_backup(
    settings: backup_lib.BackupSettings,
    store: ArtifactStore,
    paths: StateBackupPaths,
) -> dict[str, Any]:
    """Build or resume one state archive, then publish it through the store."""
    store.preflight()
    pending = store.pending()
    if pending is not None and pending.body is not None:
        result = store.publish(pending.name, pending.body, source=pending.source)
        result["resumed"] = True
        return result
    if pending is not None:
        store.save_source(pending.name, {**pending.source, "uploaded": True, "abandoned": True})
    archive, manifest = build_state_archive(paths)
    sealed = backup_lib.seal_archive(archive, settings.key)
    name = store.name(datetime.now(UTC))
    result = store.publish(
        name,
        sealed,
        source={
            "kind": "state",
            "created_at": manifest["created_at"],
            "included": manifest["included"],
            "missing": manifest["missing"],
            "plain_bytes": len(archive),
        },
    )
    result.update(
        {
            "included": len(manifest["included"]),
            "missing": manifest["missing"],
            "plain_bytes": len(archive),
        }
    )
    return result
