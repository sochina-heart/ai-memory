"""Qdrant collection snapshots as compressed, encrypted backup artifacts.

The Qdrant HTTP API is used directly instead of the shared client so snapshot
creation and download can use a long timeout without changing normal query
timeouts. Only snapshots created by this module are ever deleted; manual
snapshots stay untouched.
"""

from __future__ import annotations

import http.client
import json
import logging
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import backup as backup_lib
from app.backup_artifacts import (
    ArtifactStore,
    gunzip_file,
    gzip_file,
    open_backup_file,
    write_text_atomic,
)

logger = logging.getLogger("ai-memory-mcp")

_SNAPSHOT_SUFFIX = ".snapshot"
ARTIFACT_SUFFIX = ".snapshot.gz"
_CLEANUP_FILE = "cleanup.json"


@dataclass(frozen=True)
class QdrantBackupConfig:
    base_url: str
    api_key: str
    collection: str
    verify: bool | ssl.SSLContext = True
    create_timeout: float = 900.0
    transfer_timeout: float = 900.0


@dataclass(frozen=True)
class SnapshotInfo:
    name: str
    size: int = 0
    checksum: str = ""


class QdrantSnapshotClient:
    """Small Qdrant snapshot client with explicit, long-running timeouts."""

    def __init__(self, config: QdrantBackupConfig) -> None:
        parts = urllib.parse.urlsplit(config.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise backup_lib.BackupError("qdrant backup URL must use http or https")
        if parts.username or parts.password:
            raise backup_lib.BackupError("qdrant backup URL must not contain credentials")
        self.config = config

    def _url(self, path: str) -> str:
        return self.config.base_url.rstrip("/") + path

    def _context(self) -> ssl.SSLContext | None:
        if self.config.verify is True:
            return None
        if self.config.verify is False:
            return ssl._create_unverified_context()
        return self.config.verify

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        body: bytes | None = None,
    ) -> Any:
        headers = {"api-key": self.config.api_key} if self.config.api_key else {}
        if body is not None:
            headers["content-type"] = "application/json"
        request = urllib.request.Request(self._url(path), data=body, headers=headers, method=method)
        try:
            # The scheme and host were validated in __init__; no caller-controlled
            # URL can reach file:// or another scheme here.
            # nosemgrep: ai-memory-ssrf-urlopen
            return urllib.request.urlopen(
                request, timeout=timeout, context=self._context()
            )
        except urllib.error.HTTPError as exc:
            raise backup_lib.BackupError(
                f"qdrant snapshot request failed (HTTP {exc.code})"
            ) from exc
        except (OSError, TimeoutError) as exc:
            raise backup_lib.BackupError("qdrant snapshot request failed") from exc

    @staticmethod
    def _name(value: Any) -> str:
        name = Path(str(value or "")).name
        if name != str(value or "") or not name.endswith(_SNAPSHOT_SUFFIX):
            raise backup_lib.BackupError("qdrant returned an invalid snapshot name")
        return name

    def create(self) -> SnapshotInfo:
        path = (
            f"/collections/{urllib.parse.quote(self.config.collection, safe='')}"
            "/snapshots?wait=true"
        )
        with self._request("POST", path, timeout=self.config.create_timeout, body=b"") as response:
            document = json.loads(response.read())
        result = document.get("result") if isinstance(document, dict) else None
        if not isinstance(result, dict):
            raise backup_lib.BackupError("qdrant snapshot response has no result")
        return SnapshotInfo(
            name=self._name(result.get("name")),
            size=int(result.get("size") or 0),
            checksum=str(result.get("checksum") or ""),
        )

    def list(self) -> list[str]:
        path = f"/collections/{urllib.parse.quote(self.config.collection, safe='')}/snapshots"
        with self._request("GET", path, timeout=self.config.transfer_timeout) as response:
            document = json.loads(response.read())
        result = document.get("result") if isinstance(document, dict) else None
        if not isinstance(result, list):
            raise backup_lib.BackupError("qdrant snapshot list has no result")
        return [self._name(item.get("name")) for item in result if isinstance(item, dict)]

    def download(self, name: str, destination: Path) -> int:
        snapshot = self._name(name)
        path = (
            f"/collections/{urllib.parse.quote(self.config.collection, safe='')}"
            f"/snapshots/{urllib.parse.quote(snapshot, safe='')}"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.tmp")
        size = 0
        with self._request("GET", path, timeout=self.config.transfer_timeout) as response:
            with temporary.open("wb") as writer:
                while chunk := response.read(1024 * 1024):
                    writer.write(chunk)
                    size += len(chunk)
        temporary.replace(destination)
        return size

    def upload(self, snapshot_path: Path, *, priority: str = "snapshot") -> None:
        """Stream one local snapshot into Qdrant without loading it in memory."""
        snapshot = self._name(snapshot_path.name)
        parts = urllib.parse.urlsplit(self.config.base_url)
        connection: http.client.HTTPConnection
        if parts.scheme == "https":
            connection = http.client.HTTPSConnection(
                parts.hostname or "",
                parts.port or 443,
                timeout=self.config.transfer_timeout,
                context=self._context(),
            )
        else:
            connection = http.client.HTTPConnection(
                parts.hostname or "",
                parts.port or 80,
                timeout=self.config.transfer_timeout,
            )
        boundary = f"ai-memory-{snapshot_path.stat().st_size:x}"
        preamble = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="snapshot"; filename="{snapshot}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        epilogue = f"\r\n--{boundary}--\r\n".encode()
        path = (
            f"/collections/{urllib.parse.quote(self.config.collection, safe='')}"
            f"/snapshots/upload?priority={urllib.parse.quote(priority, safe='')}"
        )
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(preamble) + snapshot_path.stat().st_size + len(epilogue)),
        }
        if self.config.api_key:
            headers["api-key"] = self.config.api_key
        try:
            connection.putrequest("POST", path)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders()
            connection.send(preamble)
            with snapshot_path.open("rb") as reader:
                while chunk := reader.read(1024 * 1024):
                    connection.send(chunk)
            connection.send(epilogue)
            response = connection.getresponse()
            payload = response.read()
            if response.status >= 300:
                raise backup_lib.BackupError(
                    f"qdrant snapshot upload failed (HTTP {response.status})"
                )
        except backup_lib.BackupError:
            raise
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            raise backup_lib.BackupError("qdrant snapshot upload failed") from exc
        finally:
            connection.close()
        try:
            document = json.loads(payload)
        except ValueError:
            return
        if isinstance(document, dict) and document.get("status") not in {None, "ok"}:
            raise backup_lib.BackupError("qdrant snapshot upload failed")

    def delete(self, name: str) -> None:
        snapshot = self._name(name)
        path = (
            f"/collections/{urllib.parse.quote(self.config.collection, safe='')}"
            f"/snapshots/{urllib.parse.quote(snapshot, safe='')}"
        )
        try:
            with self._request("DELETE", path, timeout=self.config.transfer_timeout):
                return
        except backup_lib.BackupError as exc:
            if "HTTP 404" not in str(exc):
                raise


def _cleanup_path(store: ArtifactStore) -> Path:
    return store.spec.directory / _CLEANUP_FILE


def _load_cleanup(store: ArtifactStore) -> list[str]:
    try:
        document = json.loads(_cleanup_path(store).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = document.get("snapshots") if isinstance(document, dict) else None
    if not isinstance(names, list):
        return []
    return [str(name) for name in names if str(name).endswith(_SNAPSHOT_SUFFIX)]


def _save_cleanup(store: ArtifactStore, names: list[str]) -> None:
    write_text_atomic(
        _cleanup_path(store),
        json.dumps({"version": 1, "snapshots": sorted(set(names))}, ensure_ascii=False),
    )


def _delete_tracked(client: QdrantSnapshotClient, store: ArtifactStore, extra: str = "") -> None:
    """Delete only snapshots this module created; never touch manual snapshots."""
    pending = set(_load_cleanup(store))
    if extra:
        pending.add(extra)
    remaining: list[str] = []
    for name in sorted(pending):
        try:
            client.delete(name)
        except backup_lib.BackupError as exc:
            logger.warning("qdrant snapshot cleanup deferred name=%s: %s", name, exc)
            remaining.append(name)
    _save_cleanup(store, remaining)


def _new_source(snapshot: SnapshotInfo) -> dict[str, Any]:
    return {
        "kind": "qdrant",
        "snapshot": snapshot.name,
        "snapshot_bytes": snapshot.size,
        "snapshot_checksum": snapshot.checksum,
        "created_at": datetime.now(UTC).isoformat(),
    }


def restore_snapshot_backup(
    settings: backup_lib.BackupSettings,
    config: QdrantBackupConfig,
    store: ArtifactStore,
    *,
    name: str = "",
    confirm: bool = False,
    artifact: Path | None = None,
) -> dict[str, Any]:
    """Restore one verified artifact; confirm=False only returns the plan."""
    selected = name or store.newest()
    if not store.owns(selected):
        raise backup_lib.BackupError("qdrant backup artifact name is not owned by this kind")
    plan = {
        "ok": True,
        "dry_run": not confirm,
        "kind": "qdrant",
        "name": selected,
        "collection": config.collection,
        "target": config.base_url,
        "rollback": "create one server-side Qdrant snapshot before upload",
    }
    if not confirm:
        return plan
    client = QdrantSnapshotClient(config)
    with tempfile.TemporaryDirectory(prefix="ai-memory-qdrant-restore-") as temporary:
        root = Path(temporary)
        artifact = artifact or store.download(selected, root / selected)
        compressed = root / "collection.snapshot.gz"
        open_backup_file(artifact, compressed, settings.key)
        snapshot = root / "collection.snapshot"
        gunzip_file(compressed, snapshot)
        rollback = client.create()
        try:
            client.upload(snapshot)
        except backup_lib.BackupError as exc:
            raise backup_lib.BackupError(
                f"{exc}; rollback snapshot is {rollback.name}"
            ) from exc
    plan.update({"dry_run": False, "rollback_snapshot": rollback.name})
    return plan


def run_snapshot_backup(
    settings: backup_lib.BackupSettings,
    config: QdrantBackupConfig,
    store: ArtifactStore,
) -> dict[str, Any]:
    """Create or resume one compressed Qdrant snapshot artifact."""
    store.preflight()
    client = QdrantSnapshotClient(config)
    _delete_tracked(client, store)
    pending = store.pending()
    name = ""
    source: dict[str, Any] = {}
    body: bytes | None = None
    snapshot = ""
    if pending is not None:
        name = pending.name
        source = dict(pending.source)
        snapshot = str(source.get("snapshot") or "")
        body = pending.body
        if body is None:
            if snapshot and snapshot in client.list():
                logger.info("qdrant backup resumes snapshot=%s", snapshot)
            else:
                store.save_source(name, {**source, "uploaded": True, "abandoned": True})
                name = ""
                source = {}
                snapshot = ""
    if not name:
        created = client.create()
        snapshot = created.name
        name = store.name(datetime.now(UTC))
        source = _new_source(created)
        store.save_source(name, source)
    if body is None:
        with tempfile.TemporaryDirectory(prefix="ai-memory-qdrant-") as temporary:
            raw = Path(temporary) / "collection.snapshot"
            compressed = Path(temporary) / "collection.snapshot.gz"
            raw_bytes = client.download(snapshot, raw)
            compressed_bytes = gzip_file(raw, compressed)
            body = compressed.read_bytes()
        source.update({"raw_bytes": raw_bytes, "compressed_bytes": compressed_bytes})
    sealed = backup_lib.seal_archive(body, settings.key)
    result = store.publish(name, sealed, source=source)
    _delete_tracked(client, store, snapshot)
    result.update(
        {
            "snapshot": snapshot,
            "raw_bytes": int(source.get("raw_bytes") or 0),
            "compressed_bytes": int(source.get("compressed_bytes") or 0),
        }
    )
    return result
