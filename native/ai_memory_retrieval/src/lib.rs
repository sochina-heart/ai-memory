//! Tokenization, BM25, MMR, cosine, and token Jaccard.
//! Posting lists stay in this extension.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::PyModule;

const fn is_cjk(ch: char) -> bool {
    matches!(
        ch,
        '\u{4e00}'..='\u{9fff}' | '\u{3040}'..='\u{30ff}' | '\u{ac00}'..='\u{d7af}'
    )
}

fn is_ident_char(ch: char) -> bool {
    ch.is_ascii_alphanumeric() || ch == '_'
}

fn is_sep(ch: char) -> bool {
    matches!(ch, '.' | '-' | '/' | ':')
}

fn is_stopword(word: &str) -> bool {
    matches!(
        word,
        "the"
            | "a"
            | "an"
            | "and"
            | "or"
            | "of"
            | "to"
            | "in"
            | "on"
            | "for"
            | "is"
            | "are"
            | "be"
            | "with"
            | "at"
            | "by"
            | "from"
            | "as"
            | "that"
            | "this"
            | "it"
            | "其"
            | "的"
            | "了"
            | "和"
            | "与"
            | "在"
            | "是"
            | "有"
            | "用"
            | "个"
            | "中"
            | "对"
            | "为"
    )
}

fn split_seps(piece: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    for ch in piece.chars() {
        if is_sep(ch) {
            parts.push(std::mem::take(&mut current));
        } else {
            current.push(ch);
        }
    }
    parts.push(current);
    parts
}

fn push_bigrams(chars: &[char], start: usize, end: usize, tokens: &mut Vec<String>) {
    if end.saturating_sub(start) < 2 {
        return;
    }
    for index in start..end - 1 {
        tokens.push(chars[index..=index + 1].iter().collect());
    }
}

fn tokenize_text(text: &str, cjk_unigram: bool) -> Vec<String> {
    if text.is_empty() {
        return Vec::new();
    }
    let lowered = text.to_lowercase();
    let chars: Vec<char> = lowered.chars().collect();
    let mut tokens = Vec::new();
    let mut index = 0;
    while index < chars.len() {
        if is_ident_char(chars[index]) {
            let start = index;
            index += 1;
            while index < chars.len() && is_ident_char(chars[index]) {
                index += 1;
            }
            while index < chars.len() && is_sep(chars[index]) {
                let sep_at = index;
                index += 1;
                if index < chars.len() && is_ident_char(chars[index]) {
                    index += 1;
                    while index < chars.len() && is_ident_char(chars[index]) {
                        index += 1;
                    }
                } else {
                    index = sep_at;
                    break;
                }
            }
            let piece: String = chars[start..index].iter().collect();
            if piece.chars().count() >= 2 && !is_stopword(&piece) {
                tokens.push(piece.clone());
            }
            let parts = split_seps(&piece);
            if parts.len() > 1 {
                tokens.extend(
                    parts
                        .into_iter()
                        .filter(|part| part.chars().count() >= 2 && !is_stopword(part)),
                );
            }
            continue;
        }
        if is_cjk(chars[index]) {
            if cjk_unigram {
                let piece = chars[index].to_string();
                if !is_stopword(&piece) {
                    tokens.push(piece);
                }
            }
            index += 1;
            continue;
        }
        index += 1;
    }

    let mut run_start: Option<usize> = None;
    for (cursor, ch) in chars.iter().enumerate() {
        if is_cjk(*ch) {
            if run_start.is_none() {
                run_start = Some(cursor);
            }
            continue;
        }
        if let Some(start) = run_start.take() {
            push_bigrams(&chars, start, cursor, &mut tokens);
        }
    }
    if let Some(start) = run_start {
        push_bigrams(&chars, start, chars.len(), &mut tokens);
    }
    tokens
}

fn term_counts(tokens: &[String]) -> Vec<(&str, u32)> {
    let mut order = Vec::new();
    let mut counts: HashMap<&str, u32> = HashMap::new();
    for token in tokens {
        let count = counts.entry(token.as_str()).or_insert(0);
        if *count == 0 {
            order.push(token.as_str());
        }
        *count += 1;
    }
    order.into_iter().map(|term| (term, counts[term])).collect()
}

fn drop_doc(
    postings: &mut HashMap<String, Arc<Vec<(String, u32)>>>,
    doc_id: &str,
    tokens: &[String],
) {
    let mut seen = HashSet::new();
    for term in tokens {
        if !seen.insert(term.as_str()) {
            continue;
        }
        let Some(pairs) = postings.get(term) else {
            continue;
        };
        if !pairs.iter().any(|(id, _)| id == doc_id) {
            continue;
        }
        let kept: Vec<(String, u32)> = pairs
            .iter()
            .filter(|(id, _)| id != doc_id)
            .cloned()
            .collect();
        if kept.is_empty() {
            postings.remove(term);
        } else {
            postings.insert(term.clone(), Arc::new(kept));
        }
    }
}

#[pyclass(frozen)]
struct BM25Index {
    doc_tokens: HashMap<String, Vec<String>>,
    postings: HashMap<String, Arc<Vec<(String, u32)>>>,
    idf: HashMap<String, f64>,
    norm: HashMap<String, f64>,
    n: usize,
    k1: f64,
    b: f64,
}

impl BM25Index {
    fn finalize(
        doc_tokens: HashMap<String, Vec<String>>,
        mut postings: HashMap<String, Arc<Vec<(String, u32)>>>,
        k1: f64,
        b: f64,
    ) -> Self {
        let n = doc_tokens.len();
        let mut total = 0.0;
        let mut doc_len = HashMap::with_capacity(n);
        for (doc_id, tokens) in &doc_tokens {
            let length = (tokens.len().max(1)) as f64;
            total += length;
            doc_len.insert(doc_id.clone(), length);
        }
        let avg_len = if n == 0 { 1.0 } else { total / n as f64 };
        postings.retain(|_, pairs| !pairs.is_empty());
        let n_f = n as f64;
        let mut idf = HashMap::with_capacity(postings.len());
        for (term, pairs) in &postings {
            let freq = pairs.len() as f64;
            idf.insert(term.clone(), (1.0 + (n_f - freq + 0.5) / (freq + 0.5)).ln());
        }
        let mut norm = HashMap::with_capacity(n);
        for (doc_id, length) in &doc_len {
            norm.insert(doc_id.clone(), k1 * (1.0 - b + b * (length / avg_len)));
        }
        Self {
            doc_tokens,
            postings,
            idf,
            norm,
            n,
            k1,
            b,
        }
    }

    fn build(docs: HashMap<String, Vec<String>>, k1: f64, b: f64) -> Self {
        let mut doc_tokens = HashMap::with_capacity(docs.len());
        let mut postings: HashMap<String, Vec<(String, u32)>> = HashMap::new();
        for (doc_id, tokens) in docs {
            for (term, tf) in term_counts(&tokens) {
                postings
                    .entry(term.to_string())
                    .or_default()
                    .push((doc_id.clone(), tf));
            }
            doc_tokens.insert(doc_id, tokens);
        }
        let postings = postings
            .into_iter()
            .map(|(term, pairs)| (term, Arc::new(pairs)))
            .collect();
        Self::finalize(doc_tokens, postings, k1, b)
    }

    fn score_query(&self, query_tokens: &[String]) -> HashMap<String, f64> {
        let mut accumulated = HashMap::new();
        if self.n == 0 {
            return accumulated;
        }
        let mut seen = HashSet::new();
        for term in query_tokens {
            if !seen.insert(term.as_str()) {
                continue;
            }
            let Some(weight) = self.idf.get(term.as_str()) else {
                continue;
            };
            let Some(pairs) = self.postings.get(term.as_str()) else {
                continue;
            };
            for (doc_id, tf) in pairs.iter() {
                let denom = f64::from(*tf) + self.norm[doc_id];
                let add = weight * f64::from(*tf) * (self.k1 + 1.0) / denom;
                *accumulated.entry(doc_id.clone()).or_insert(0.0) += add;
            }
        }
        accumulated
    }

    fn same_tokens(&self, doc_id: &str, tokens: &[String]) -> bool {
        self.doc_tokens
            .get(doc_id)
            .is_some_and(|had| had.as_slice() == tokens)
    }

    fn upsert(&self, doc_id: String, new_tokens: Vec<String>) -> Self {
        let mut doc_tokens = self.doc_tokens.clone();
        let previous = doc_tokens.insert(doc_id.clone(), new_tokens.clone());
        let mut postings = self.postings.clone();
        if let Some(prev) = &previous {
            drop_doc(&mut postings, &doc_id, prev);
        }
        for (term, tf) in term_counts(&new_tokens) {
            let mut list = match postings.get(term) {
                Some(existing) => existing.as_ref().clone(),
                None => Vec::new(),
            };
            list.push((doc_id.clone(), tf));
            postings.insert(term.to_string(), Arc::new(list));
        }
        Self::finalize(doc_tokens, postings, self.k1, self.b)
    }

    fn without(&self, doc_id: &str) -> Option<Self> {
        let previous = self.doc_tokens.get(doc_id)?.clone();
        let mut doc_tokens = self.doc_tokens.clone();
        doc_tokens.remove(doc_id);
        let mut postings = self.postings.clone();
        drop_doc(&mut postings, doc_id, &previous);
        Some(Self::finalize(doc_tokens, postings, self.k1, self.b))
    }
}

#[pymethods]
impl BM25Index {
    #[new]
    #[pyo3(signature = (docs, k1=1.5, b=0.75))]
    fn new(py: Python<'_>, docs: HashMap<String, Vec<String>>, k1: f64, b: f64) -> Self {
        py.detach(move || Self::build(docs, k1, b))
    }

    #[getter]
    fn n(&self) -> usize {
        self.n
    }

    fn with_upsert(
        slf: Py<Self>,
        py: Python<'_>,
        doc_id: String,
        tokens: Vec<String>,
    ) -> PyResult<Py<Self>> {
        if slf.borrow(py).same_tokens(&doc_id, &tokens) {
            return Ok(slf);
        }
        let next = slf.borrow(py).upsert(doc_id, tokens);
        Py::new(py, next)
    }

    fn with_remove(slf: Py<Self>, py: Python<'_>, doc_id: String) -> PyResult<Py<Self>> {
        let built = slf.borrow(py).without(&doc_id);
        match built {
            Some(index) => Py::new(py, index),
            None => Ok(slf),
        }
    }

    fn scores(&self, py: Python<'_>, query_tokens: Vec<String>) -> HashMap<String, f64> {
        py.detach(move || self.score_query(&query_tokens))
    }
}

fn token_jaccard_sets(left: &[String], right: &[String]) -> f64 {
    let left_set: HashSet<&str> = left.iter().map(String::as_str).collect();
    let right_set: HashSet<&str> = right.iter().map(String::as_str).collect();
    if left_set.is_empty() || right_set.is_empty() {
        return 0.0;
    }
    let overlap = left_set.intersection(&right_set).count() as f64;
    let union = left_set.union(&right_set).count() as f64;
    overlap / union
}

fn cosine_pair(left: &[f64], right: &[f64]) -> Option<f64> {
    if left.len() != right.len() || left.is_empty() {
        return None;
    }
    let mut dot = 0.0;
    let mut left_norm = 0.0;
    let mut right_norm = 0.0;
    for (left_value, right_value) in left.iter().zip(right) {
        dot += left_value * right_value;
        left_norm += left_value * left_value;
        right_norm += right_value * right_value;
    }
    if left_norm <= 0.0 || right_norm <= 0.0 {
        return None;
    }
    Some(dot / (left_norm * right_norm).sqrt())
}

fn unit_weight(value: f64) -> f64 {
    if value.is_nan() || value < 0.0 {
        0.0
    } else if value > 1.0 {
        1.0
    } else {
        value
    }
}

fn mmr_ids(
    ids: Vec<String>,
    scores: &HashMap<String, f64>,
    tokens: &HashMap<String, Vec<String>>,
    k: i64,
    lam: f64,
) -> Vec<String> {
    let mut ordered = Vec::new();
    let mut seen = HashSet::new();
    for id in ids {
        if seen.insert(id.clone()) {
            ordered.push(id);
        }
    }
    if k <= 0 || ordered.is_empty() {
        return Vec::new();
    }
    let keep = usize::try_from(k).unwrap_or(usize::MAX);
    let weight = unit_weight(lam);
    if weight >= 1.0 {
        ordered.sort_by(|left, right| {
            let right_score = scores.get(right).copied().unwrap_or(0.0);
            let left_score = scores.get(left).copied().unwrap_or(0.0);
            right_score.total_cmp(&left_score)
        });
        ordered.truncate(keep);
        return ordered;
    }
    let mut low = f64::INFINITY;
    let mut high = f64::NEG_INFINITY;
    for item in &ordered {
        let score = scores.get(item).copied().unwrap_or(0.0);
        low = low.min(score);
        high = high.max(score);
    }
    let span = high - low;
    let mut remaining = ordered;
    let mut selected = Vec::new();
    while !remaining.is_empty() && selected.len() < keep {
        let mut best_at = 0;
        let mut best_value: Option<f64> = None;
        for (index, item) in remaining.iter().enumerate() {
            let penalty = if selected.is_empty() {
                0.0
            } else {
                let mut highest: f64 = 0.0;
                for chosen in &selected {
                    let left = tokens.get(item).map(Vec::as_slice).unwrap_or(&[]);
                    let right = tokens.get(chosen).map(Vec::as_slice).unwrap_or(&[]);
                    highest = highest.max(token_jaccard_sets(left, right));
                }
                highest
            };
            let relevance = if span <= 0.0 {
                1.0
            } else {
                (scores.get(item).copied().unwrap_or(0.0) - low) / span
            };
            let value = weight * relevance - (1.0 - weight) * penalty;
            if best_value.is_none_or(|current| value > current) {
                best_value = Some(value);
                best_at = index;
            }
        }
        selected.push(remaining.remove(best_at));
    }
    selected
}

#[pyfunction]
#[pyo3(signature = (text, *, cjk_unigram=false))]
fn tokenize(py: Python<'_>, text: String, cjk_unigram: bool) -> Vec<String> {
    py.detach(move || tokenize_text(&text, cjk_unigram))
}

#[pyfunction]
fn token_jaccard(left: Vec<String>, right: Vec<String>) -> f64 {
    token_jaccard_sets(&left, &right)
}

#[pyfunction]
fn cosine_similarity(left: Vec<f64>, right: Vec<f64>) -> Option<f64> {
    cosine_pair(&left, &right)
}

#[pyfunction]
#[pyo3(signature = (ids, scores, tokens, k, *, lam=0.7))]
fn mmr_select(
    py: Python<'_>,
    ids: Vec<String>,
    scores: HashMap<String, f64>,
    tokens: HashMap<String, Vec<String>>,
    k: i64,
    lam: f64,
) -> Vec<String> {
    py.detach(move || mmr_ids(ids, &scores, &tokens, k, lam))
}

#[pymodule]
fn ai_memory_retrieval(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(tokenize, module)?)?;
    module.add_function(wrap_pyfunction!(token_jaccard, module)?)?;
    module.add_function(wrap_pyfunction!(cosine_similarity, module)?)?;
    module.add_function(wrap_pyfunction!(mmr_select, module)?)?;
    module.add_class::<BM25Index>()?;
    Ok(())
}
