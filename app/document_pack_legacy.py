"""Obsolete Python packing for document chunks.

Product parsing calls ``ai_memory_document.pack``. This module stays so tests
can compare the extension with the old rules. Do not call it from ingest.
"""

from __future__ import annotations


def _span_text(lines: list[str], start: int, end: int) -> str:
    return "".join(lines[start:end]).strip()


def _kind(start: int, end: int, code: set[int], table: set[int], heading_lines: set[int]) -> str:
    indexes = range(start, end)
    if start < end and all(index in code for index in indexes):
        return "code"
    if start < end and all(index in table for index in indexes):
        return "table"
    if start < end and all(index in heading_lines for index in indexes):
        return "heading"
    return "prose"


def _paragraph_atoms(
    lines: list[str], start: int, end: int, protected: set[int]
) -> list[tuple[int, int, bool]]:
    atoms: list[tuple[int, int, bool]] = []
    index = start
    while index < end:
        if index in protected:
            nxt = index + 1
            while nxt < end and nxt in protected:
                nxt += 1
            atoms.append((index, nxt, True))
            index = nxt
            continue
        nxt = index
        while nxt < end and nxt not in protected:
            if lines[nxt].strip() == "" and nxt > index:
                nxt += 1
                break
            nxt += 1
        atoms.append((index, nxt, False))
        index = nxt
    return atoms


def _line_atoms(start: int, end: int, protected: set[int]) -> list[tuple[int, int, bool]]:
    atoms: list[tuple[int, int, bool]] = []
    index = start
    while index < end:
        if index in protected:
            nxt = index + 1
            while nxt < end and nxt in protected:
                nxt += 1
            atoms.append((index, nxt, True))
            index = nxt
            continue
        atoms.append((index, index + 1, False))
        index += 1
    return atoms


def _hard_pieces(text: str, max_chars: int) -> list[str]:
    limit = max(1, max_chars)
    return [text[offset : offset + limit] for offset in range(0, len(text), limit)]


def _pack(
    lines: list[str],
    start: int,
    end: int,
    heading: str,
    *,
    code: set[int],
    table: set[int],
    heading_lines: set[int],
    max_chars: int,
    paragraph: bool,
) -> list:
    from app.document_parser import DocumentChunk

    protected = code | table
    atoms = (
        _paragraph_atoms(lines, start, end, protected)
        if paragraph
        else _line_atoms(start, end, protected)
    )
    chunks: list[DocumentChunk] = []
    buf: tuple[int, int] | None = None

    def flush() -> None:
        nonlocal buf
        if buf is None:
            return
        text = _span_text(lines, buf[0], buf[1])
        if text:
            chunks.append(
                DocumentChunk(
                    text=text,
                    heading=heading,
                    line_start=buf[0] + 1,
                    line_end=buf[1],
                    kind=_kind(buf[0], buf[1], code, table, heading_lines),
                )
            )
        buf = None

    for atom_start, atom_end, protected_atom in atoms:
        piece = _span_text(lines, atom_start, atom_end)
        if not piece:
            continue
        if protected_atom and len(piece) > max_chars:
            flush()
            chunks.append(
                DocumentChunk(
                    text=piece,
                    heading=heading,
                    line_start=atom_start + 1,
                    line_end=atom_end,
                    kind=_kind(atom_start, atom_end, code, table, heading_lines),
                )
            )
            continue
        if not protected_atom and len(piece) > max_chars:
            flush()
            for part in _hard_pieces(piece, max_chars):
                chunks.append(
                    DocumentChunk(
                        text=part,
                        heading=heading,
                        line_start=atom_start + 1,
                        line_end=atom_end,
                        kind="prose",
                    )
                )
            continue
        if buf is None:
            buf = (atom_start, atom_end)
            continue
        joined = _span_text(lines, buf[0], atom_end)
        if len(joined) > max_chars:
            flush()
            buf = (atom_start, atom_end)
            continue
        buf = (buf[0], atom_end)
    flush()
    return chunks
