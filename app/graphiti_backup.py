"""Pull the latest Graphiti Neo4j dump into a default-storage backup artifact.

Graphiti runs on a separate host, so the scheduler reads the newest local
dump over SSH, packages it with its MANIFEST, seals it as a streaming artifact,
and uploads it through the shared ArtifactStore. The source host keeps its own
local dump retention; this module never restores or deletes remote dumps.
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
from pathlib import Path, PurePosixPath
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import ArtifactStore, open_backup_file

ARTIFACT_SUFFIX = ".tar"
_HOST = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")
_USER = re.compile(r"^[A-Za-z0-9._-]+$")
_ROOT = re.compile(r"^/[A-Za-z0-9._/-]+$")
_STAMP = re.compile(r"^\d{8}-\d{6}$")


def _valid_root(value: str) -> bool:
    return bool(_ROOT.fullmatch(value)) and ".." not in PurePosixPath(value).parts


def _within(path: str, root: str) -> bool:
    if not _ROOT.fullmatch(path) or not _ROOT.fullmatch(root):
        return False
    root_path = PurePosixPath(root)
    candidate = PurePosixPath(path)
    if ".." in root_path.parts or ".." in candidate.parts:
        return False
    return candidate != root_path and candidate.is_relative_to(root_path)


@dataclass(frozen=True)
class GraphitiBackupConfig:
    host: str
    user: str
    port: int
    key_path: Path
    root: str = "/opt/graphiti-backups"
    timeout: float = 1800.0
    restore_root: str = "/opt/graphiti-restore"
    restore_home: str = "/opt/neo4j-graphiti-restore"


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
        root=str(environ.get("AI_MEMORY_GRAPHITI_BACKUP_ROOT") or "/opt/graphiti-backups").strip(),
        restore_root=str(
            environ.get("AI_MEMORY_GRAPHITI_RESTORE_ROOT") or "/opt/graphiti-restore"
        ).strip(),
        restore_home=str(
            environ.get("AI_MEMORY_GRAPHITI_RESTORE_HOME") or "/opt/neo4j-graphiti-restore"
        ).strip(),
    )


class GraphitiSource:
    """Read-only SSH access to the source host backup directory."""

    def __init__(self, config: GraphitiBackupConfig) -> None:
        if not _HOST.fullmatch(config.host) or config.host.startswith("-"):
            raise backup_lib.BackupError("graphiti backup host is invalid")
        if not _USER.fullmatch(config.user) or config.user.startswith("-"):
            raise backup_lib.BackupError("graphiti backup user is invalid")
        if not 1 <= int(config.port) <= 65535:
            raise backup_lib.BackupError("graphiti backup port is invalid")
        if not _valid_root(config.root):
            raise backup_lib.BackupError("graphiti backup root is invalid")
        if not _valid_root(config.restore_root) or not _valid_root(config.restore_home):
            raise backup_lib.BackupError("graphiti restore path is invalid")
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
            stdout: Any = destination.open("wb") if destination is not None else subprocess.PIPE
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
            not _within(path, self.config.root)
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
        if not _within(path, self.config.root):
            raise backup_lib.BackupError("graphiti backup path is outside the backup root")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._run(f"cat {shlex.quote(path)}", destination)
        return destination.stat().st_size

    def upload(self, source: Path, destination: str) -> None:
        """Copy one prepared restore file into the dedicated remote staging root."""
        root = self.config.restore_root.rstrip("/")
        if not _within(destination, root):
            raise backup_lib.BackupError("graphiti restore path is outside the staging root")
        command = (
            f"mkdir -p {shlex.quote(str(Path(destination).parent))} && "
            f"cat > {shlex.quote(destination)}"
        )
        try:
            with source.open("rb") as reader:
                completed = subprocess.run(
                    self._ssh(command),
                    stdin=reader,
                    capture_output=True,
                    timeout=self.config.timeout,
                    check=False,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise backup_lib.BackupError("graphiti restore upload failed") from exc
        if completed.returncode != 0:
            raise backup_lib.BackupError("graphiti restore upload failed")

    def restore(self, dump: str) -> str:
        """Load one staged dump into the isolated restore home and verify it."""
        root = self.config.restore_root.rstrip("/")
        if not _within(dump, root) or Path(dump).name != "neo4j.dump":
            raise backup_lib.BackupError("graphiti restore dump is outside the staging root")
        command = (
            f"GRAPHITI_RESTORE_HOME={shlex.quote(self.config.restore_home)} "
            f"/opt/backup-graphiti.sh restore {shlex.quote(dump)}"
        )
        return self._run(command).decode("utf-8", errors="replace")

    def read_text(self, path: str) -> str:
        if not _within(path, self.config.root):
            raise backup_lib.BackupError("graphiti backup path is outside the backup root")
        return self._run(f"cat {shlex.quote(path)}").decode("utf-8", errors="replace")


def restore_graphiti_backup(
    settings: backup_lib.BackupSettings,
    store: ArtifactStore,
    config: GraphitiBackupConfig,
    *,
    name: str = "",
    confirm: bool = False,
    artifact: Path | None = None,
) -> dict[str, Any]:
    """Stage one artifact and restore it into the isolated Graphiti restore home."""
    selected = name or store.newest()
    if not store.owns(selected):
        raise backup_lib.BackupError("graphiti backup artifact name is not owned by this kind")
    plan = {
        "ok": True,
        "dry_run": not confirm,
        "kind": "graphiti",
        "name": selected,
        "staging_root": config.restore_root,
        "restore_home": config.restore_home,
        "rollback": "the live Graphiti home is never overwritten by this restore",
    }
    if not confirm:
        return plan
    source = GraphitiSource(config)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    remote_dir = f"{config.restore_root.rstrip('/')}/{stamp}"
    with tempfile.TemporaryDirectory(prefix="ai-memory-graphiti-restore-") as temporary:
        root = Path(temporary)
        artifact = artifact or store.download(selected, root / selected)
        plain = root / "graphiti.tar"
        open_backup_file(artifact, plain, settings.key)
        dump_path = root / "neo4j.dump"
        manifest_path = root / "MANIFEST"
        with tarfile.open(plain, mode="r:") as archive:
            for member in archive.getmembers():
                if member.name not in {"neo4j.dump", "MANIFEST"} or not member.isfile():
                    raise backup_lib.BackupError("graphiti backup contains an unsafe member")
                reader = archive.extractfile(member)
                if reader is None:
                    raise backup_lib.BackupError("graphiti backup member cannot be read")
                target = dump_path if member.name == "neo4j.dump" else manifest_path
                with target.open("wb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        writer.write(chunk)
        if not dump_path.is_file() or not manifest_path.is_file():
            raise backup_lib.BackupError("graphiti backup is missing dump or MANIFEST")
        source.upload(dump_path, f"{remote_dir}/neo4j.dump")
        source.upload(manifest_path, f"{remote_dir}/MANIFEST")
        output = source.restore(f"{remote_dir}/neo4j.dump")
    plan.update(
        {
            "dry_run": False,
            "remote_dump": f"{remote_dir}/neo4j.dump",
            "restore_output": output[-4000:],
        }
    )
    return plan


def run_graphiti_backup(
    settings: backup_lib.BackupSettings,
    store: ArtifactStore,
    config: GraphitiBackupConfig,
) -> dict[str, Any]:
    """Package and publish the newest source-host dump, or resume a pending artifact."""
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
