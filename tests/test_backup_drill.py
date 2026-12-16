"""备份校验和、目录裁剪、校验工具与不写回的恢复演练。"""

from __future__ import annotations

import io
import json
import os
import stat
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_mcp
from app import ai_memory_runtime as rt
from app import backup as backup_lib
from tests.fakes import World, _patch_hub


def _use_backup_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(rt.BACKUP, directory=str(tmp_path), target="", key="", prefix="ai-memory"),
    )


def _archive(memories: list[dict[str, Any]]) -> bytes:
    return backup_lib.build_archive(
        memories, None, created_at="2026-12-16T00:00:00+00:00"
    )


def _place(
    tmp_path: Path,
    name: str,
    body: bytes,
    *,
    sidecar: bool = True,
    sidecar_text: str | None = None,
) -> Path:
    path = tmp_path / name
    path.write_bytes(body)
    if sidecar_text is not None:
        (tmp_path / f"{name}.sha256").write_text(sidecar_text, encoding="utf-8")
    elif sidecar:
        backup_lib.write_checksum(tmp_path, name, body)
    return path


def _tar_without_memories() -> bytes:
    buffer = io.BytesIO()
    payload = b"{}"
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("other.json")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_backup_writes_sidecar_and_archive_bytes_do_not_embed_digest(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333")
    _use_backup_dir(monkeypatch, tmp_path)
    _patch_hub(monkeypatch, "BACKUP_STATE", tmp_path / "backup-state.json")
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")

    result = ai_memory_mcp.memory_backup()

    assert result["ok"] is True
    archive = tmp_path / result["name"]
    assert archive.is_file()
    sidecar = tmp_path / f"{archive.name}.sha256"
    assert sidecar.is_file()
    body = archive.read_bytes()
    digest = backup_lib._sha256_hex(body)
    assert backup_lib.read_checksum(tmp_path, archive.name) == digest
    assert archive.name in sidecar.read_text(encoding="utf-8")
    assert digest.encode() not in body
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_prune_local_removes_the_sidecar_with_the_archive(tmp_path: Path) -> None:
    for index in range(4):
        archive = tmp_path / f"ai-memory-{index}.tar.gz"
        archive.write_bytes(b"x")
        sidecar = tmp_path / f"{archive.name}.sha256"
        sidecar.write_text(f"abcd  {archive.name}\n", encoding="utf-8")
        stamp = 1000 + index
        os.utime(archive, (stamp, stamp))

    backup_lib.prune_local(tmp_path, 2)

    assert sorted(path.name for path in tmp_path.glob("*.tar.gz")) == [
        "ai-memory-2.tar.gz",
        "ai-memory-3.tar.gz",
    ]
    assert sorted(path.name for path in tmp_path.glob("*.sha256")) == [
        "ai-memory-2.tar.gz.sha256",
        "ai-memory-3.tar.gz.sha256",
    ]


def test_verify_accepts_matching_checksum_and_parseable_memories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)
    name = "ai-memory-20261216T000000Z.tar.gz"
    _place(tmp_path, name, _archive([{"id": "m1", "payload": {"data": "note"}}]))

    result = ai_memory_mcp.memory_backup_verify(name)

    assert result["ok"] is True
    assert result["checksum"] == "match"
    assert result["count"] == 1
    assert result["name"] == name
    assert "memories.json" in result["members"]


def test_verify_rejects_missing_file_and_mismatched_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)
    missing = ai_memory_mcp.memory_backup_verify("ai-memory-20260101T000000Z.tar.gz")
    assert missing["ok"] is False
    assert "missing" in missing["error"]

    name = "ai-memory-20261216T000000Z.tar.gz"
    body = _archive([{"id": "m1", "payload": {"data": "note"}}])
    _place(tmp_path, name, body, sidecar_text="0" * 64 + f"  {name}\n")

    mismatch = ai_memory_mcp.memory_backup_verify(name)

    assert mismatch["ok"] is False
    assert mismatch["checksum"] == "mismatch"
    assert mismatch["error"] == "checksum mismatch"


def test_verify_rejects_broken_gzip_and_archive_without_memories_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)
    broken_name = "ai-memory-20261216T000001Z.tar.gz"
    _place(tmp_path, broken_name, b"not a gzip")

    broken = ai_memory_mcp.memory_backup_verify(broken_name)

    assert broken["ok"] is False

    no_memories_name = "ai-memory-20261216T000002Z.tar.gz"
    _place(tmp_path, no_memories_name, _tar_without_memories())

    no_memories = ai_memory_mcp.memory_backup_verify(no_memories_name)

    assert no_memories["ok"] is False
    assert no_memories["error"] == "archive is missing memories.json"


def test_verify_without_sidecar_reports_missing_even_when_archive_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)
    name = "ai-memory-20261216T000000Z.tar.gz"
    _place(
        tmp_path,
        name,
        _archive([{"id": "m1", "payload": {"data": "note"}}]),
        sidecar=False,
    )

    result = ai_memory_mcp.memory_backup_verify(name)

    assert result["checksum"] == "missing"
    assert result["ok"] is False
    assert result["error"] == "checksum file is missing"
    assert result["count"] == 1


def test_drill_reports_missing_conflicts_and_unchanged_without_writing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)
    world.add("same", "same text")
    world.add("conflict", "different text")
    name = "ai-memory-20261216T000000Z.tar.gz"
    _place(
        tmp_path,
        name,
        _archive(
            [
                {"id": "same", "payload": {"data": "same text"}},
                {"id": "conflict", "payload": {"data": "archive text"}},
                {"id": "missing", "payload": {"data": "archive only"}},
            ]
        ),
    )

    result = ai_memory_mcp.memory_backup_drill(name)

    assert result["ok"] is True
    assert result["wrote"] is False
    assert result["missing"] == ["missing"]
    assert result["missing_count"] == 1
    assert result["conflicts"] == ["conflict"]
    assert result["conflict_count"] == 1
    assert result["unchanged"] == 1
    assert result["archive_count"] == 3
    assert world.qdrant.upserts == 0
    assert world.points["conflict"]["data"] == "different text"
    assert "missing" not in world.points
    encoded = json.dumps(result, ensure_ascii=False)
    for text in ("same text", "different text", "archive text", "archive only"):
        assert text not in encoded


@pytest.mark.parametrize(
    "name",
    [
        "",
        "other-20261216T000000Z.tar.gz",
        "nested/ai-memory-20261216T000000Z.tar.gz",
        "../ai-memory-20261216T000000Z.tar.gz",
    ],
)
def test_verify_and_drill_reject_foreign_or_nested_archive_names(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _use_backup_dir(monkeypatch, tmp_path)

    verify = ai_memory_mcp.memory_backup_verify(name)
    drill = ai_memory_mcp.memory_backup_drill(name)

    assert verify["ok"] is False
    assert verify["error"]
    assert drill["ok"] is False
    assert drill["error"]
