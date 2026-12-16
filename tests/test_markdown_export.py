"""可读 Markdown 导出：路径限制、分组与已失效、脱敏、响应和权限。"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background, ai_memory_mcp
from tests.fakes import World, _patch_hub


def _exports(tmp_path: Path) -> Path:
    return tmp_path / "data" / "exports"


def test_markdown_export_writes_only_md_under_data_exports(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    world.add("p1", "qdrant listens on 6333", category="fact")

    result = ai_memory_mcp.memory_export_markdown(path="notes.md")

    target = _exports(tmp_path) / "notes.md"
    assert result["ok"] is True
    assert result["path"] == str(target)
    assert target.is_file()

    absolute = ai_memory_mcp.memory_export_markdown(path=str(tmp_path / "escape.md"))
    parent = ai_memory_mcp.memory_export_markdown(path="../escape.md")
    suffix = ai_memory_mcp.memory_export_markdown(path="notes.txt")
    assert absolute["ok"] is False
    assert parent["ok"] is False
    assert suffix["ok"] is False
    assert "data/exports" in absolute["error"]
    assert "data/exports" in parent["error"]
    assert suffix["error"] == "path must end with .md"
    assert not (tmp_path / "escape.md").exists()

    default = ai_memory_mcp.memory_export_markdown()
    assert default["ok"] is True
    assert Path(default["path"]).suffix == ".md"
    assert Path(default["path"]).parent == _exports(tmp_path)
    assert list(_exports(tmp_path).glob("markdown-*.md"))


def test_markdown_groups_by_category_and_lists_invalid_with_version_fields(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    world.add("d1", "use redis for the queue", category="decision")
    world.add("f1", "postgres listens on 5432", category="fact")
    world.add(
        "dead",
        "old decision",
        category="decision",
        supersedes="ancestor",
        superseded_by="newer",
        invalid_at="2026-01-01T00:00:00+00:00",
        provenance_writer="import",
        provenance_method="typed",
        provenance_ref="doc#4",
    )
    world.add(
        "exp",
        "expired preference",
        category="preference",
        expiration_date="2000-01-01",
    )

    result = ai_memory_mcp.memory_export_markdown(path="grouped.md")

    assert result["ok"] is True
    assert result["count"] == 2
    assert result["invalid"] == 2
    text = (_exports(tmp_path) / "grouped.md").read_text(encoding="utf-8")
    assert "- 有效: 2" in text
    assert "- 已失效: 2" in text
    decision = text.split("## decision", 1)[1].split("\n## ", 1)[0]
    fact = text.split("## fact", 1)[1].split("\n## ", 1)[0]
    invalid = text.split("## 已失效", 1)[1]
    assert "### d1" in decision
    assert "### f1" not in decision
    assert "### f1" in fact
    assert "### dead" in invalid
    assert "### exp" in invalid
    assert "- 失效: 2026-01-01T00:00:00+00:00" in invalid
    assert "- 取代: ancestor" in invalid
    assert "- 被取代: newer" in invalid
    assert "- 写入者: import" in invalid
    assert "- 写入方式: typed" in invalid
    assert "- 出处: doc#4" in invalid


def test_markdown_redacts_secret_rule_and_pointer_missing_bodies(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    secret_value = "1234567890abcdef"
    secret_text = f"api_key: {secret_value}"
    pointer_text = "plain body whose pointer is missing"
    world.add("leak", secret_text, category="fact")
    world.add("pointer", pointer_text, category="fact", pointer_missing=True)

    result = ai_memory_mcp.memory_export_markdown(path="redacted.md")

    assert result["ok"] is True
    text = (_exports(tmp_path) / "redacted.md").read_text(encoding="utf-8")
    assert secret_value not in text
    assert pointer_text not in text
    assert text.count("[REDACTED]") >= 2


def test_markdown_export_does_not_call_or_change_gzip_export(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    world.add("p1", "qdrant listens on 6333", category="fact")
    exports = _exports(tmp_path)
    exports.mkdir(parents=True)
    existing = exports / "dump.json.gz"
    existing.write_bytes(b"existing-gzip-export")

    def fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("memory_export must not be called")

    monkeypatch.setattr(ai_memory_background, "memory_export", fail)

    result = ai_memory_mcp.memory_export_markdown(path="plain.md")

    assert result["ok"] is True
    assert existing.read_bytes() == b"existing-gzip-export"
    assert sorted(path.name for path in exports.iterdir()) == [
        "dump.json.gz",
        "plain.md",
    ]


def test_markdown_response_has_counts_and_path_without_body(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    unique = "UNIQUE_MEMORY_BODY_TEXT"
    world.add("p1", unique, category="fact")

    result = ai_memory_mcp.memory_export_markdown(path="response.md")

    target = _exports(tmp_path) / "response.md"
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["path"] == str(target)
    assert unique not in json.dumps(result, ensure_ascii=False)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_markdown_export_requires_qdrant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)

    result = ai_memory_mcp.memory_export_markdown(path="no-qdrant.md")

    assert result["ok"] is False
    assert result["error"] == "export requires Qdrant"
