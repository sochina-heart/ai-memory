"""Pull the latest Graphiti Neo4j dump into a default-storage backup artifact.

Graphiti runs on a separate host, so the NAS-side scheduler reads the newest
local dump over SSH, packages it with its MANIFEST, seals it as a streaming
artifact, and uploads it through the shared ArtifactStore. The VPS keeps its
own local dump retention; this module never restores or deletes remote dumps.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import tarfile
import tempfile
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import ArtifactStore

ARTIFACT_SUFFIX = ".tar"
_HOST = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")
_USER = re.compile(r"^[A-Za-z0-9._-]+$")
_ROOT = re.compile(r"^/[A-Za-z0-9._/-]+$")
_STAMP = re.compile(r"^\d{8}-\d{6}$")


@dataclass(frozen=True)
class GraphitiBackupConfig:
    host: str
    user: str
    port: int
    key_path: Path
    root: str = "/opt/graphiti-backups"
    timeout: float = 1800.0


@dataclass(frozen=True)
class RemoteDump:
    path: str
    manifest: str
    modified: float


def config_from_env(
    environ: Mapping[str, str],
    *,
    graphiti_uri: str = "",
) -> GraphitiBackupConfig:
    """Build the SSH source from page-saved values with safe production defaults."""
    host = str(environ.get("AI_MEMORY_GRAPHITI_BACKUP_HOST") or "").strip()
    if not host:
        host = urllib.parse.urlsplit(graphiti_uri).hostname or ""
    if not host:
        raise backup_lib.BackupError("graphiti backup host is not configured")
    raw_port = str(environ.get("AI_MEMORY_GRAPHITI_BACKUP_PORT") or "2222").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise backup_lib.BackupError("graphiti backup port is invalid") from exc
    key = Path(
        str(environ.get("AI_MEMORY_GRAPHITI_BACKUP_KEY") or "~/.ssh/id_ed25519")
    ).expanduser()
    return GraphitiBackupConfig(
        host=host,
        user=str(environ.get("AI_MEMORY_GRAPHITI_BACKUP_USER") or "root").strip(),
        port=port,
        key_path=key,
        root=str(
            environ.get("AI_MEMORY_GRAPHITI_BACKUP_ROOT") or "/opt/graphiti-backups"
        ).strip(),
    )


class GraphitiSource:
    """Read-only SSH access to the VPS backup directory."""

    def __init__(self, config: GraphitiBackupConfig) -> None:
        if not _HOST.fullmatch(config.host) or config.host.startswith("-"):
            raise backup_lib.BackupError("graphiti backup host is invalid")
        if not _USER.fullmatch(config.user) or config.user.startswith("-"):
            raise backup_lib.BackupError("graphiti backup user is invalid")
        if not 1 <= int(config.port) <= 65535:
            raise backup_lib.BackupError("graphiti backup port is invalid")
        if not _ROOT.fullmatch(config.root):
            raise backup_lib.BackupError("graphiti backup root is invalid")
        if not config.key_path.is_file():
            raise backup_lib.BackupError("graphiti backup SSH key is missing")
        self.config = config

    def _ssh(self, command: str) -> list[str]:
        return [
            "ssh",
            "-p",
            str(self.config.port),
            "-i",
            str(self.config.key_path),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "LogLevel=ERROR",
            f"{self.config.user}@{self.config.host}",
            command,
        ]

    def _run(self, command: str, destination: Path | None = None) -> bytes:
        try:
            stdout: Any = (
                destination.open("wb") if destination is not None else subprocess.PIPE
            )
        except OSError as exc:
            raise backup_lib.BackupError("graphiti backup destination is not writable") from exc
        try:
            completed = subprocess.run(
                self._ssh(command),
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=subprocess.PIPE,
                timeout=self.config.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise backup_lib.BackupError("graphiti backup SSH request failed") from exc
        finally:
            if destination is not None:
                stdout.close()
        if completed.returncode != 0:
            if destination is not None:
                destination.unlink(missing_ok=True)
            raise backup_lib.BackupError("graphiti backup SSH request failed")
        return completed.stdout or b""

    def latest(self) -> RemoteDump:
        root = shlex.quote(self.config.root.rstrip("/"))
        command = (
            f"find {root} -mindepth 2 -maxdepth 2 -type f -name neo4j.dump "
            "-printf '%T@ %p\\n' | sort -n | tail -n 1"
        )
        output = self._run(command).decode("utf-8", errors="replace").strip()
        if not output:
            raise backup_lib.BackupError("graphiti backup has no local dump")
        modified, path = output.split(" ", 1)
        try:
            modified_at = float(modified)
        except ValueError as exc:
            raise backup_lib.BackupError("graphiti backup returned an invalid timestamp") from exc
        directory = Path(path).parent
        if (
            not path.startswith(self.config.root.rstrip("/") + "/")
            or Path(path).name != "neo4j.dump"
            or not _STAMP.fullmatch(directory.name)
        ):
            raise backup_lib.BackupError("graphiti backup returned an invalid dump path")
        return RemoteDump(
            path=path,
            manifest=str(directory / "MANIFEST"),
            modified=modified_at,
        )

    def download(self, path: str, destination: Path) -> int:
        if not path.startswith(self.config.root.rstrip("/") + "/"):
            raise backup_lib.BackupError("graphiti backup path is outside the backup root")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._run(f"cat {shlex.quote(path)}", destination)
        return destination.stat().st_size

    def read_text(self, path: str) -> str:
        if not path.startswith(self.config.root.rstrip("/") + "/"):
            raise backup_lib.BackupError("graphiti backup path is outside the backup root")
        return self._run(f"cat {shlex.quote(path)}").decode("utf-8", errors="replace")


def run_graphiti_backup(
    settings: backup_lib.BackupSettings,
    store: ArtifactStore,
    config: GraphitiBackupConfig,
) -> dict[str, Any]:
    """Package and publish the newest VPS dump, or resume a pending artifact."""
    store.preflight()
    pending = store.pending(load_body=False)
    if pending is not None and pending.local is not None:
        result = store.publish_file(pending.name, pending.local, source=pending.source)
        result["resumed"] = True
        return result
    if pending is not None:
        store.save_source(pending.name, {**pending.source, "uploaded": True, "abandoned": True})

    source = GraphitiSource(config)
    dump = source.latest()
    with tempfile.TemporaryDirectory(prefix="ai-memory-graphiti-") as temporary:
        root = Path(temporary)
        dump_path = root / "neo4j.dump"
        manifest_path = root / "MANIFEST"
        archive_path = root / "graphiti.tar"
        dump_bytes = source.download(dump.path, dump_path)
        manifest = source.read_text(dump.manifest)
        manifest_path.write_text(manifest, encoding="utf-8")
        with tarfile.open(archive_path, mode="w") as archive:
            archive.add(dump_path, arcname="neo4j.dump", recursive=False)
            archive.add(manifest_path, arcname="MANIFEST", recursive=False)
        name = store.name(datetime.now(UTC))
        result = store.publish_file(
            name,
            archive_path,
            source={
                "kind": "graphiti",
                "remote_dump": dump.path,
                "remote_manifest": dump.manifest,
                "remote_modified": dump.modified,
                "dump_bytes": dump_bytes,
                "manifest": manifest,
                "created_at": datetime.now(UTC).isoformat(),
            },
        )
    result.update({"dump_bytes": dump_bytes, "remote_dump": dump.path})
    return result
