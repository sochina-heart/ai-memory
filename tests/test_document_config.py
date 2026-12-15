"""Parser dictionary, profile fields, and in-process hot switching."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background, dictionaries, document_parser, secret_store
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from app.dashboard import _config_invalidate, handle
from app.document_parser import DocumentChunk
from app.secret_store import SecretStore


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    opened = SecretStore.open(database, "wrapping-key-for-tests")
    yield opened
    opened.close()


@pytest.fixture(autouse=True)
def _live_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    document_parser.ensure_registered()
    before = (document_parser.active_name(), document_parser.doc_dir())
    monkeypatch.setenv("AI_MEMORY_DOC_PARSER", before[0])
    monkeypatch.setenv("AI_MEMORY_DOC_DIR", str(before[1]) if before[1] else "")
    yield
    document_parser._registry._active = before[0]
    document_parser._registry._doc_dir = before[1]


@pytest.fixture()
def live_overlay(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Make the next overlay write the given values, like a saved profile would."""

    def install(values: dict[str, str]) -> None:
        monkeypatch.setattr(secret_store, "overlay_disabled", lambda: False)

        def overlay() -> bool:
            for key, value in values.items():
                os.environ[key] = value
            return True

        monkeypatch.setattr(secret_store, "overlay_process_environ", overlay)

    return install


def _parser_public(directory: Path, **extra: Any) -> dict[str, Any]:
    return {"strategy": "heading", "doc_dir": str(directory), **extra}


def test_parser_kind_has_two_plain_fields_and_no_secret() -> None:
    spec = secret_store.KINDS["parser"]

    assert [field.name for field in spec.public] == [
        "strategy",
        "doc_dir",
        "suffixes",
        "run_mode",
        "run_at",
    ]
    assert [field.env for field in spec.public] == [
        "AI_MEMORY_DOC_PARSER",
        "AI_MEMORY_DOC_DIR",
        "AI_MEMORY_DOC_SUFFIXES",
        "",
        "",
    ]
    assert [field.optional for field in spec.public] == [False, False, True, True, True]
    assert spec.public[0].choices == document_parser.STRATEGY_VALUES
    assert spec.public[3].choices == ("now", "daily", "once")
    assert spec.public[4].input == "time"
    assert spec.secret == ()
    assert all(field.name != "backend" for field in (*spec.public, *spec.secret))


def test_parser_run_at_is_optional_normalized_and_validated(
    store: SecretStore, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    store.save("parser", "no-time", _parser_public(directory), {}, select=False)
    store.save("parser", "empty-time", _parser_public(directory, run_at=""), {}, select=False)
    store.save(
        "parser", "with-seconds", _parser_public(directory, run_at="09:00:00"), {}, select=False
    )

    stored = {row["name"]: row["public"] for row in store.list_public("parser")}
    assert "run_at" not in stored["no-time"]
    assert "run_at" not in stored["empty-time"]
    assert stored["with-seconds"]["run_at"] == "09:00"
    env = store.export_environ()
    assert not any("RUN_AT" in key for key in env)

    for name, clock in (("bad24", "24:00"), ("bad9", "9:00"), ("badtext", "abc")):
        with pytest.raises(secret_store.SecretError, match="执行时间要写成 HH:MM"):
            store.save("parser", name, _parser_public(directory, run_at=clock), {}, select=False)


def test_parser_suffixes_default_normalize_and_validate(store: SecretStore, tmp_path: Path) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    store.save("parser", "empty", _parser_public(directory), {}, select=True)
    cases = {
        "upper": "MD",
        "dotted": ".md",
        "spaced": "md, txt",
        "duplicate": "md,txt,md",
    }
    for name, value in cases.items():
        store.save("parser", name, _parser_public(directory, suffixes=value), {}, select=False)

    stored = {row["name"]: row["public"] for row in store.list_public("parser")}
    assert stored["empty"]["suffixes"] == "md"
    assert stored["upper"]["suffixes"] == "md"
    assert stored["dotted"]["suffixes"] == "md"
    assert stored["spaced"]["suffixes"] == "md,txt"
    assert stored["duplicate"]["suffixes"] == "md,txt"
    assert store.export_environ()["AI_MEMORY_DOC_SUFFIXES"] == "md"

    for name, value in (("star", "*"), ("parent", "../pdf"), ("dotted-tar", "tar.gz")):
        with pytest.raises(secret_store.SecretError, match="文件类型要写成 md 或 md,txt"):
            store.save("parser", name, _parser_public(directory, suffixes=value), {}, select=False)


def test_doc_run_dictionary_binding_and_disabled_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    types = {spec.code: spec for spec in dictionaries.specs()}
    doc_run = types["doc_run"]
    assert [item.value for item in doc_run.items] == ["now", "daily", "once"]
    assert [item.label for item in doc_run.items] == ["立即执行", "定时执行", "执行一次"]
    assert dictionaries.CHOICE_TYPES[("parser", "run_mode")] == "doc_run"

    database = tmp_path / "dictionary.sqlite"
    monkeypatch.setattr(rt, "DICTIONARY_DB", database)
    dictionaries.sync(database)
    synced = {item["code"]: item for item in dictionaries.catalog(database)}
    assert {item["value"] for item in synced["doc_run"]["items"]} == {"now", "daily", "once"}
    dictionaries.update_item(database, "doc_run", "once", enabled=False)
    _config_invalidate()

    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = handle("GET", "/dashboard/config", {}, None, journal=journal)

    assert status == 200
    parser = next(kind for kind in payload["kinds"] if kind["kind"] == "parser")
    strategy = next(field for field in parser["public_fields"] if field["name"] == "strategy")
    assert strategy["choices"] == ["heading", "fixed", "code-aware"]
    run_mode = next(field for field in parser["public_fields"] if field["name"] == "run_mode")
    assert run_mode["choice_disabled"] == ["once"]


def test_parser_run_mode_drops_time_for_now_and_validates(
    store: SecretStore, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    store.save(
        "parser",
        "now-with-time",
        _parser_public(directory, run_mode="now", run_at="09:00"),
        {},
        select=False,
    )
    store.save("parser", "now", _parser_public(directory, run_mode="now"), {}, select=False)
    stored = {row["name"]: row["public"] for row in store.list_public("parser")}
    assert "run_at" not in stored["now-with-time"]
    assert "run_at" not in stored["now"]

    for mode in ("daily", "once"):
        with pytest.raises(secret_store.SecretError, match="执行时间要写成 HH:MM"):
            store.save(
                "parser",
                f"{mode}-missing",
                _parser_public(directory, run_mode=mode),
                {},
                select=False,
            )
        with pytest.raises(secret_store.SecretError, match="执行时间要写成 HH:MM"):
            store.save(
                "parser",
                f"{mode}-bad",
                _parser_public(directory, run_mode=mode, run_at="nope"),
                {},
                select=False,
            )
    with pytest.raises(secret_store.SecretError, match="执行策略无效"):
        store.save(
            "parser",
            "later",
            _parser_public(directory, run_mode="later", run_at="09:00"),
            {},
            select=False,
        )
    store.save("parser", "legacy", _parser_public(directory), {}, select=False)


def test_deleting_selected_parser_promotes_the_newest_row(
    store: SecretStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    moments = iter(
        [
            "2026-12-01T00:00:00+00:00",
            "2026-12-02T00:00:00+00:00",
            "2026-12-03T00:00:00+00:00",
            "2026-12-04T00:00:00+00:00",
        ]
    )
    monkeypatch.setattr(secret_store, "_now", lambda: next(moments))
    store.save("parser", "alpha", _parser_public(directory), {}, select=True)
    store.save("parser", "beta", _parser_public(directory), {}, select=False)
    store.save("parser", "gamma", _parser_public(directory), {}, select=False)

    store.delete("parser", "alpha")

    rows = {row["name"]: row for row in store.list_public("parser")}
    assert "alpha" not in rows
    assert [name for name, row in rows.items() if row["selected"]] == ["gamma"]


def test_deleting_selected_parser_breaks_ties_by_name(
    store: SecretStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    monkeypatch.setattr(secret_store, "_now", lambda: "2026-12-08T00:00:00+00:00")
    store.save("parser", "zulu", _parser_public(directory), {}, select=True)
    store.save("parser", "alpha", _parser_public(directory), {}, select=False)

    store.delete("parser", "zulu")

    rows = {row["name"]: row for row in store.list_public("parser")}
    assert "zulu" not in rows
    assert [name for name, row in rows.items() if row["selected"]] == ["alpha"]


def test_deleting_the_only_parser_profile_leaves_no_selection(
    store: SecretStore, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    store.save("parser", "only", _parser_public(directory), {}, select=True)

    store.delete("parser", "only")

    assert store.list_public("parser") == []
    assert store.has_selected("parser") is False


def test_deleting_selected_non_parser_profile_is_still_rejected(
    store: SecretStore,
) -> None:
    store.save("app", "only", {}, {}, select=True)

    with pytest.raises(
        secret_store.SecretError,
        match="这是当前默认配置，请先把其他配置设为默认再删除",
    ):
        store.delete("app", "only")


def test_parser_profile_saves_heading_and_rejects_unknown_strategy(
    store: SecretStore, tmp_path: Path
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    store.save(
        "parser",
        "default",
        {"strategy": "heading", "doc_dir": str(directory)},
        {},
        select=True,
    )
    env = store.export_environ()

    assert env["AI_MEMORY_DOC_PARSER"] == "heading"
    assert env["AI_MEMORY_DOC_DIR"] == str(directory)
    with pytest.raises(secret_store.SecretError, match="策略无效"):
        store.save(
            "parser",
            "broken",
            {"strategy": "not-a-parser", "doc_dir": str(directory)},
            {},
            select=False,
        )


def test_dictionary_specs_bind_the_parser_strategy_field(tmp_path: Path) -> None:
    types = {spec.code: spec for spec in dictionaries.specs()}

    parser = types["doc_parser"]
    assert [item.value for item in parser.items] == ["heading", "fixed", "code-aware"]
    assert dictionaries.CHOICE_TYPES[("parser", "strategy")] == "doc_parser"

    database = tmp_path / "dictionary.sqlite"
    dictionaries.sync(database)
    synced = {item["code"]: item for item in dictionaries.catalog(database)}
    assert {item["value"] for item in synced["doc_parser"]["items"]} == {
        "heading",
        "fixed",
        "code-aware",
    }
    assert "parser" in {item["value"] for item in synced["config_kind"]["items"]}


def test_disabled_dictionary_item_is_reported_by_config_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "dictionary.sqlite"
    monkeypatch.setattr(rt, "DICTIONARY_DB", database)
    dictionaries.sync(database)
    dictionaries.update_item(database, "doc_parser", "fixed", enabled=False)
    _config_invalidate()

    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = handle("GET", "/dashboard/config", {}, None, journal=journal)

    assert status == 200
    parser = next(kind for kind in payload["kinds"] if kind["kind"] == "parser")
    strategy = next(field for field in parser["public_fields"] if field["name"] == "strategy")
    assert strategy["choices"] == ["heading", "fixed", "code-aware"]
    assert strategy["choice_disabled"] == ["fixed"]


def test_apply_live_config_switches_strategy_and_directory(
    tmp_path: Path, live_overlay: Any
) -> None:
    directory = tmp_path / "new-docs"
    directory.mkdir()
    live_overlay({"AI_MEMORY_DOC_PARSER": "code-aware", "AI_MEMORY_DOC_DIR": str(directory)})

    applied, error = ai_memory_background.apply_live_config("parser")

    assert (applied, error) == (True, None)
    assert document_parser.active_name() == "code-aware"
    assert document_parser.doc_dir() == directory
    parser, root = document_parser.snapshot()
    assert (parser.name, root) == ("code-aware", directory)
    assert document_parser.parse("# 标题\n\n正文")[0].heading == "标题"
    assert os.environ["AI_MEMORY_DOC_PARSER"] == "code-aware"
    assert os.environ["AI_MEMORY_DOC_DIR"] == str(directory)


def test_failed_hot_switch_restores_environment_and_runtime(
    tmp_path: Path, live_overlay: Any
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    live_overlay({"AI_MEMORY_DOC_PARSER": "fixed", "AI_MEMORY_DOC_DIR": str(directory)})
    assert ai_memory_background.apply_live_config("parser") == (True, None)

    removed = tmp_path / "deleted-docs"
    live_overlay({"AI_MEMORY_DOC_PARSER": "code-aware", "AI_MEMORY_DOC_DIR": str(removed)})

    applied, error = ai_memory_background.apply_live_config("parser")

    assert applied is False
    assert error == "文档目录不存在"
    assert document_parser.active_name() == "fixed"
    assert document_parser.doc_dir() == directory
    assert os.environ["AI_MEMORY_DOC_PARSER"] == "fixed"
    assert os.environ["AI_MEMORY_DOC_DIR"] == str(directory)


def test_parse_in_progress_keeps_the_strategy_captured_before_switch(
    tmp_path: Path, live_overlay: Any
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    live_overlay({"AI_MEMORY_DOC_PARSER": "fixed", "AI_MEMORY_DOC_DIR": str(directory)})

    class SwitchingParser:
        name = "switching"

        def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
            del text, max_chars
            assert ai_memory_background.apply_live_config("parser") == (True, None)
            return [DocumentChunk(text="切换前抓住的策略")]

    document_parser.register(SwitchingParser())
    document_parser.set_active("switching")
    assert document_parser.active_name() == "switching"

    assert [chunk.text for chunk in document_parser.parse("正文")] == ["切换前抓住的策略"]
    assert document_parser.active_name() == "fixed"
    assert document_parser.parse("# 标题\n\n正文")[0].text.startswith("# 标题")
