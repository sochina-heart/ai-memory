"""迁移前备份门禁：完整性、时效、变更时间与各写入脚本的拒绝/dry-run 行为。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import backup as backup_lib
from app import backup_gate

NOW = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
FINISHED = NOW - timedelta(hours=1)
CHANGED = NOW - timedelta(hours=2)
SPEC = {
    "memory": ("", ".tar.gz", "dev-20270101T030000Z.tar.gz"),
    "qdrant": ("qdrant", ".snapshot.gz", "dev-qdrant-20270101T030000Z.snapshot.gz"),
    "state": ("state", ".tar.gz", "dev-state-20270101T030000Z.tar.gz"),
    "graphiti": ("graphiti", ".tar", "dev-graphiti-20270101T030000Z.tar"),
}


def _fixture(
    tmp_path: Path,
    *,
    finished: datetime = FINISHED,
    changed: datetime | None = CHANGED,
    include: tuple[str, ...] = backup_gate.DEFAULT_KINDS,
) -> tuple[Path, Path]:
    history = tmp_path / "history.sqlite"
    root = tmp_path / "backups"
    with sqlite3.connect(history) as connection:
        connection.execute(
            "create table backup_history (id integer primary key, name text, "
            "finished_at text, ok integer)"
        )
        connection.execute("create table memory_audit (at text)")
        if changed is not None:
            connection.execute("insert into memory_audit (at) values (?)", (changed.isoformat(),))
        for kind in include:
            name = SPEC[kind][2]
            connection.execute(
                "insert into backup_history (name, finished_at, ok) values (?, ?, 1)",
                (name, finished.isoformat()),
            )
    for kind in include:
        subdir, _suffix, name = SPEC[kind]
        directory = root / subdir
        directory.mkdir(parents=True, exist_ok=True)
        body = f"dev {kind} backup".encode()
        (directory / name).write_bytes(body)
        backup_lib.write_checksum(directory, name, body)
    return history, root


def test_gate_accepts_four_fresh_verified_backups(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path)

    result = backup_gate.check(history, root, prefix="dev", now=NOW)

    assert result["ok"] is True
    assert result["checked_at"] == NOW.isoformat()
    assert result["newest_change"] == CHANGED.isoformat()
    assert set(result["backups"]) == set(backup_gate.DEFAULT_KINDS)
    assert result["backups"]["qdrant"]["name"] == SPEC["qdrant"][2]
    assert backup_gate.require(history, root, prefix="dev")["ok"] is True
    assert (
        backup_gate.main(
            ["--history-db", str(history), "--backup-dir", str(root), "--prefix", "dev"]
        )
        == 0
    )


def test_gate_reports_missing_history_and_missing_records(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path, include=("memory", "qdrant"))
    with pytest.raises(backup_gate.BackupGateError, match="找不到备份历史库"):
        backup_gate.check(tmp_path / "absent.sqlite", root, prefix="dev", now=NOW)

    with pytest.raises(backup_gate.BackupGateError) as raised:
        backup_gate.check(history, root, prefix="dev", now=NOW)
    message = str(raised.value)
    assert "state：没有成功备份记录" in message
    assert "graphiti：没有成功备份记录" in message
    assert "memory：" not in message
    assert (
        backup_gate.main(
            ["--history-db", str(history), "--backup-dir", str(root), "--prefix", "dev"]
        )
        == 1
    )


def test_gate_rejects_stale_backup_older_than_24_hours(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path, finished=NOW - timedelta(hours=25))

    with pytest.raises(backup_gate.BackupGateError) as raised:
        backup_gate.check(history, root, prefix="dev", now=NOW)

    assert str(raised.value).count("最近备份已超过") == 4


def test_gate_rejects_backup_earlier_than_latest_audit(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path, changed=NOW - timedelta(minutes=30))

    with pytest.raises(backup_gate.BackupGateError) as raised:
        backup_gate.check(history, root, prefix="dev", now=NOW)

    assert str(raised.value).count("备份早于最近一次数据变更") == 4


def test_gate_rejects_missing_artifact_and_missing_or_wrong_checksum(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path)
    qdrant_dir = root / "qdrant"
    qdrant_name = SPEC["qdrant"][2]
    (qdrant_dir / qdrant_name).unlink()

    with pytest.raises(backup_gate.BackupGateError, match="qdrant：本地备份产物不存在"):
        backup_gate.check(history, root, prefix="dev", now=NOW)
    (qdrant_dir / qdrant_name).write_bytes(b"dev qdrant backup")

    (qdrant_dir / f"{qdrant_name}.sha256").unlink()
    with pytest.raises(backup_gate.BackupGateError, match="qdrant：缺少 SHA-256 校验文件"):
        backup_gate.check(history, root, prefix="dev", now=NOW)

    backup_lib.write_checksum(qdrant_dir, qdrant_name, b"wrong content")
    with pytest.raises(backup_gate.BackupGateError, match="qdrant：SHA-256 校验不一致"):
        backup_gate.check(history, root, prefix="dev", now=NOW)


def test_gate_supports_changed_after_override_custom_kinds_and_unknown_kind(tmp_path: Path) -> None:
    history, root = _fixture(tmp_path)

    passed = backup_gate.check(
        history,
        root,
        prefix="dev",
        now=NOW,
        kinds=("state",),
        changed_after=NOW - timedelta(minutes=90),
    )
    assert list(passed["backups"]) == ["state"]
    assert passed["newest_change"] == (NOW - timedelta(minutes=90)).isoformat()

    with pytest.raises(backup_gate.BackupGateError, match="备份早于最近一次数据变更"):
        backup_gate.check(history, root, prefix="dev", now=NOW, kinds=("state",), changed_after=NOW)

    with pytest.raises(backup_gate.BackupGateError, match="未知备份类型：unknown"):
        backup_gate.check(history, root, prefix="dev", now=NOW, kinds=("unknown",))


def _load_script(name: str, module_name: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    path = Path(__file__).resolve().parent.parent / "scripts" / name
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        backup_gate,
        "require",
        lambda *a, **kw: (_ for _ in ()).throw(
            backup_gate.BackupGateError("迁移前备份门禁未通过：dev：没有成功备份记录")
        ),
    )
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(rt, "_open_qdrant", lambda: None)
    return module


def test_purge_script_gate_and_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _load_script("purge_test_data.py", "gate_purge", monkeypatch)
    db = tmp_path / "dev.sqlite"
    with sqlite3.connect(db) as connection:
        connection.execute("create table memories (id text)")
    writes: list[str] = []
    monkeypatch.setattr(script, "_apply_sqlite", lambda *a, **kw: writes.append("sqlite") or 1)
    monkeypatch.setattr(script, "_qdrant_delete", lambda *a, **kw: writes.append("qdrant") or 0)

    assert script.main(["--db", str(db)]) == 0
    assert writes == []
    assert script.main(["--db", str(db), "--apply"]) == 2
    assert writes == []


def test_triage_script_gate_and_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _load_script("triage_review_queue.py", "gate_triage", monkeypatch)
    calls: list[bool] = []
    monkeypatch.setattr(script.job, "pending_rows", lambda *a, **kw: [{"memory_id": "m1"}])
    monkeypatch.setattr(
        script.job,
        "run",
        lambda **kw: calls.append(kw["dry_run"]) or {"pending": 1, "counts": {}, "report": ""},
    )

    assert script.main(["--out", str(tmp_path / "triage")]) == 0
    assert calls == [True]
    assert script.main(["--apply", "accept", "--out", str(tmp_path / "triage")]) == 2
    assert calls == [True]


def test_conflict_batch_script_gate_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load_script("conflict-batch.py", "gate_conflict", monkeypatch)
    confirms: list[bool] = []
    monkeypatch.setattr(
        script.conflict_review,
        "decide_many",
        lambda *a, **kw: confirms.append(bool(kw.get("confirm"))) or {"ok": True},
    )
    out = tmp_path / "dev-conflict.json"

    assert script.main(["--ids", "s1", "--decision", "accepted", "--out", str(out)]) == 0
    assert confirms == [False]
    assert (
        script.main(
            ["--ids", "s1", "--decision", "accepted", "--apply", "--confirm", "--out", str(out)]
        )
        == 1
    )
    assert confirms == [False]
    assert json.loads(out.read_text(encoding="utf-8")) == {"ok": True}


def test_scope_govern_script_gate_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load_script("scope-govern.py", "gate_scope", monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(
        script.scope_govern, "inventory", lambda *a, **kw: calls.append("inventory") or {"ok": True}
    )
    monkeypatch.setattr(
        script.scope_govern, "apply", lambda *a, **kw: calls.append("apply") or {"ok": True}
    )
    monkeypatch.setattr(
        script.scope_govern, "rollback", lambda *a, **kw: calls.append("rollback") or {"ok": True}
    )
    mapping = tmp_path / "dev-map.json"
    mapping.write_text("{}", encoding="utf-8")
    manifest = tmp_path / "dev-manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    out = tmp_path / "dev-scope.json"

    assert script.main(["--sources", "dev", "--out", str(out)]) == 0
    assert calls == ["inventory"]
    assert (
        script.main(
            [
                "--sources",
                "dev",
                "--map-file",
                str(mapping),
                "--apply",
                "--confirm",
                "--out",
                str(out),
            ]
        )
        == 1
    )
    assert script.main(["--rollback", str(manifest), "--confirm", "--out", str(out)]) == 1
    assert script.main(["--rollback", str(manifest), "--out", str(out)]) == 0
    assert calls == ["inventory", "rollback"]


def test_dedupe_backfill_script_gate_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load_script("dedupe_backfill.py", "gate_dedupe", monkeypatch)
    writes: list[bool] = []
    monkeypatch.setattr(
        script.job,
        "run",
        lambda **kw: (
            writes.append(kw["write_rows"])
            or {"ok": True, "examined": 0, "failures": 0, "pairs": 0, "stored": 0, "report": ""}
        ),
    )
    out = str(tmp_path / "dev-dedupe")

    assert script.main(["--out", out]) == 0
    assert writes == [False]
    assert script.main(["--write", "--out", out]) == 2
    assert script.main(["--merge", "1", "--out", out]) == 2
    assert writes == [False]
