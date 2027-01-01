"""Reusable local + default-object-storage handling for typed backup artifacts.

Memory archives keep their existing path in `app.backup`. Every other backup
kind (Qdrant, state, Graphiti, and future kinds) uses one `ArtifactSpec` and
one `ArtifactStore`, so naming, checksums, resumable uploads, source metadata,
and retention stay identical instead of being reimplemented per kind.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib

logger = logging.getLogger("ai-memory-mcp")


@dataclass(frozen=True)
class ArtifactSpec:
    """One backup kind's storage identity and retention."""

    kind: str
    suffix: str
    directory: Path
    keep: int


@dataclass(frozen=True)
class PendingArtifact:
    """Newest artifact whose local build or remote upload did not finish."""

    name: str
    source: dict[str, Any]
    local: Path | None
    body: bytes | None


def write_bytes_atomic(path: Path, body: bytes) -> None:
    """Replace one file atomically so a crash never leaves a partial artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(body)
    os.replace(temporary, path)


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def gzip_file(source: Path, destination: Path, *, level: int = 3) -> int:
    """Stream-compress one file and return the compressed byte count."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    with source.open("rb") as reader, temporary.open("wb") as writer:
        with gzip.GzipFile(fileobj=writer, mode="wb", compresslevel=level, mtime=0) as archive:
            while chunk := reader.read(1024 * 1024):
                archive.write(chunk)
    os.replace(temporary, destination)
    return destination.stat().st_size


class ArtifactStore:
    """Local files plus the selected default object storage for one kind."""

    def __init__(self, settings: backup_lib.BackupSettings, spec: ArtifactSpec) -> None:
        self.settings = settings
        self.spec = spec

    def preflight(self) -> None:
        problem = backup_lib.requirement_error(self.settings)
        if problem:
            raise backup_lib.BackupError(problem)
        key_problem = backup_lib.remote_key_error(self.settings)
        if key_problem:
            raise backup_lib.BackupError(key_problem)

    def name(self, when: datetime) -> str:
        return backup_lib.artifact_name(
            self.settings.prefix, self.spec.kind, when, self.spec.suffix
        )

    def owns(self, name: str) -> bool:
        return backup_lib.owned_archive_name(
            name,
            self.settings.prefix,
            kind=self.spec.kind,
            suffix=self.spec.suffix,
        )

    def local_path(self, name: str) -> Path:
        return self.spec.directory / name

    def source_path(self, name: str) -> Path:
        return self.spec.directory / f"{name}.source.json"

    def upload_state_path(self, name: str) -> Path:
        return self.spec.directory / f"{name}.upload.json"

    def checksum_path(self, name: str) -> Path:
        return self.spec.directory / f"{name}.sha256"

    def save_source(self, name: str, source: Mapping[str, Any]) -> dict[str, Any]:
        document = dict(source)
        document.setdefault("uploaded", False)
        write_text_atomic(
            self.source_path(name),
            json.dumps(document, ensure_ascii=False, sort_keys=True),
        )
        return document

    def load_source(self, name: str) -> dict[str, Any]:
        try:
            document = json.loads(self.source_path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return document if isinstance(document, dict) else {}

    def mark_uploaded(self, name: str, remote: str) -> None:
        document = self.load_source(name)
        document.update(
            {
                "uploaded": True,
                "remote": remote,
                "uploaded_at": datetime.now(UTC).isoformat(),
            }
        )
        self.save_source(name, document)

    def pending(self) -> PendingArtifact | None:
        """Newest unfinished artifact, including its local bytes when present."""
        states = sorted(
            (
                path
                for path in self.spec.directory.glob(f"*{self.spec.suffix}.source.json")
                if self.owns(path.name[: -len(".source.json")])
            ),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for state in states:
            name = state.name[: -len(".source.json")]
            source = self.load_source(name)
            if source.get("uploaded") is True:
                continue
            local = self.local_path(name)
            body = None
            if local.is_file():
                candidate = local.read_bytes()
                recorded = backup_lib.read_checksum(self.spec.directory, name)
                if recorded == hashlib.sha256(candidate).hexdigest():
                    body = candidate
            return PendingArtifact(
                name=name,
                source=source,
                local=local if body is not None else None,
                body=body,
            )
        return None

    def write_local(self, name: str, body: bytes) -> Path:
        local = self.local_path(name)
        write_bytes_atomic(local, body)
        digest = hashlib.sha256(body).hexdigest()
        checksum = self.checksum_path(name)
        write_text_atomic(checksum, f"{digest}  {name}\n")
        os.chmod(checksum, 0o600)
        return local

    def publish(
        self,
        name: str,
        body: bytes,
        *,
        source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store locally, upload when configured, mark the source, then prune."""
        self.preflight()
        if not self.owns(name):
            raise backup_lib.BackupError("backup artifact name is not owned by this kind")
        local = self.write_local(name, body)
        document = dict(source) if source is not None else self.load_source(name)
        document.update({"uploaded": False, "bytes": len(body), "name": name})
        self.save_source(name, document)
        remote = ""
        if self.settings.target:
            try:
                remote = backup_lib.upload(
                    self.settings,
                    name,
                    body,
                    state_path=self.upload_state_path(name),
                )
            except backup_lib.BackupError as exc:
                raise backup_lib.BackupError(str(exc), local=str(local)) from exc
        self.mark_uploaded(name, remote)
        self.prune()
        return {
            "target": self.settings.target or "local",
            "name": name,
            "bytes": len(body),
            "local": str(local),
            "remote": remote,
        }

    def prune(self) -> None:
        backup_lib.prune_local(
            self.spec.directory,
            self.spec.keep,
            kind=self.spec.kind,
            suffix=self.spec.suffix,
        )
        if self.settings.target:
            try:
                backup_lib.prune_remote(
                    self.settings,
                    self.spec.keep,
                    kind=self.spec.kind,
                    suffix=self.spec.suffix,
                )
            except backup_lib.BackupError as exc:
                # Retention must not turn an otherwise successful backup into a failure.
                logger.warning("remote backup prune failed kind=%s: %s", self.spec.kind, exc)

    def list_local(self) -> list[str]:
        if not self.spec.directory.is_dir():
            return []
        return sorted(
            path.name
            for path in self.spec.directory.glob(f"*{self.spec.suffix}")
            if self.owns(path.name)
        )

    def list_remote(self) -> list[str]:
        if not self.settings.target:
            return []
        return sorted(
            backup_lib.list_remote_archives(
                self.settings,
                kind=self.spec.kind,
                suffix=self.spec.suffix,
            )
        )

    def download(self, name: str, destination: Path) -> Path:
        if not self.owns(name):
            raise backup_lib.BackupError("backup artifact name is not owned by this kind")
        if destination.is_file():
            return destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        backup_lib.download(self.settings, name, destination)
        return destination
