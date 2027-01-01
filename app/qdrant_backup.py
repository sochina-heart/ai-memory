"""Qdrant collection snapshots as compressed, encrypted backup artifacts.

The Qdrant HTTP API is used directly instead of the shared client so snapshot
creation and download can use a long timeout without changing normal query
timeouts. Only snapshots created by this module are ever deleted; manual
snapshots stay untouched.
"""

from __future__ import annotations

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
from app.backup_artifacts import ArtifactStore, gzip_file, write_text_atomic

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
