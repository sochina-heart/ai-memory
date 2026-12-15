"""Markdown chunking: strategy behaviour, stable refs, and snapshot semantics."""

from __future__ import annotations

from typing import Any

import pytest

from app import document_ingest, document_parser
from app.document_parser import DocumentChunk
from tests.document_samples import (
    LONG_CODE,
    LONG_PROSE,
    SAMPLE,
    long_code_document,
    long_prose_document,
)


@pytest.fixture(autouse=True)
def _parser_state() -> Any:
    document_parser.ensure_registered()
    before = (document_parser.active_name(), document_parser.doc_dir())
    yield
    document_parser._registry._active = before[0]
    document_parser._registry._doc_dir = before[1]


def _chunks(name: str, text: str, limit: int = 32) -> list[DocumentChunk]:
    document_parser.set_active(name)
    return document_parser.parse(text, limit)


def test_sample_covers_every_structure() -> None:
    assert SAMPLE.count("# 安装指南") == 1
    assert SAMPLE.count("## 安装") == 2
    assert "- 第一步" in SAMPLE
    assert "| 步骤 | 命令 |" in SAMPLE
    assert "```bash\n" in SAMPLE
    assert len(LONG_PROSE) > 4000
    assert len(LONG_CODE) > 4000


def test_heading_sections_keep_code_table_and_number_duplicate_headings() -> None:
    chunks = _chunks("heading", SAMPLE)

    assert chunks[0].heading == "安装指南"
    assert chunks[-1].heading == "配置"
    repeated = [chunk for chunk in chunks if chunk.heading == "安装"]
    assert [chunk.ordinal for chunk in repeated] == [1, 2, 3, 4]
    assert repeated[0].text.startswith("## 安装")
    assert repeated[-1].text.startswith("## 安装")
    assert any("- 第一步：下载\n- 第二步：运行" in chunk.text for chunk in chunks)
    table = next(chunk for chunk in chunks if chunk.kind == "table")
    assert table.text == "| 步骤 | 命令 |\n| --- | --- |\n| 1 | setup |\n| 2 | run |"
    code = next(chunk for chunk in chunks if chunk.kind == "code")
    assert code.text == "```bash\nexport AI_MEMORY_KEY=demo\n```"
    assert chunks[0].text.startswith("# 安装指南")


def test_fixed_windows_cross_headings_but_not_code_or_table() -> None:
    chunks = _chunks("fixed", SAMPLE)

    assert "# 安装指南" in chunks[0].text and "## 安装" in chunks[0].text
    assert any(chunk.kind == "table" and chunk.text.startswith("| 步骤") for chunk in chunks)
    assert any(chunk.kind == "code" and chunk.text.endswith("```") for chunk in chunks)
    assert all(len(chunk.text) <= 32 for chunk in chunks if chunk.kind == "prose")

    lines = "# 标题\n\n短行一\n短行二\n短行三\n"
    line_chunks = _chunks("fixed", lines, 8)
    prose = [chunk.text for chunk in line_chunks if chunk.kind == "prose"]
    assert "短行一\n短行二" in prose or "短行二\n短行三" in prose
    assert all("行一\n短" not in text or text.startswith("短行一") for text in prose)


def test_code_aware_only_cuts_at_paragraph_edges() -> None:
    chunks = _chunks("code-aware", SAMPLE)

    fence = "```bash\nexport AI_MEMORY_KEY=demo\n```"
    assert any(chunk.text == fence and chunk.kind == "code" for chunk in chunks)
    assert any(chunk.kind == "table" and chunk.text.startswith("| 步骤") for chunk in chunks)
    assert not any(
        "export AI_MEMORY_KEY" in chunk.text and chunk.kind == "prose" for chunk in chunks
    )

    paragraph = "甲行\n乙行\n丙行\n"
    aware = _chunks("code-aware", paragraph, 4)
    assert [chunk.text for chunk in aware] == ["甲行\n乙", "行\n丙行"]
    fixed = _chunks("fixed", paragraph, 4)
    assert [chunk.text for chunk in fixed] == ["甲行", "乙行", "丙行"]


def test_long_fence_stays_one_chunk_and_is_rejected_on_ingest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = long_code_document()
    chunks = _chunks("heading", text, 4000)
    code = [chunk for chunk in chunks if chunk.kind == "code"]

    assert len(code) == 1
    assert len(code[0].text) > 4000
    assert code[0].text.startswith("```text\n") and code[0].text.endswith("```")

    calls: list[Any] = []

    def add(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"ok": True, "added": [{"id": "srv1"}]}

    monkeypatch.setattr(document_ingest.write, "memory_add", add)
    report, items = document_ingest._reconcile_file(
        None, document_parser.HeadingParser(), "x.md", text, {}
    )
    assert report["rejected"] == 1
    rejected = [item for item in items if item["action"] == "rejected"]
    assert [item["error"] for item in rejected] == ["超过 4000 字"]
    assert all("xxxx" not in repr(call) for call in calls)


def test_long_prose_paragraph_is_hard_split_by_characters() -> None:
    chunks = _chunks("heading", long_prose_document(), 4000)
    prose = [chunk for chunk in chunks if len(chunk.text) > 100]

    assert [len(chunk.text) for chunk in prose] == [4000, 1000]
    assert "".join(chunk.text for chunk in prose) == LONG_PROSE


def test_provenance_ref_shape_and_overlong_key_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunk = DocumentChunk(text="x", heading="安装", ordinal=2)
    assert document_parser.provenance_ref("guide/setup.md", chunk) == "guide/setup.md#安装#2"
    assert document_parser.provenance_ref("guide\\setup.md", chunk) == "guide/setup.md#安装#2"
    assert document_parser.provenance_ref("guide/setup.md", DocumentChunk(text="x")) == (
        "guide/setup.md##1"
    )
    assert document_parser.ref_too_long("a" * 256) is False
    assert document_parser.ref_too_long("a" * 257) is True

    calls: list[Any] = []
    monkeypatch.setattr(document_ingest.write, "memory_add", lambda *a, **kw: calls.append(kw))
    report, items = document_ingest._reconcile_file(
        None, document_parser.FixedParser(), "a" * 260 + ".md", "正文", {}
    )
    assert report["rejected"] == 1
    assert items[0]["error"] == "键过长"
    assert calls == []


def test_parse_keeps_the_strategy_captured_at_entry() -> None:
    class SwitchingParser:
        name = "switching"

        def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
            del text, max_chars
            document_parser.set_active("fixed")
            return [DocumentChunk(text="captured")]

    document_parser.register(SwitchingParser())
    document_parser.set_active("switching")

    assert [chunk.text for chunk in document_parser.parse("正文")] == ["captured"]
    assert document_parser.active_name() == "fixed"
    assert document_parser.parse("# 标题\n\n正文")[0].text.startswith("# 标题")
