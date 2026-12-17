//! Pack document lines into chunks. Markdown parsing stays in Python.

use std::collections::HashSet;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyModule;

fn is_py_space(ch: char) -> bool {
    matches!(
        ch,
        '\t' | '\n'
            | '\u{0b}'
            | '\u{0c}'
            | '\r'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{1f}'
            | ' '
            | '\u{85}'
            | '\u{a0}'
            | '\u{1680}'
            | '\u{2000}'
            ..='\u{200a}' | '\u{2028}' | '\u{2029}' | '\u{202f}' | '\u{205f}' | '\u{3000}'
    )
}

fn py_strip(text: &str) -> String {
    let trimmed = text.trim_matches(is_py_space);
    if trimmed.len() == text.len() {
        text.to_string()
    } else {
        trimmed.to_string()
    }
}

fn char_len(text: &str) -> i64 {
    text.chars().count() as i64
}

fn span_text(lines: &[String], start: usize, end: usize) -> String {
    let mut joined = String::new();
    for line in &lines[start..end] {
        joined.push_str(line);
    }
    py_strip(&joined)
}

fn kind(
    start: usize,
    end: usize,
    code: &HashSet<usize>,
    table: &HashSet<usize>,
    headings: &HashSet<usize>,
) -> &'static str {
    if start >= end {
        return "prose";
    }
    let all_in = |set: &HashSet<usize>| (start..end).all(|index| set.contains(&index));
    if all_in(code) {
        "code"
    } else if all_in(table) {
        "table"
    } else if all_in(headings) {
        "heading"
    } else {
        "prose"
    }
}

fn paragraph_atoms(
    lines: &[String],
    start: usize,
    end: usize,
    protected: &HashSet<usize>,
) -> Vec<(usize, usize, bool)> {
    let mut atoms = Vec::new();
    let mut index = start;
    while index < end {
        if protected.contains(&index) {
            let mut nxt = index + 1;
            while nxt < end && protected.contains(&nxt) {
                nxt += 1;
            }
            atoms.push((index, nxt, true));
            index = nxt;
            continue;
        }
        let mut nxt = index;
        while nxt < end && !protected.contains(&nxt) {
            if py_strip(&lines[nxt]).is_empty() && nxt > index {
                nxt += 1;
                break;
            }
            nxt += 1;
        }
        atoms.push((index, nxt, false));
        index = nxt;
    }
    atoms
}

fn line_atoms(start: usize, end: usize, protected: &HashSet<usize>) -> Vec<(usize, usize, bool)> {
    let mut atoms = Vec::new();
    let mut index = start;
    while index < end {
        if protected.contains(&index) {
            let mut nxt = index + 1;
            while nxt < end && protected.contains(&nxt) {
                nxt += 1;
            }
            atoms.push((index, nxt, true));
            index = nxt;
            continue;
        }
        atoms.push((index, index + 1, false));
        index += 1;
    }
    atoms
}

fn hard_pieces(text: &str, max_chars: i64) -> Vec<String> {
    let limit = max_chars.max(1) as usize;
    let chars: Vec<char> = text.chars().collect();
    let mut pieces = Vec::new();
    let mut offset = 0;
    while offset < chars.len() {
        let next = (offset + limit).min(chars.len());
        pieces.push(chars[offset..next].iter().collect());
        offset = next;
    }
    pieces
}

struct Chunk {
    text: String,
    line_start: i64,
    line_end: i64,
    kind: &'static str,
}

fn pack_lines(
    lines: &[String],
    start: usize,
    end: usize,
    code: &HashSet<usize>,
    table: &HashSet<usize>,
    headings: &HashSet<usize>,
    max_chars: i64,
    paragraph: bool,
) -> Vec<Chunk> {
    let mut protected = code.clone();
    protected.extend(table.iter().copied());
    let atoms = if paragraph {
        paragraph_atoms(lines, start, end, &protected)
    } else {
        line_atoms(start, end, &protected)
    };
    let mut chunks = Vec::new();
    let mut buf: Option<(usize, usize)> = None;

    let flush = |buf: &mut Option<(usize, usize)>, chunks: &mut Vec<Chunk>| {
        let Some((buf_start, buf_end)) = buf.take() else {
            return;
        };
        let text = span_text(lines, buf_start, buf_end);
        if text.is_empty() {
            return;
        }
        chunks.push(Chunk {
            text,
            line_start: buf_start as i64 + 1,
            line_end: buf_end as i64,
            kind: kind(buf_start, buf_end, code, table, headings),
        });
    };

    for (atom_start, atom_end, protected_atom) in atoms {
        let piece = span_text(lines, atom_start, atom_end);
        if piece.is_empty() {
            continue;
        }
        if protected_atom && char_len(&piece) > max_chars {
            flush(&mut buf, &mut chunks);
            chunks.push(Chunk {
                text: piece,
                line_start: atom_start as i64 + 1,
                line_end: atom_end as i64,
                kind: kind(atom_start, atom_end, code, table, headings),
            });
            continue;
        }
        if !protected_atom && char_len(&piece) > max_chars {
            flush(&mut buf, &mut chunks);
            for part in hard_pieces(&piece, max_chars) {
                chunks.push(Chunk {
                    text: part,
                    line_start: atom_start as i64 + 1,
                    line_end: atom_end as i64,
                    kind: "prose",
                });
            }
            continue;
        }
        if buf.is_none() {
            buf = Some((atom_start, atom_end));
            continue;
        }
        let Some((buf_start, _)) = buf else {
            continue;
        };
        let joined = span_text(lines, buf_start, atom_end);
        if char_len(&joined) > max_chars {
            flush(&mut buf, &mut chunks);
            buf = Some((atom_start, atom_end));
            continue;
        }
        buf = Some((buf_start, atom_end));
    }
    flush(&mut buf, &mut chunks);
    chunks
}

fn index_set(values: HashSet<i64>, limit: usize) -> HashSet<usize> {
    values
        .into_iter()
        .filter_map(|value| {
            if value < 0 || value as usize >= limit {
                None
            } else {
                Some(value as usize)
            }
        })
        .collect()
}

#[pyfunction]
#[pyo3(signature = (lines, start, end, heading, *, code, table, heading_lines, max_chars, paragraph))]
fn pack(
    py: Python<'_>,
    lines: Vec<String>,
    start: i64,
    end: i64,
    heading: String,
    code: HashSet<i64>,
    table: HashSet<i64>,
    heading_lines: HashSet<i64>,
    max_chars: i64,
    paragraph: bool,
) -> PyResult<Vec<(String, String, i64, i64, String)>> {
    if start < 0 || end < start || end > lines.len() as i64 {
        return Err(PyValueError::new_err("pack span is outside the line list"));
    }
    let code = index_set(code, lines.len());
    let table = index_set(table, lines.len());
    let headings = index_set(heading_lines, lines.len());
    let start = start as usize;
    let end = end as usize;
    let packed = py.detach(move || {
        pack_lines(
            &lines, start, end, &code, &table, &headings, max_chars, paragraph,
        )
    });
    Ok(packed
        .into_iter()
        .map(|chunk| {
            (
                chunk.text,
                heading.clone(),
                chunk.line_start,
                chunk.line_end,
                chunk.kind.to_string(),
            )
        })
        .collect())
}

#[pymodule]
fn ai_memory_document(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(pack, module)?)?;
    Ok(())
}
