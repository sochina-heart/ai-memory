import math

import pytest

from app import retrieval_legacy
from app.retrieval import BM25Index, cosine_similarity, mmr_select, token_jaccard, tokenize


def test_tokenize_preserves_and_splits_code_identifiers() -> None:
    tokens = tokenize("服务监听 192.0.2.10:8765，文件 app/ai_memory_mcp.py")

    assert "192.0.2.10:8765" in tokens
    assert "8765" in tokens
    assert "app/ai_memory_mcp.py" in tokens
    assert "ai_memory_mcp" in tokens


def test_tokenize_uses_cjk_bigrams_and_optional_unigrams() -> None:
    assert "混合" in tokenize("混合检索")
    assert "检索" in tokenize("混合检索")
    assert "混" not in tokenize("混合检索")
    assert "混" in tokenize("混合检索", cjk_unigram=True)


def test_tokenize_empty_text_returns_empty_list() -> None:
    assert tokenize("") == []
    assert tokenize("", cjk_unigram=True) == []


def test_tokenize_drops_stopwords() -> None:
    assert "the" not in tokenize("the")
    assert "的" not in tokenize("的", cjk_unigram=True)


def test_tokenize_keeps_underscore_inside_identifier() -> None:
    tokens = tokenize("a_b")

    assert "a_b" in tokens
    assert "a" not in tokens
    assert "b" not in tokens


def test_tokenize_requires_cjk_unigram_keyword() -> None:
    with pytest.raises(TypeError):
        tokenize("混合检索", True)  # type: ignore[misc]


def test_tokenize_matches_legacy_for_sample_texts() -> None:
    texts = [
        "服务监听 192.0.2.10:8765，文件 app/ai_memory_mcp.py",
        "混合检索",
        "",
        "the 的 a_b 和与",
        "TLS 8765",
        "Hello, World! foo-bar/baz.qux:123",
    ]

    for cjk_unigram in (False, True):
        for text in texts:
            assert tokenize(text, cjk_unigram=cjk_unigram) == retrieval_legacy.tokenize(
                text, cjk_unigram=cjk_unigram
            )


def test_bm25_prefers_document_with_more_query_terms() -> None:
    index = BM25Index(
        {
            "ports": tokenize("服务使用 8765 端口和 Qdrant"),
            "deployment": tokenize("部署前检查 TLS 和 8765 端口"),
            "other": tokenize("无关的普通说明"),
        }
    )

    scores = index.scores(tokenize("TLS 8765"))

    assert scores["deployment"] > scores["ports"] > 0
    assert "other" not in scores


def test_bm25_with_upsert_of_same_tokens_returns_same_object() -> None:
    base = BM25Index(
        {
            "a": tokenize("qdrant listens on 6333"),
            "b": tokenize("neo4j bolt on 7687"),
        }
    )

    assert base.with_upsert("a", tokenize("qdrant listens on 6333")) is base


def test_bm25_upsert_and_remove_update_count_and_keep_parent() -> None:
    base = BM25Index(
        {
            "a": tokenize("qdrant listens on 6333"),
            "b": tokenize("neo4j bolt on 7687"),
        }
    )
    parent_scores = base.scores(tokenize("qdrant"))

    updated = base.with_upsert("c", tokenize("redis distill queue"))

    assert base.n == 2
    assert updated.n == 3
    assert "c" in updated.scores(tokenize("redis"))
    assert base.scores(tokenize("qdrant")) == parent_scores

    removed = updated.with_remove("b")

    assert removed.n == 2
    assert "b" not in removed.scores(tokenize("neo4j"))
    assert updated.n == 3


def test_bm25_with_remove_missing_id_returns_same_object() -> None:
    base = BM25Index({"a": tokenize("qdrant listens on 6333")})

    assert base.with_remove("missing") is base


def test_bm25_empty_index_has_zero_docs_and_no_scores() -> None:
    index = BM25Index({})

    assert index.n == 0
    assert index.scores(tokenize("anything")) == {}


def test_bm25_matches_legacy_scores() -> None:
    docs = {
        "ports": tokenize("服务使用 8765 端口和 Qdrant"),
        "deployment": tokenize("部署前检查 TLS 和 8765 端口"),
        "other": tokenize("无关的普通说明"),
    }
    query = tokenize("TLS 8765 端口")
    current = BM25Index(docs)
    legacy = retrieval_legacy.BM25Index(docs)

    current_scores = current.scores(query)
    legacy_scores = legacy.scores(query)

    assert set(current_scores) == set(legacy_scores)
    for doc_id, expected in legacy_scores.items():
        assert math.isclose(current_scores[doc_id], expected)

def _close_or_none(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left is right
    return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)


def test_token_jaccard_matches_legacy_on_overlap_and_empty_sets() -> None:
    cases = [
        (["a", "b"], ["b", "c"]),
        (["a"], []),
        ([], ["a"]),
        ([], []),
        (["a", "a", "b"], ["a", "b", "b"]),
    ]
    for left, right in cases:
        expected = retrieval_legacy.token_jaccard(left, right)
        assert token_jaccard(left, right) == expected
        assert token_jaccard(right, left) == expected
    assert token_jaccard([], []) == 0.0
    assert token_jaccard(["a"], []) == 0.0


def test_cosine_similarity_matches_legacy_and_rejects_invalid_vectors() -> None:
    cases = [
        ([1.0, 0.0], [1.0, 0.0]),
        ([1.0, 0.0], [0.0, 1.0]),
        ([1.0, 0.0], [0.6, 0.8]),
        ([1.0, 0.0], [1.0, 0.0, 0.0]),
        ([], []),
        ([], [1.0]),
        ([0.0, 0.0], [1.0, 0.0]),
        ([1.0, 0.0], [0.0, 0.0]),
    ]
    for left, right in cases:
        expected = retrieval_legacy.cosine_similarity(left, right)
        actual = cosine_similarity(left, right)
        assert _close_or_none(actual, expected), (left, right, actual, expected)
    assert math.isclose(cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)
    assert math.isclose(cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0)
    assert cosine_similarity([1.0, 0.0], [1.0]) is None
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) is None
    assert cosine_similarity([], []) is None


_CASE_IDS = ["a", "b", "c"]
_CASE_SCORES = {"a": 0.2, "b": 0.9, "c": 0.5}
_CASE_TOKENS = {"a": ["one"], "b": ["two"], "c": ["three"]}


def test_mmr_lambda_one_matches_legacy_and_keeps_earlier_on_ties() -> None:
    ids = ["a", "b", "c", "d"]
    scores = {"a": 0.9, "b": 0.9, "c": 0.5, "d": 0.5}
    tokens = {"a": ["one"], "b": ["two"], "c": ["three"], "d": ["four"]}
    expected = retrieval_legacy.mmr_select(ids, scores, tokens, 4, lam=1.0)
    actual = mmr_select(ids, scores, tokens, 4, lam=1.0)
    assert actual == expected
    assert actual == ["a", "b", "c", "d"]


def test_mmr_lambda_point_seven_demotes_near_copy_like_legacy() -> None:
    copy = ["qdrant", "listens", "port", "6333", "nas"]
    other = ["nightly", "backup", "webdav"]
    ids = ["dup-a", "dup-b", "other"]
    scores = {"dup-a": 0.99, "dup-b": 0.981, "other": 0.98}
    tokens = {"dup-a": copy, "dup-b": [*copy, "box"], "other": other}
    expected = retrieval_legacy.mmr_select(ids, scores, tokens, 2, lam=0.7)
    actual = mmr_select(ids, scores, tokens, 2, lam=0.7)
    assert actual == expected
    assert actual == ["dup-a", "other"]


def test_mmr_lambda_two_matches_lambda_one_and_legacy() -> None:
    expected = retrieval_legacy.mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=2.0)
    one = mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=1.0)
    actual = mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=2.0)
    assert actual == expected
    assert actual == one


def test_mmr_negative_lambda_matches_lambda_zero_and_legacy() -> None:
    expected = retrieval_legacy.mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=-1.0)
    zero = mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=0.0)
    actual = mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 3, lam=-1.0)
    assert actual == expected
    assert actual == zero


def test_mmr_treats_missing_scores_as_zero_and_missing_tokens_as_empty() -> None:
    ids = ["a", "b", "c"]
    scores = {"a": 0.5, "c": 0.5}
    tokens = {"a": ["x"], "c": ["y"]}
    for lam in (0.7, 1.0, 0.0):
        expected = retrieval_legacy.mmr_select(ids, scores, tokens, 3, lam=lam)
        actual = mmr_select(ids, scores, tokens, 3, lam=lam)
        assert actual == expected, lam


def test_mmr_duplicate_ids_keep_first_position() -> None:
    ids = ["a", "b", "a", "c", "b"]
    expected = retrieval_legacy.mmr_select(ids, _CASE_SCORES, _CASE_TOKENS, 3, lam=0.7)
    actual = mmr_select(ids, _CASE_SCORES, _CASE_TOKENS, 3, lam=0.7)
    assert actual == expected
    assert len(actual) == len(set(actual))


def test_mmr_empty_ids_or_nonpositive_k_returns_empty() -> None:
    assert mmr_select([], _CASE_SCORES, _CASE_TOKENS, 3, lam=0.7) == []
    assert mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 0, lam=0.7) == []
    assert mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, -1, lam=0.7) == []


def test_mmr_lambda_is_keyword_only() -> None:
    with pytest.raises(TypeError):
        mmr_select(_CASE_IDS, _CASE_SCORES, _CASE_TOKENS, 2, 0.7)  # type: ignore[misc]

