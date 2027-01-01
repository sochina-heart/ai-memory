"""Consistent state and configuration archive for the default object storage.

The archive carries the auxiliary SQLite databases, the encrypted configuration
store and its wrapping key, the process environment file, certificates, and a
small allow-list of local configuration files. Runtime reports, exports, logs,
and rebuildable caches stay out.
"""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import ArtifactStore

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
