"""Document directory validation, scanning, and symlink boundaries."""

from __future__ import annotations

import pytest

from app import document_parser
from tests.doc_fakes import IngestHarness


def test_validate_doc_dir_rejects_relative_missing_and_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    with pytest.raises(document_parser.ParserError, match="绝对路径"):
        document_parser.validate_doc_dir("docs/guide")
    with pytest.raises(document_parser.ParserError, match="不存在"):
        document_parser.validate_doc_dir(str(tmp_path / "missing"))

    directory = tmp_path / "no-access"
    directory.mkdir()
    monkeypatch.setattr(document_parser.os, "access", lambda path, mode: False)
    with pytest.raises(document_parser.ParserError, match="无法读取"):
        document_parser.validate_doc_dir(str(directory))


def test_scan_collects_nested_markdown_and_skips_git_and_other_files(tmp_path) -> None:
    root = tmp_path / "docs"
    (root / "guide").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "top.md").write_text("# 顶层\n", encoding="utf-8")
    (root / "guide" / "setup.md").write_text("# 安装\n", encoding="utf-8")
    (root / ".git" / "hidden.md").write_text("# 隐藏\n", encoding="utf-8")
    (root / "notes.txt").write_text("不算文档", encoding="utf-8")

    files, skipped = document_parser.list_markdown(root)

    assert files == [
        ("guide/setup.md", "# 安装\n"),
        ("top.md", "# 顶层\n"),
    ]
    assert skipped == []


def test_symlink_outside_the_directory_is_rejected_and_deletes_its_memory(
    ingest: IngestHarness, tmp_path
) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# 外部\n", encoding="utf-8")
    (root / "evil.md").symlink_to(outside)
    old_id = ingest.existing("evil.md", "evil.md##1", "原文")

    ingest.use(root)
    result = ingest.scan()

    assert result["ok"] is False
    assert any(
        item["action"] == "rejected" and item["error"] == "路径越界"
        for item in ingest.record_calls[-1]["items"]
    )
    assert old_id in ingest.delete_calls
    assert all("外部" not in call["text"] for call in ingest.add_calls)


def test_unreadable_file_keeps_the_existing_memory(ingest: IngestHarness, tmp_path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "broken.md").symlink_to(root / "missing.md")
    old_id = ingest.existing("broken.md", "broken.md##1", "原文")

    ingest.use(root)
    result = ingest.scan()

    assert result["ok"] is False
    assert any(
        item["action"] == "rejected" and item["error"] == "无法读取"
        for item in ingest.record_calls[-1]["items"]
    )
    assert ingest.delete_calls == []
    assert old_id in [point.id for point in ingest.points]


def test_normalize_suffixes_defaults_and_deduplicates() -> None:
    assert document_parser.normalize_suffixes("") == ("md",)
    assert document_parser.normalize_suffixes(None) == ("md",)
    assert document_parser.normalize_suffixes("MD") == ("md",)
    assert document_parser.normalize_suffixes(".md, txt, md") == ("md", "txt")

    with pytest.raises(document_parser.ParserError, match="文件类型要写成 md 或 md,txt"):
        document_parser.normalize_suffixes("tar.gz")


def test_list_markdown_uses_explicit_suffixes_case_insensitively(tmp_path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".git" / "hidden.md").write_text("# 隐藏\n", encoding="utf-8")
    (root / "notes.txt").write_text("txt 正文", encoding="utf-8")
    (root / "top.md").write_text("# 顶层\n", encoding="utf-8")
    (root / "UPPER.MD").write_text("# 大写后缀\n", encoding="utf-8")
    (root / "picture.png").write_bytes(b"\x89PNG\r\n")

    files, skipped = document_parser.list_markdown(root, ("txt", "md"))

    assert files == [
        ("UPPER.MD", "# 大写后缀\n"),
        ("notes.txt", "txt 正文"),
        ("top.md", "# 顶层\n"),
    ]
    assert skipped == []
