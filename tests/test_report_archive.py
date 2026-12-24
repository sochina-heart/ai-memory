"""Rolling report archive: append, roll policies, read, and legacy migration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app import report_archive as ra


def _body(tag: str) -> dict:
    return {"meta": {"ran_at": f"2026-12-24T00:00:00+00:00/{tag}"}, "tag": tag}


def test_append_creates_one_rolling_file_and_returns_id(tmp_path: Path) -> None:
    rid = ra.append(tmp_path, "rep", _body("a"))
    assert rid
    files = list(tmp_path.glob("rep-*.jsonl"))
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
    assert record["tag"] == "a"
    assert record["_archive"]["id"] == rid


def test_appends_share_a_file_until_a_limit(tmp_path: Path) -> None:
    for tag in ("a", "b", "c"):
        ra.append(tmp_path, "rep", _body(tag))
    assert len(list(tmp_path.glob("rep-*.jsonl"))) == 1
    assert len(ra.records(tmp_path, "rep")) == 3


def test_roll_by_record_count(tmp_path: Path) -> None:
    for tag in ("a", "b", "c", "d"):
        ra.append(tmp_path, "rep", _body(tag), max_records=2)
    files = list(tmp_path.glob("rep-*.jsonl"))
    assert len(files) == 2
    assert len(ra.records(tmp_path, "rep")) == 4


def test_roll_by_byte_size(tmp_path: Path) -> None:
    ra.append(tmp_path, "rep", _body("a"), max_bytes=1)
    ra.append(tmp_path, "rep", _body("b"), max_bytes=1)
    assert len(list(tmp_path.glob("rep-*.jsonl"))) == 2


def test_roll_by_age_days(tmp_path: Path) -> None:
    old = (datetime.now(UTC) - timedelta(days=101)).strftime("%Y%m%dT%H%M%SZ")
    old_file = tmp_path / f"rep-{old}.jsonl"
    old_file.write_text(json.dumps({"tag": "old", "_archive": {"id": old}}) + "\n")

    ra.append(tmp_path, "rep", _body("new"), max_age_days=100)

    files = list(tmp_path.glob("rep-*.jsonl"))
    assert len(files) == 2
    assert len(ra.records(tmp_path, "rep")) == 2


def test_records_are_newest_first_and_get_by_id(tmp_path: Path) -> None:
    first = ra.append(tmp_path, "rep", _body("a"))
    second = ra.append(tmp_path, "rep", _body("b"))
    rows = ra.records(tmp_path, "rep")
    assert [r["tag"] for r in rows] == ["b", "a"]
    assert ra.get(tmp_path, "rep", first)["tag"] == "a"
    assert ra.get(tmp_path, "rep", second)["tag"] == "b"
    assert ra.get(tmp_path, "rep", "missing") is None


def test_report_list_names_match_ids(tmp_path: Path) -> None:
    rid = ra.append(tmp_path, "rep", _body("a"))
    rows = ra.report_list(tmp_path, "rep")
    assert rows[0]["name"] == rid
    assert rows[0]["ran_at"]


def test_unique_id_on_same_second_collision(tmp_path: Path) -> None:
    first = ra.append(tmp_path, "rep", _body("a"), record_id="fixed")
    second = ra.append(tmp_path, "rep", _body("b"), record_id="fixed")
    assert first == "fixed"
    assert second == "fixed-2"
    assert ra.get(tmp_path, "rep", "fixed")["tag"] == "a"
    assert ra.get(tmp_path, "rep", "fixed-2")["tag"] == "b"


def test_migrate_legacy_folds_preserves_stamps_and_removes_originals(tmp_path: Path) -> None:
    (tmp_path / "rep-20261201T000000Z.json").write_text(json.dumps(_body("a")))
    (tmp_path / "rep-20261202T000000Z.json").write_text(json.dumps(_body("b")))
    (tmp_path / "latest.json").write_text(json.dumps(_body("latest")))

    folded = ra.migrate_legacy(tmp_path, "rep", max_records=10)

    assert folded == 2
    assert not list(tmp_path.glob("rep-*.json"))  # originals gone, latest kept
    assert (tmp_path / "latest.json").is_file()
    rows = ra.records(tmp_path, "rep")
    assert {r["_archive"]["id"] for r in rows} == {"20261201T000000Z", "20261202T000000Z"}
    assert ra.get(tmp_path, "rep", "20261201T000000Z")["tag"] == "a"


def test_read_report_accepts_legacy_filename(tmp_path: Path) -> None:
    ra.append(tmp_path, "rep", _body("a"), record_id="20261201T000000Z")
    assert ra.read_report(tmp_path, "rep", "20261201T000000Z")["tag"] == "a"
    assert ra.read_report(tmp_path, "rep", "rep-20261201T000000Z.json")["tag"] == "a"


def test_migrate_legacy_keeps_prefixed_latest(tmp_path: Path) -> None:
    (tmp_path / "rep-20261201T000000Z.json").write_text(json.dumps(_body("a")))
    (tmp_path / "rep-latest.json").write_text(json.dumps(_body("live")))

    folded = ra.migrate_legacy(tmp_path, "rep")

    assert folded == 1
    assert (tmp_path / "rep-latest.json").is_file()
    assert len(ra.records(tmp_path, "rep")) == 1


def test_migrate_legacy_keep_mode_leaves_originals(tmp_path: Path) -> None:
    (tmp_path / "rep-20261201T000000Z.json").write_text(json.dumps(_body("a")))
    folded = ra.migrate_legacy(tmp_path, "rep", remove=False)
    assert folded == 1
    assert (tmp_path / "rep-20261201T000000Z.json").is_file()
    assert len(ra.records(tmp_path, "rep")) == 1
