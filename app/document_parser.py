"""Markdown chunking strategies and the directory they read.

The active strategy and directory are process-wide. `parse` and `list_markdown`
copy them at entry, so a later switch does not affect a scan already running.
Chunk text is the original wording; only surrounding whitespace is removed,
which is what the memory store does on write.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

STRATEGIES: tuple[tuple[str, str], ...] = (
    ("heading", "按标题"),
    ("fixed", "定长"),
    ("code-aware", "避开代码块"),
)
STRATEGY_VALUES: tuple[str, ...] = tuple(value for value, _label in STRATEGIES)
RUN_MODES: tuple[tuple[str, str], ...] = (
    ("now", "立即执行"),
    ("daily", "定时执行"),
    ("once", "执行一次"),
)
RUN_MODE_VALUES: tuple[str, ...] = tuple(value for value, _label in RUN_MODES)
DEFAULT_STRATEGY = "heading"
DEFAULT_SUFFIXES: tuple[str, ...] = ("md",)
_REF_LIMIT = 256
_SUFFIX_TOKEN = re.compile(r"^[a-z0-9]{1,16}$")
_SUFFIX_SPLIT = re.compile(r"[\s,，;；]+")


class ParserError(ValueError):
    """The directory or strategy cannot be used."""


@dataclass(frozen=True)
class DocumentChunk:
    """One verbatim slice of a Markdown document."""

    text: str
    heading: str = ""
    line_start: int = 0
    line_end: int = 0
    kind: str = "prose"  # prose | code | table | heading
    ordinal: int = 1

    @property
    def ref_suffix(self) -> str:
        return f"{self.heading}#{self.ordinal}"


class DocumentParser(Protocol):
    name: str

    def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
        """Split one document. `max_chars` bounds prose; a code block or table stays whole."""


def _markdown():
    from markdown_it import MarkdownIt
    from mdit_py_plugins.footnote import footnote_plugin
    from mdit_py_plugins.tasklists import tasklists_plugin

    parser = MarkdownIt("commonmark", {"html": False})
    parser.enable("table")
    parser.use(footnote_plugin)
    parser.use(tasklists_plugin)
    return parser


_markdown_parser = None
_markdown_lock = threading.Lock()


def _tokens(text: str):
    global _markdown_parser
    with _markdown_lock:
        if _markdown_parser is None:
            _markdown_parser = _markdown()
        return _markdown_parser.parse(text or "")


def _heading_label(raw: str) -> str:
    text = raw.strip()
    if text.startswith("#"):
        text = text.lstrip("#").strip()
    return text.replace("\n", " ")


def _structure(
    text: str,
) -> tuple[list[str], set[int], set[int], list[tuple[int, str]]]:
    lines = text.splitlines(keepends=True)
    code: set[int] = set()
    table: set[int] = set()
    headings: list[tuple[int, str]] = []
    for token in _tokens(text):
        span = token.map
        if token.type == "fence" and span:
            code.update(range(span[0], span[1]))
        elif token.type == "table_open" and span:
            table.update(range(span[0], span[1]))
        elif token.type == "heading_open" and span:
            line = span[0]
            raw = lines[line] if line < len(lines) else ""
            headings.append((line, _heading_label(raw)))
    return lines, code, table, headings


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
) -> list[DocumentChunk]:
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


def _number(chunks: Iterable[DocumentChunk]) -> list[DocumentChunk]:
    counts: dict[str, int] = {}
    numbered: list[DocumentChunk] = []
    for chunk in chunks:
        counts[chunk.heading] = counts.get(chunk.heading, 0) + 1
        numbered.append(
            DocumentChunk(
                text=chunk.text,
                heading=chunk.heading,
                line_start=chunk.line_start,
                line_end=chunk.line_end,
                kind=chunk.kind,
                ordinal=counts[chunk.heading],
            )
        )
    return numbered


def _heading_at(line: int, headings: list[tuple[int, str]]) -> str:
    current = ""
    for index, label in headings:
        if index <= line:
            current = label
            continue
        break
    return current


class HeadingParser:
    name = "heading"

    def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
        lines, code, table, headings = _structure(text)
        limit = len(lines)
        if not headings:
            sections = [(0, limit, "")]
        else:
            sections = []
            if headings[0][0] > 0:
                sections.append((0, headings[0][0], ""))
            for index, (line, label) in enumerate(headings):
                nxt = headings[index + 1][0] if index + 1 < len(headings) else limit
                sections.append((line, nxt, label))
        heading_lines = {line for line, _label in headings}
        chunks: list[DocumentChunk] = []
        for start, end, label in sections:
            chunks.extend(
                _pack(
                    lines,
                    start,
                    end,
                    label,
                    code=code,
                    table=table,
                    heading_lines=heading_lines,
                    max_chars=max_chars,
                    paragraph=True,
                )
            )
        return _number(chunks)


class FixedParser:
    name = "fixed"

    def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
        return _window(text, max_chars, paragraph=False)


class CodeAwareParser:
    name = "code-aware"

    def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
        return _window(text, max_chars, paragraph=True)


def _window(text: str, max_chars: int, *, paragraph: bool) -> list[DocumentChunk]:
    lines, code, table, headings = _structure(text)
    if not lines:
        return []
    heading_lines = {line for line, _label in headings}
    packed = _pack(
        lines,
        0,
        len(lines),
        "",
        code=code,
        table=table,
        heading_lines=heading_lines,
        max_chars=max_chars,
        paragraph=paragraph,
    )
    labeled = [
        DocumentChunk(
            text=chunk.text,
            heading=_heading_at(chunk.line_start - 1, headings),
            line_start=chunk.line_start,
            line_end=chunk.line_end,
            kind=chunk.kind,
        )
        for chunk in packed
    ]
    return _number(labeled)


def provenance_ref(relative: str, chunk: DocumentChunk) -> str:
    """Stable key `path#heading#ordinal`. Empty heading yields `path##ordinal`."""
    path = relative.strip().replace("\\", "/").lstrip("/")
    return f"{path}#{chunk.heading}#{chunk.ordinal}"


def ref_too_long(ref: str) -> bool:
    return len(ref) > _REF_LIMIT


def validate_doc_dir(value: str) -> Path:
    """Absolute, existing, readable directory. Symlinks are resolved by the caller."""
    text = (value or "").strip()
    path = Path(text)
    if not text or not path.is_absolute():
        raise ParserError("文档目录必须是绝对路径")
    if not path.is_dir():
        raise ParserError("文档目录不存在")
    if not os.access(path, os.R_OK | os.X_OK):
        raise ParserError("文档目录无法读取")
    return path


class MarkdownFile:
    """One Markdown file inside the document directory, not yet read."""

    __slots__ = ("relative", "path", "mtime_ns")

    def __init__(self, relative: str, path: Path, mtime_ns: int) -> None:
        self.relative = relative
        self.path = path
        self.mtime_ns = mtime_ns


def normalize_suffixes(value: str | None) -> tuple[str, ...]:
    """Turn `md, txt` into `("md", "txt")`. Empty means markdown."""
    text = (value or "").strip().lower()
    if not text:
        return DEFAULT_SUFFIXES
    found: list[str] = []
    for part in _SUFFIX_SPLIT.split(text):
        token = part.strip().lstrip(".")
        if not token:
            continue
        if not _SUFFIX_TOKEN.fullmatch(token):
            raise ParserError("文件类型要写成 md 或 md,txt")
        if token not in found:
            found.append(token)
    if not found or len(found) > 12:
        raise ParserError("文件类型要写成 md 或 md,txt")
    return tuple(found)


def suffix_tails(suffixes: Iterable[str] | None = None) -> tuple[str, ...]:
    """Filename endings used by a scan. Missing means `.md`."""
    if suffixes is None:
        chosen = DEFAULT_SUFFIXES
    else:
        chosen = tuple(item.strip().lstrip(".").lower() for item in suffixes if item.strip())
        if not chosen:
            chosen = DEFAULT_SUFFIXES
    return tuple(f".{item}" for item in chosen)


def iter_markdown(
    root: Path, suffixes: Iterable[str] | None = None
) -> tuple[list[MarkdownFile], list[tuple[str, str]]]:
    """List configured suffixes under `root` and record each file's `st_mtime_ns`.

    Returns `(files, skipped)`. File text is not read. A symlink whose target
    leaves `root` is skipped. `mtime_ns` is the resolved file's timestamp.
    `suffixes` is None, or empty, when the scan should keep the default `.md`.
    """
    base = root.resolve()
    allowed = suffix_tails(suffixes)
    files: list[MarkdownFile] = []
    skipped: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            name for name in dirnames if name != ".git" and not (current / name).is_symlink()
        ]
        for name in sorted(filenames):
            if not name.lower().endswith(allowed):
                continue
            path = current / name
            relative = path.relative_to(root).as_posix()
            try:
                real = path.resolve()
                real.relative_to(base)
            except OSError, ValueError:
                skipped.append((relative, "路径越界"))
                continue
            if not real.is_file():
                skipped.append((relative, "无法读取"))
                continue
            try:
                mtime_ns = real.stat().st_mtime_ns
            except OSError:
                skipped.append((relative, "无法读取"))
                continue
            files.append(MarkdownFile(relative, real, mtime_ns))
    files.sort(key=lambda item: item.relative)
    return files, skipped


def list_markdown(
    root: Path, suffixes: Iterable[str] | None = None
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Read the configured suffixes under `root`.

    Returns `(files, skipped)`. Each file is `(relative posix path, text)`.
    A symlink whose target leaves `root` is skipped and not read.
    `suffixes` is None when the scan should keep the default `.md`.
    """
    entries, skipped = iter_markdown(root, suffixes)
    files: list[tuple[str, str]] = []
    for entry in entries:
        try:
            text = entry.path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            skipped.append((entry.relative, "无法读取"))
            continue
        files.append((entry.relative, text))
    return files, skipped


class _Registry:
    def __init__(self) -> None:
        self._parsers: dict[str, DocumentParser] = {}
        self._order: list[str] = []
        self._active = DEFAULT_STRATEGY
        self._doc_dir: Path | None = None
        self._suffixes = DEFAULT_SUFFIXES
        self._lock = threading.Lock()

    def register(self, parser: DocumentParser) -> None:
        with self._lock:
            if parser.name not in self._parsers:
                self._order.append(parser.name)
            self._parsers[parser.name] = parser

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._order)

    def active_name(self) -> str:
        with self._lock:
            return self._active

    def doc_dir(self) -> Path | None:
        with self._lock:
            return self._doc_dir

    def set_active(self, name: str) -> None:
        with self._lock:
            if name not in self._parsers:
                raise ParserError("文档解析策略无效")
            self._active = name

    def set_doc_dir(self, path: str) -> None:
        directory = validate_doc_dir(path)
        with self._lock:
            self._doc_dir = directory

    def clear_doc_dir(self) -> None:
        with self._lock:
            self._doc_dir = None

    def suffixes(self) -> tuple[str, ...]:
        with self._lock:
            return self._suffixes

    def set_suffixes(self, value: str | None) -> None:
        parsed = normalize_suffixes(value)
        with self._lock:
            self._suffixes = parsed

    def parse(self, text: str, max_chars: int) -> list[DocumentChunk]:
        with self._lock:
            parser = self._parsers.get(self._active)
        if parser is None:
            raise ParserError("文档解析策略无效")
        return parser.parse(text, max_chars)

    def by_name(self, name: str) -> DocumentParser:
        with self._lock:
            parser = self._parsers.get(name)
        if parser is None:
            raise ParserError("文档解析策略无效")
        return parser

    def snapshot(self) -> tuple[DocumentParser, Path]:
        """Strategy object and directory for one scan."""
        with self._lock:
            parser = self._parsers.get(self._active)
            directory = self._doc_dir
            name = self._active
        if parser is None:
            raise ParserError("文档解析策略无效")
        if directory is None:
            raise ParserError("还没有配置文档目录")
        if parser.name != name:
            raise ParserError("文档解析策略无效")
        return parser, directory


_registry = _Registry()


def register(parser: DocumentParser) -> None:
    _registry.register(parser)


def names() -> tuple[str, ...]:
    return _registry.names()


def active_name() -> str:
    return _registry.active_name()


def doc_dir() -> Path | None:
    return _registry.doc_dir()


def set_active(name: str) -> None:
    ensure_registered()
    _registry.set_active(name)


def set_doc_dir(path: str) -> None:
    _registry.set_doc_dir(path)


def clear_doc_dir() -> None:
    _registry.clear_doc_dir()


def suffixes() -> tuple[str, ...]:
    return _registry.suffixes()


def set_suffixes(value: str | None) -> None:
    _registry.set_suffixes(value)


def parse(text: str, max_chars: int = 4000) -> list[DocumentChunk]:
    ensure_registered()
    return _registry.parse(text, max_chars)


def snapshot() -> tuple[DocumentParser, Path]:
    ensure_registered()
    return _registry.snapshot()


def by_name(name: str) -> DocumentParser:
    ensure_registered()
    return _registry.by_name(name)


def ensure_registered() -> None:
    if _registry.names():
        return
    for parser in (HeadingParser(), FixedParser(), CodeAwareParser()):
        register(parser)


def bootstrap() -> None:
    """Register built-ins and apply the parser environment when it is valid."""
    ensure_registered()
    strategy = os.getenv("AI_MEMORY_DOC_PARSER", "").strip() or DEFAULT_STRATEGY
    if strategy in names():
        set_active(strategy)
    try:
        set_suffixes(os.getenv("AI_MEMORY_DOC_SUFFIXES", ""))
    except ParserError:
        set_suffixes("")
    directory = os.getenv("AI_MEMORY_DOC_DIR", "").strip()
    if not directory:
        return
    try:
        set_doc_dir(directory)
    except ParserError:
        return
