"""VPS 上的 Graphiti 图库备份脚本：临时目录 + 假命令，不连真 Neo4j。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup-graphiti.sh"

_FAKE_ID = """#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then echo 0; exit 0; fi
exec /usr/bin/id "$@"
"""

_FAKE_SS = """#!/usr/bin/env bash
while IFS= read -r port; do
  [[ -n "$port" ]] && echo "LISTEN 0 128 0.0.0.0:${port} 0.0.0.0:*"
done < "$FAKE_SS_PORTS"
"""

_FAKE_RSYNC = """#!/usr/bin/env bash
excludes=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --exclude) excludes+=("$2"); shift 2 ;;
    --exclude=*) excludes+=("${1#--exclude=}"); shift ;;
    -*) shift ;;
    *) break ;;
  esac
done
src="$1"
dst="$2"
mkdir -p "$dst"
for item in "$src"/* "$src"/.[!.]*; do
  [[ -e "$item" ]] || continue
  name="$(basename "$item")"
  skip=0
  for ex in "${excludes[@]}"; do
    [[ "$name" == "$ex" ]] && skip=1 && break
  done
  (( skip )) && continue
  cp -a "$item" "$dst/"
done
"""

_FAKE_ADMIN = """#!/usr/bin/env bash
echo "$@" >> "$FAKE_ADMIN_LOG"
dest=""
for arg in "$@"; do
  case "$arg" in
    --to-path=*) dest="${arg#--to-path=}" ;;
  esac
done
if [[ "$1 $2" == "database dump" && -n "$dest" ]]; then
  mkdir -p "$dest"
  printf 'fake-neo4j-dump\\n' > "$dest/neo4j.dump"
fi
"""

_FAKE_NEO4J = """#!/usr/bin/env bash
echo "$@" >> "$FAKE_NEO4J_LOG"
port="${GRAPHITI_DRILL_BOLT_PORT:-17688}"
case "${1:-}" in
  start) echo "$port" >> "$FAKE_SS_PORTS" ;;
  stop)
    tmp="$(mktemp)"
    grep -vx "$port" "$FAKE_SS_PORTS" > "$tmp" || true
    mv "$tmp" "$FAKE_SS_PORTS"
    ;;
esac
"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _write_ports(env: dict[str, str], *ports: str) -> None:
    Path(env["FAKE_SS_PORTS"]).write_text(
        "".join(f"{port}\n" for port in ports), encoding="utf-8"
    )


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _make_archive(backups: Path, stamp: str, body: str = "fake-neo4j-dump\n") -> Path:
    dest = backups / stamp
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "neo4j.dump").write_text(body, encoding="utf-8")
    (dest / "MANIFEST").write_text(
        f"stamp={stamp}\ndump={dest / 'neo4j.dump'}\n", encoding="utf-8"
    )
    return dest / "neo4j.dump"


@pytest.fixture()
def graphiti_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    root = tmp_path / "vps"
    live = root / "live"
    for folder in ("bin", "conf", "data/databases/neo4j"):
        (live / folder).mkdir(parents=True, exist_ok=True)
    (live / "conf" / "neo4j.conf").write_text("server.bolt.listen_address=:7688\n")
    (live / "data" / "store_lock").write_text("live lock\n")
    (live / "data" / "databases" / "neo4j" / "neostore").write_text("live store\n")

    fake_bin = root / "fake-bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "id", _FAKE_ID)
    _write_executable(fake_bin / "ss", _FAKE_SS)
    _write_executable(fake_bin / "rsync", _FAKE_RSYNC)
    _write_executable(live / "bin" / "neo4j-admin", _FAKE_ADMIN)
    _write_executable(live / "bin" / "neo4j", _FAKE_NEO4J)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "GRAPHITI_HOME": str(live),
        "GRAPHITI_DATA": str(live / "data"),
        "GRAPHITI_BACKUP_ROOT": str(root / "backups"),
        "GRAPHITI_BACKUP_WORK": str(root / "work"),
        "GRAPHITI_DRILL_HOME": str(root / "drill"),
        "GRAPHITI_BACKUP_KEEP": "7",
        "GRAPHITI_BACKUP_MAX_BYTES": str(8 * 1024**3),
        "GRAPHITI_DRILL_BOLT_PORT": "17688",
        "GRAPHITI_DRILL_HTTP_PORT": "17475",
        "FAKE_SS_PORTS": str(root / "ports.txt"),
        "FAKE_ADMIN_LOG": str(root / "admin.log"),
        "FAKE_NEO4J_LOG": str(root / "neo4j.log"),
        "NEO4J_PASSWORD": "",
    }
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    _write_ports(env, "7688")
    return {
        "env": env,
        "root": root,
        "live": live,
        "backups": Path(env["GRAPHITI_BACKUP_ROOT"]),
        "work": Path(env["GRAPHITI_BACKUP_WORK"]),
        "drill": Path(env["GRAPHITI_DRILL_HOME"]),
    }


def test_backup_fails_when_live_bolt_is_not_listening(
    graphiti_env: dict[str, Any],
) -> None:
    env = graphiti_env["env"]
    _write_ports(env)
    backups: Path = graphiti_env["backups"]

    result = _run(env, "backup")

    assert result.returncode != 0
    assert "7688" in result.stderr
    assert not backups.exists() or not list(backups.iterdir())


def test_backup_writes_timestamped_dump_and_manifest_without_stopping_live(
    graphiti_env: dict[str, Any],
) -> None:
    env = graphiti_env["env"]
    backups: Path = graphiti_env["backups"]

    result = _run(env, "backup")

    assert result.returncode == 0, result.stderr
    archives = sorted(path for path in backups.iterdir() if path.is_dir())
    assert len(archives) == 1
    dest = archives[0]
    assert len(dest.name) == len("20261224-000000") and dest.name.startswith("20")
    dump = dest / "neo4j.dump"
    manifest = dest / "MANIFEST"
    assert dump.is_file() and dump.read_text(encoding="utf-8") == "fake-neo4j-dump\n"
    text = manifest.read_text(encoding="utf-8")
    assert f"stamp={dest.name}" in text
    assert f"dump={dump}" in text
    assert f"bytes={dump.stat().st_size}" in text
    assert f"live_home={graphiti_env['live']}" in text
    assert "live_bolt=7688" in text
    admin_log = Path(env["FAKE_ADMIN_LOG"]).read_text(encoding="utf-8")
    assert "database check neo4j" in admin_log
    assert f"--to-path={dest}" in admin_log
    assert not Path(env["FAKE_NEO4J_LOG"]).exists()
    assert "7688" in Path(env["FAKE_SS_PORTS"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("key", "relative"),
    [
        ("GRAPHITI_BACKUP_WORK", "work"),
        ("GRAPHITI_BACKUP_WORK", "data/work"),
        ("GRAPHITI_BACKUP_WORK", ""),
        ("GRAPHITI_BACKUP_WORK", "data"),
        ("GRAPHITI_DRILL_HOME", "drill"),
        ("GRAPHITI_DRILL_HOME", "data/drill"),
        ("GRAPHITI_DRILL_HOME", ""),
        ("GRAPHITI_DRILL_HOME", "data"),
    ],
)
def test_rejects_work_and_drill_dirs_under_live_home_or_data(
    graphiti_env: dict[str, Any], key: str, relative: str
) -> None:
    env = dict(graphiti_env["env"])
    live: Path = graphiti_env["live"]
    env[key] = str(live / relative) if relative else str(live)
    if key == "GRAPHITI_DRILL_HOME":
        dump = _make_archive(graphiti_env["backups"], "20261224-000000")
        result = _run(env, "drill", str(dump))
    else:
        result = _run(env, "backup")

    assert result.returncode != 0
    assert "拒绝写到线上目录" in result.stderr
    assert not (live / "DRILL").exists()
    assert (live / "conf" / "neo4j.conf").read_text(encoding="utf-8") == (
        "server.bolt.listen_address=:7688\n"
    )
    if key == "GRAPHITI_BACKUP_WORK":
        assert not list(graphiti_env["backups"].glob("*/neo4j.dump"))


def test_prune_only_removes_oldest_new_archives_and_keeps_december_tarballs(
    graphiti_env: dict[str, Any],
) -> None:
    env = dict(graphiti_env["env"])
    env["GRAPHITI_BACKUP_KEEP"] = "2"
    backups: Path = graphiti_env["backups"]
    for stamp in ("20261220-000000", "20261221-000000", "20261222-000000"):
        _make_archive(backups, stamp)
    old_packages = {
        "neo4j-data-backup-20261206-090250.tar.gz": b"december-06-archive",
        "neo4j-data-backup-20261213.tar.gz": b"december-13-archive",
    }
    for name, body in old_packages.items():
        (backups / name).write_bytes(body)

    result = _run(env, "backup")

    assert result.returncode == 0, result.stderr
    remaining = sorted(path.name for path in backups.iterdir() if path.is_dir())
    assert remaining[0] == "20261222-000000"
    assert len(remaining) == 2 and remaining[1].startswith("20261224-")
    for name, body in old_packages.items():
        assert (backups / name).read_bytes() == body


def test_drill_loads_dump_on_separate_ports_and_stops_afterwards(
    graphiti_env: dict[str, Any],
) -> None:
    env = graphiti_env["env"]
    dump = _make_archive(graphiti_env["backups"], "20261224-000000")
    drill: Path = graphiti_env["drill"]

    result = _run(env, "drill", str(dump))

    assert result.returncode == 0, result.stderr
    admin_log = Path(env["FAKE_ADMIN_LOG"]).read_text(encoding="utf-8")
    assert f"database load neo4j --from-path={dump.parent}" in admin_log
    assert "server.bolt.listen_address=:17688" in (
        drill / "conf" / "neo4j.conf"
    ).read_text(encoding="utf-8")
    neo4j_log = Path(env["FAKE_NEO4J_LOG"]).read_text(encoding="utf-8").splitlines()
    assert "start" in neo4j_log and "stop" in neo4j_log
    assert neo4j_log.index("start") < neo4j_log.index("stop")
    drill_report = (drill / "DRILL").read_text(encoding="utf-8")
    assert f"dump={dump}" in drill_report
    assert "drill_bolt=17688" in drill_report
    assert "live_bolt_up=yes" in drill_report
    ports = Path(env["FAKE_SS_PORTS"]).read_text(encoding="utf-8").splitlines()
    assert "7688" in ports and "17688" not in ports


def test_latest_prints_newest_dump_size_and_manifest(
    graphiti_env: dict[str, Any],
) -> None:
    env = graphiti_env["env"]
    _make_archive(graphiti_env["backups"], "20261223-000000", "older\n")
    latest = _make_archive(graphiti_env["backups"], "20261224-000000", "newest dump\n")

    result = _run(env, "latest")

    assert result.returncode == 0, result.stderr
    assert str(latest) in result.stdout
    assert "12" in result.stdout
    assert "stamp=20261224-000000" in result.stdout
    assert f"dump={latest}" in result.stdout
