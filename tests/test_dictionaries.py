from __future__ import annotations

from pathlib import Path

import pytest

from app import dictionaries


def _one_spec(label: str, *values: str) -> tuple[dictionaries.TypeSpec, ...]:
    return (
        dictionaries.TypeSpec(
            "demo",
            "演示字典",
            "测试用",
            tuple(dictionaries.ItemSpec(value, label.format(value)) for value in values),
        ),
    )


def test_sync_seeds_code_dictionaries(tmp_path: Path) -> None:
    path = tmp_path / "ai-memory.sqlite"
    dictionaries.sync(path)

    types = {item["code"]: item for item in dictionaries.catalog(path)}
    assert {"config_kind", "storage_provider", "cache_backend", "queue_backend"} <= set(types)
    assert {"backup_target", "backup_reason", "activity_outcome", "memory_status"} <= set(types)
    assert {item["value"] for item in types["config_kind"]["items"]} >= {"llm", "embedding"}
    assert {item["value"] for item in types["cache_backend"]["items"]} == {
        "memory",
        "redis",
        "garnet",
        "sqlite",
    }
    ids = [item["id"] for item in types["config_kind"]["items"]]
    assert ids == sorted(ids)
    assert all(item > 0 for item in ids)


def test_sync_keeps_operator_labels_and_retires_removed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ai-memory.sqlite"
    monkeypatch.setattr(dictionaries, "specs", lambda: _one_spec("旧-{0}", "a", "b"))
    dictionaries.sync(path)
    dictionaries.update_item(path, "demo", "a", label="自定义 A", sort_order=9)

    monkeypatch.setattr(dictionaries, "specs", lambda: _one_spec("新-{0}", "a", "b"))
    dictionaries.sync(path)
    items = {item["value"]: item for item in dictionaries.catalog(path)[0]["items"]}
    assert items["a"]["label"] == "自定义 A"
    assert items["a"]["sort_order"] == 9
    assert items["a"]["default_label"] == "新-a"
    assert items["b"]["label"] == "新-b"

    monkeypatch.setattr(dictionaries, "specs", lambda: _one_spec("新-{0}", "a"))
    dictionaries.sync(path)
    items = {item["value"]: item for item in dictionaries.catalog(path)[0]["items"]}
    assert items["a"]["active"] is True
    assert items["b"]["active"] is False
    assert items["b"]["label"] == "新-b"


def test_update_item_limits_fields_and_validates_input(tmp_path: Path) -> None:
    path = tmp_path / "ai-memory.sqlite"
    dictionaries.sync(path)

    saved = dictionaries.update_item(
        path, "cache_backend", "redis", label="Redis 缓存", sort_order=0, enabled=False
    )
    assert saved["label"] == "Redis 缓存"
    assert saved["sort_order"] == 0
    assert saved["enabled"] is False

    cached = next(item for item in dictionaries.catalog(path) if item["code"] == "cache_backend")
    redis = next(item for item in cached["items"] if item["value"] == "redis")
    assert redis["label"] == "Redis 缓存"

    with pytest.raises(dictionaries.DictionaryError):
        dictionaries.update_item(path, "cache_backend", "redis", label="")
    with pytest.raises(dictionaries.DictionaryError):
        dictionaries.update_item(path, "cache_backend", "redis", sort_order=-1)
    with pytest.raises(dictionaries.DictionaryError):
        dictionaries.update_item(path, "cache_backend", "missing", label="x")
