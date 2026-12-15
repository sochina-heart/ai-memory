from app.retrieval import BM25Index, tokenize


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


def test_bm25_with_upsert_is_incremental_and_noop_safe() -> None:
    base = BM25Index(
        {
            "a": tokenize("qdrant listens on 6333"),
            "b": tokenize("neo4j bolt on 7687"),
        }
    )
    same = base.with_upsert("a", tokenize("qdrant listens on 6333"))
    assert same is base

    updated = base.with_upsert("c", tokenize("redis distill queue"))
    assert "c" in updated.scores(tokenize("redis"))
    assert "a" in updated.scores(tokenize("qdrant"))
    assert base.n == 2
    assert updated.n == 3

    parent_score = base.scores(tokenize("qdrant"))["a"]
    removed = updated.with_remove("b")
    assert "b" not in removed.scores(tokenize("neo4j"))
    assert removed.n == 2
    # Terms the edit does not touch keep the original posting list, and the
    # parent index is not mutated by the child.
    assert updated.postings["7687"] is base.postings["7687"]
    assert base.scores(tokenize("qdrant"))["a"] == parent_score
