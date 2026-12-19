"""Packing document lines into chunks via the ai_memory_document extension."""

from __future__ import annotations

import pytest

from app import document_pack_legacy, document_parser
from app.document_parser import DocumentChunk
from tests.document_samples import SAMPLE


def _pack(
    lines: list[str] | str,
    *,
    start: int = 0,
    end: int | None = None,
    heading: str = "小节",
    code: set[int] | None = None,
    table: set[int] | None = None,
    heading_lines: set[int] | None = None,
    max_chars: int = 32,
    paragraph: bool = True,
) -> list[DocumentChunk]:
    if isinstance(lines, str):
        lines = lines.splitlines(keepends=True)
    stop = len(lines) if end is None else end
    return document_parser._pack(
        lines,
        start,
        stop,
        heading,
        code=set(code or ()),
        table=set(table or ()),
        heading_lines=set(heading_lines or ()),
        max_chars=max_chars,
        paragraph=paragraph,
    )


def _fields(chunks: list[DocumentChunk]) -> list[tuple[str, str, int, int, str]]:
    return [
        (chunk.text, chunk.heading, chunk.line_start, chunk.line_end, chunk.kind)
        for chunk in chunks
    ]


def test_empty_or_blank_only_range_packs_to_nothing() -> None:
    assert _pack(["one\n", "two\n"], start=1, end=1) == []
    assert _pack([" \n", "\t\n"], paragraph=True, max_chars=8) == []
    assert _pack([" \n", "\t\n"], paragraph=False, max_chars=1) == []


def test_paragraph_mode_merges_blank_lines_into_the_previous_block() -> None:
    chunks = _pack("first\n\n\nsecond\n", max_chars=64, paragraph=True)

    assert len(chunks) == 1
    assert chunks[0].text == "first\n\n\nsecond"
    assert chunks[0].line_start == 1
    assert chunks[0].line_end == 4
    assert chunks[0].kind == "prose"

    tight = _pack("aa\n\n\nbb\n", max_chars=2, paragraph=True)
    assert [chunk.text for chunk in tight] == ["aa", "bb"]
    assert all(chunk.text.strip() for chunk in tight)


def test_paragraph_mode_keeps_code_and_table_atoms_whole_across_blank_lines() -> None:
    code_chunks = _pack(
        ["```\n", "\n", "```\n"],
        code={0, 1, 2},
        max_chars=3,
        paragraph=True,
    )
    assert len(code_chunks) == 1
    assert code_chunks[0].text == "```\n\n```"
    assert code_chunks[0].kind == "code"
    assert (code_chunks[0].line_start, code_chunks[0].line_end) == (1, 3)

    table_chunks = _pack(
        ["| a |\n", "\n", "| b |\n"],
        table={0, 1, 2},
        max_chars=4,
        paragraph=True,
    )
    assert len(table_chunks) == 1
    assert table_chunks[0].text == "| a |\n\n| b |"
    assert table_chunks[0].kind == "table"
    assert (table_chunks[0].line_start, table_chunks[0].line_end) == (1, 3)


def test_fixed_mode_keeps_one_normal_line_per_atom_and_groups_code_and_table() -> None:
    chunks = _pack("甲行\n乙行\n丙行\n", max_chars=4, paragraph=False)
    assert [chunk.text for chunk in chunks] == ["甲行", "乙行", "丙行"]
    assert [chunk.kind for chunk in chunks] == ["prose", "prose", "prose"]
    assert [(chunk.line_start, chunk.line_end) for chunk in chunks] == [(1, 1), (2, 2), (3, 3)]

    code_chunks = _pack(
        ["```\n", "x\n", "```\n"],
        code={0, 1, 2},
        max_chars=2,
        paragraph=False,
    )
    assert len(code_chunks) == 1
    assert code_chunks[0].text == "```\nx\n```"
    assert code_chunks[0].kind == "code"

    table_chunks = _pack(
        ["|a|\n", "|b|\n"],
        table={0, 1},
        max_chars=1,
        paragraph=False,
    )
    assert len(table_chunks) == 1
    assert table_chunks[0].text == "|a|\n|b|"
    assert table_chunks[0].kind == "table"


@pytest.mark.parametrize("max_chars", [0, -3])
def test_non_positive_max_chars_splits_prose_into_single_characters(max_chars: int) -> None:
    chunks = _pack("abcd\n", max_chars=max_chars, paragraph=True)

    assert [chunk.text for chunk in chunks] == ["a", "b", "c", "d"]
    assert all(chunk.kind == "prose" for chunk in chunks)
    assert all((chunk.line_start, chunk.line_end) == (1, 1) for chunk in chunks)


def test_oversized_code_and_table_stay_whole() -> None:
    code_text = "```\n" + "x" * 20 + "\n```"
    code_lines = ["```\n", "x" * 20 + "\n", "```\n"]
    code_chunks = _pack(code_lines, code={0, 1, 2}, max_chars=5, paragraph=True)
    assert len(code_chunks) == 1
    assert code_chunks[0].text == code_text
    assert code_chunks[0].kind == "code"
    assert (code_chunks[0].line_start, code_chunks[0].line_end) == (1, 3)

    table_lines = ["|a|\n", "|bb|\n"]
    table_chunks = _pack(table_lines, table={0, 1}, max_chars=2, paragraph=False)
    assert len(table_chunks) == 1
    assert table_chunks[0].text == "|a|\n|bb|"
    assert table_chunks[0].kind == "table"
    assert (table_chunks[0].line_start, table_chunks[0].line_end) == (1, 2)


def test_oversized_prose_is_cut_by_characters_with_the_atom_line_span() -> None:
    source = "一二三\n四五六"
    chunks = _pack(["一二三\n", "四五六\n"], max_chars=2, paragraph=True)

    assert all(chunk.kind == "prose" for chunk in chunks)
    assert all((chunk.line_start, chunk.line_end) == (1, 2) for chunk in chunks)
    assert all(len(chunk.text) <= 2 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == source


def test_adjacent_atoms_merge_only_while_they_fit_max_chars() -> None:
    lines = ["aaaa\n", "\n", "bbbb\n"]

    merged = _pack(lines, max_chars=10, paragraph=True)
    assert [chunk.text for chunk in merged] == ["aaaa\n\nbbbb"]
    assert (merged[0].line_start, merged[0].line_end) == (1, 3)

    split = _pack(lines, max_chars=9, paragraph=True)
    assert [chunk.text for chunk in split] == ["aaaa", "bbbb"]
    assert [(chunk.line_start, chunk.line_end) for chunk in split] == [(1, 2), (3, 3)]


def test_heading_only_chunk_has_heading_kind() -> None:
    chunks = _pack(
        "# 标题\n### 二级\n",
        heading_lines={0, 1},
        heading="标题",
        max_chars=32,
    )

    assert len(chunks) == 1
    assert chunks[0].kind == "heading"
    assert chunks[0].text == "# 标题\n### 二级"
    assert chunks[0].heading == "标题"


def test_chunk_text_trims_edges_but_keeps_inner_spaces() -> None:
    chunks = _pack(["  hello   world  \n"], max_chars=32, paragraph=False)

    assert [chunk.text for chunk in chunks] == ["hello   world"]


def test_native_pack_matches_legacy_for_both_paragraph_modes() -> None:
    lines, code, table, headings = document_parser._structure(SAMPLE)
    heading_lines = {line for line, _label in headings}
    assert lines and code and table and heading_lines

    ranges = [(0, len(lines))]
    if headings:
        ranges.append((headings[0][0], len(lines)))
    if len(lines) > 6:
        ranges.append((0, 6))

    for start, end in ranges:
        for heading in ("", "安装"):
            for paragraph in (True, False):
                for max_chars in (0, 4, 8, 16, 32, 4000):
                    native = _pack(
                        lines,
                        start=start,
                        end=end,
                        heading=heading,
                        code=code,
                        table=table,
                        heading_lines=heading_lines,
                        max_chars=max_chars,
                        paragraph=paragraph,
                    )
                    legacy = document_pack_legacy._pack(
                        lines,
                        start,
                        end,
                        heading,
                        code=code,
                        table=table,
                        heading_lines=heading_lines,
                        max_chars=max_chars,
                        paragraph=paragraph,
                    )
                    assert _fields(native) == _fields(legacy), (
                        start,
                        end,
                        heading,
                        paragraph,
                        max_chars,
                    )
