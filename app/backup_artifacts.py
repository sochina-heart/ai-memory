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
import shutil
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib

logger = logging.getLogger("ai-memory-mcp")

_STREAM_MAGIC = b"MEM0ART1"
_STREAM_HEADER = struct.Struct(">I")
_STREAM_FRAME = struct.Struct(">12sBI")
_STREAM_CHUNK_BYTES = 8 * 1024 * 1024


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


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        while chunk := reader.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _frame_aad(index: int, final: bool) -> bytes:
    return _STREAM_MAGIC + index.to_bytes(8, "big") + bytes((1 if final else 0,))


def seal_file(
    source: Path,
    destination: Path,
    secret: str,
    *,
    chunk_bytes: int = _STREAM_CHUNK_BYTES,
) -> int:
    """Encrypt one large file as independently authenticated chunks.

    Every frame binds its chunk index and a final marker through AEAD additional
    data, so reordering, truncation, and cross-file substitution fail closed.
    An empty secret copies the file unchanged for local-only backups.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    if not secret:
        with source.open("rb") as reader, temporary.open("wb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
        os.replace(temporary, destination)
        return destination.stat().st_size

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    cipher = AESGCM(backup_lib.encryption_key(secret))
    step = max(1, chunk_bytes)
    index = 0
    with source.open("rb") as reader, temporary.open("wb") as writer:
        writer.write(_STREAM_MAGIC + _STREAM_HEADER.pack(step))
        while chunk := reader.read(step):
            nonce = os.urandom(12)
            sealed = cipher.encrypt(nonce, chunk, _frame_aad(index, False))
            writer.write(_STREAM_FRAME.pack(nonce, 0, len(sealed)) + sealed)
            index += 1
        nonce = os.urandom(12)
        sealed = cipher.encrypt(nonce, b"", _frame_aad(index, True))
        writer.write(_STREAM_FRAME.pack(nonce, 1, len(sealed)) + sealed)
    os.replace(temporary, destination)
    return destination.stat().st_size


def open_sealed_file(source: Path, destination: Path, secret: str) -> int:
    """Decrypt one streaming backup file and return the plaintext byte count."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    with source.open("rb") as reader:
        if reader.read(len(_STREAM_MAGIC)) != _STREAM_MAGIC:
            if not secret:
                reader.seek(0)
                with temporary.open("wb") as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
                os.replace(temporary, destination)
                return destination.stat().st_size
            raise backup_lib.BackupError("backup file is not a streaming backup")
        if not secret:
            raise backup_lib.BackupError("backup is encrypted; set AI_MEMORY_BACKUP_KEY")
        header = reader.read(_STREAM_HEADER.size)
        if len(header) != _STREAM_HEADER.size:
            raise backup_lib.BackupError("backup file is truncated")
        (step,) = _STREAM_HEADER.unpack(header)
        if step <= 0:
            raise backup_lib.BackupError("backup file has an invalid chunk size")

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        cipher = AESGCM(backup_lib.encryption_key(secret))
        index = 0
        written = 0
        with temporary.open("wb") as writer:
            while True:
                frame = reader.read(_STREAM_FRAME.size)
                if len(frame) != _STREAM_FRAME.size:
                    raise backup_lib.BackupError("backup file is truncated")
                nonce, final, length = _STREAM_FRAME.unpack(frame)
                if length > step + 16:
                    raise backup_lib.BackupError("backup frame is too large")
                sealed = reader.read(length)
                if len(sealed) != length:
                    raise backup_lib.BackupError("backup file is truncated")
                try:
                    plain = cipher.decrypt(nonce, sealed, _frame_aad(index, bool(final)))
                except Exception as exc:
                    raise backup_lib.BackupError(
                        "backup key is wrong or the archive is damaged"
                    ) from exc
                if final:
                    if plain or reader.read(1):
                        raise backup_lib.BackupError("backup file has trailing data")
                    break
                writer.write(plain)
                written += len(plain)
                index += 1
    os.replace(temporary, destination)
    return written


def open_backup_file(source: Path, destination: Path, secret: str) -> int:
    """Open either the in-memory archive format or the streaming large-file format."""
    with source.open("rb") as reader:
        magic = reader.read(len(backup_lib.ARCHIVE_MAGIC))
    if magic != backup_lib.ARCHIVE_MAGIC:
        if magic != _STREAM_MAGIC:
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{destination.name}.tmp")
            with source.open("rb") as reader, temporary.open("wb") as writer:
                shutil.copyfileobj(reader, writer, 1024 * 1024)
            os.replace(temporary, destination)
            return destination.stat().st_size
        return open_sealed_file(source, destination, secret)
    body = backup_lib.open_archive(source.read_bytes(), secret)
    write_bytes_atomic(destination, body)
    return len(body)


def gunzip_file(source: Path, destination: Path) -> int:
    """Stream-decompress one gzip file and return the plaintext byte count."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    written = 0
    with gzip.open(source, "rb") as reader, temporary.open("wb") as writer:
        while chunk := reader.read(1024 * 1024):
            writer.write(chunk)
            written += len(chunk)
    os.replace(temporary, destination)
    return written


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

    def pending(self, *, load_body: bool = True) -> PendingArtifact | None:
        """Newest unfinished artifact; large kinds can validate without loading bytes."""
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
            valid = local.is_file() and (
                backup_lib.read_checksum(self.spec.directory, name) == file_sha256(local)
            )
            body = local.read_bytes() if valid and load_body else None
            return PendingArtifact(
                name=name,
                source=source,
                local=local if valid else None,
                body=body,
            )
        return None

    def _upload_checksum(self, name: str) -> str:
        """Publish the checksum beside the artifact so a new host can verify it."""
        body = self.checksum_path(name).read_bytes()
        return backup_lib.upload(self.settings, f"{name}.sha256", body)

    def _write_checksum(self, name: str, digest: str) -> None:
        checksum = self.checksum_path(name)
        write_text_atomic(checksum, f"{digest}  {name}\n")
        os.chmod(checksum, 0o600)

    def write_local(self, name: str, body: bytes) -> Path:
        local = self.local_path(name)
        write_bytes_atomic(local, body)
        self._write_checksum(name, hashlib.sha256(body).hexdigest())
        return local

    def write_local_file(self, name: str, source: Path) -> Path:
        """Seal one source file into this kind's local artifact path."""
        local = self.local_path(name)
        if source.resolve() != local.resolve():
            seal_file(source, local, self.settings.key)
        self._write_checksum(name, file_sha256(local))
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
        if self.settings.target:
            try:
                self._upload_checksum(name)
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

    def publish_file(
        self,
        name: str,
        source_path: Path,
        *,
        source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Seal, store, and upload one large artifact without loading it in memory."""
        self.preflight()
        if not self.owns(name):
            raise backup_lib.BackupError("backup artifact name is not owned by this kind")
        local = self.write_local_file(name, source_path)
        size = local.stat().st_size
        document = dict(source) if source is not None else self.load_source(name)
        document.update({"uploaded": False, "bytes": size, "name": name})
        self.save_source(name, document)
        remote = ""
        if self.settings.target:
            try:
                remote = backup_lib.upload_file(
                    self.settings,
                    name,
                    local,
                    state_path=self.upload_state_path(name),
                )
            except backup_lib.BackupError as exc:
                raise backup_lib.BackupError(str(exc), local=str(local)) from exc
        if self.settings.target:
            try:
                self._upload_checksum(name)
            except backup_lib.BackupError as exc:
                raise backup_lib.BackupError(str(exc), local=str(local)) from exc
        self.mark_uploaded(name, remote)
        self.prune()
        return {
            "target": self.settings.target or "local",
            "name": name,
            "bytes": size,
            "local": str(local),
            "remote": remote,
        }

    def prune(self) -> None:
        backup_lib.prune_local(
            self.spec.directory,
            self.spec.keep,
            prefix=self.settings.prefix,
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
                    companions=(".sha256",),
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

    def available(self) -> list[str]:
        """Union of verified local names and names visible in object storage."""
        return sorted(set(self.list_local()) | set(self.list_remote()))

    def newest(self) -> str:
        names = self.available()
        if not names:
            raise backup_lib.BackupError(f"no {self.spec.kind} backup artifact")
        return max(names)

    def download(self, name: str, destination: Path) -> Path:
        """Download one artifact and verify its local or remote checksum."""
        if not self.owns(name):
            raise backup_lib.BackupError("backup artifact name is not owned by this kind")
        destination.parent.mkdir(parents=True, exist_ok=True)
        checksum = destination.with_name(f"{destination.name}.sha256")
        local = self.local_path(name)
        local_checksum = self.checksum_path(name)
        if not destination.is_file():
            if local.is_file():
                temporary = destination.with_name(f".{destination.name}.tmp")
                shutil.copyfile(local, temporary)
                os.replace(temporary, destination)
            else:
                backup_lib.download(self.settings, name, destination)
        if not checksum.is_file() and local_checksum.is_file():
            write_text_atomic(checksum, local_checksum.read_text(encoding="utf-8"))
        if not checksum.is_file() and self.settings.target:
            backup_lib.download(self.settings, f"{name}.sha256", checksum)
        recorded = backup_lib.read_checksum(destination.parent, destination.name)
        if recorded is None:
            raise backup_lib.BackupError("backup artifact checksum is missing")
        if recorded != file_sha256(destination):
            raise backup_lib.BackupError("backup artifact checksum mismatch")
        return destination
