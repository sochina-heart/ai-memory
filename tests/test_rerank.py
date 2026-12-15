import json

from app.rerank import (
    DEFAULT_MAX_BUCKETS,
    DEFAULT_MIN_SAMPLES,
    RerankStore,
    RerankWeights,
    _bucket_key,
    blend,
    cite_factor,
    features_of,
    nudge,
)


def test_cite_factor_and_blend_defaults() -> None:
    assert cite_factor({}) == 1.0
    assert cite_factor({"cite_count": 10}) > 1.0
    assert cite_factor({"reject_count": 3}) < 1.0
    assert cite_factor({"cite_count": 3, "reject_count": 3}) < cite_factor({"cite_count": 3})
    score = blend(1.0, access=1.5, quality=1.1, cite=1.2, weights=RerankWeights())
    assert score == 1.5 * 1.1 * 1.2


def test_nudge_and_store_round_trip(tmp_path) -> None:
    weights = RerankWeights()
    updated = nudge(weights, {"access": 1.4, "quality": 1.2, "cite": 1.1}, lr=0.1)
    assert updated.access > weights.access

    store = RerankStore(tmp_path / "rerank.json")
    store.observe({"access": 1.4, "quality": 1.0, "cite": 1.0}, useful=True, lr=0.1)
    reloaded = RerankStore(tmp_path / "rerank.json")
    assert reloaded.weights.access == store.weights.access
    assert features_of({"created_at": "2026-11-30T00:00:00+00:00"})["access"] >= 0.3


def test_rerank_load_ignores_non_numeric_fields(tmp_path) -> None:
    path = tmp_path / "rerank.json"
    path.write_text('{"access": "boom", "quality": 1.2, "cite": 1.0, "layer": 1.0}\n')
    store = RerankStore(path)
    assert store.weights == RerankWeights()


def test_bucket_learning_off_by_default_keeps_global_behavior(tmp_path) -> None:
    path = tmp_path / "rerank.json"
    store = RerankStore(path)
    features = {"access": 1.4, "quality": 1.0, "cite": 1.0}
    store.observe(features, useful=True, lr=0.1, scope="alpha", category="fact")
    assert store.bucket_weights("alpha", "fact") is None
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["buckets"] == {}
    assert raw["access"] == store.weights.access
    assert raw["version"] == 1


def test_bucket_learning_isolates_scopes_and_categories(tmp_path) -> None:
    path = tmp_path / "rerank.json"
    store = RerankStore(path, bucket_learn=True, min_samples=2)
    strong = {"access": 1.5, "quality": 1.0, "cite": 1.0}
    for _ in range(2):
        store.observe(strong, useful=True, lr=0.1, scope="alpha", category="fact")
        store.observe(strong, useful=False, lr=0.1, scope="beta", category="lesson")

    alpha = store.bucket_weights("alpha", "fact")
    beta = store.bucket_weights("beta", "lesson")
    assert alpha is not None and beta is not None
    assert alpha.access > 1.0
    assert beta.access < 1.0
    # A bucket never leaks into a different scope/category pair.
    assert store.bucket_weights("alpha", "lesson") is None
    assert store.bucket_weights("beta", "fact") is None
    assert store.bucket_weights("gamma", "fact") is None
    # Global weights still observe both events.
    assert abs(store.weights.access - 1.0) < 1e-9


def test_bucket_min_samples_falls_back_to_global(tmp_path) -> None:
    store = RerankStore(tmp_path / "rerank.json", bucket_learn=True, min_samples=2)
    features = {"access": 1.5, "quality": 1.0, "cite": 1.0}
    store.observe(features, useful=True, lr=0.1, scope="alpha", category="fact")
    assert store.bucket_weights("alpha", "fact") is None
    store.observe(features, useful=True, lr=0.1, scope="alpha", category="fact")
    assert store.bucket_weights("alpha", "fact") is not None


def test_bucket_round_trip_and_audit(tmp_path) -> None:
    path = tmp_path / "rerank.json"
    store = RerankStore(path, bucket_learn=True, min_samples=1)
    store.observe(
        {"access": 1.5, "quality": 1.2, "cite": 1.1},
        useful=False,
        lr=0.1,
        scope="alpha",
        category="fact",
    )
    reloaded = RerankStore(path, bucket_learn=True, min_samples=1)
    assert reloaded.bucket_weights("alpha", "fact") is not None
    assert reloaded.bucket_weights("alpha", "fact") == store.bucket_weights("alpha", "fact")
    raw = json.loads(path.read_text(encoding="utf-8"))
    state = raw["buckets"]["alpha|fact"]
    assert state["observations"] == 1
    assert state["version"] == 1
    assert state["last_verdict"] == "wrong"
    assert state["updated_at"]
    assert raw["version"] == 1
    assert raw["updated_at"]


def test_legacy_json_keeps_top_level_weights(tmp_path) -> None:
    path = tmp_path / "rerank.json"
    path.write_text('{"access": 0.9, "quality": 1.1, "cite": 1.0, "layer": 1.0}\n')
    store = RerankStore(path, bucket_learn=True, min_samples=1)
    assert store.weights.access == 0.9
    assert store.weights.quality == 1.1
    assert store.bucket_weights("alpha", "fact") is None
    store.observe(
        {"access": 1.0, "quality": 1.0, "cite": 1.0},
        useful=True,
        scope="alpha",
        category="fact",
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["access"] == store.weights.access
    assert "buckets" in raw


def test_bucket_cap_is_enforced(tmp_path) -> None:
    store = RerankStore(tmp_path / "rerank.json", bucket_learn=True, min_samples=1, max_buckets=2)
    features = {"access": 1.0, "quality": 1.0, "cite": 1.0}
    for scope in ("alpha", "beta", "gamma"):
        store.observe(features, useful=True, scope=scope, category="fact")
    assert store.bucket_weights("alpha", "fact") is not None
    assert store.bucket_weights("beta", "fact") is not None
    assert store.bucket_weights("gamma", "fact") is None
    assert len(store._buckets) == 2


def test_bucket_key_normalizes_empty_and_case() -> None:
    assert _bucket_key(None, None) == "global|fact"
    assert _bucket_key("  ", "  ") == "global|fact"
    assert _bucket_key("alpha", "Lesson") == "alpha|lesson"
    assert _bucket_key("alpha", "lesson") == "alpha|lesson"


def test_bucket_defaults_are_positive() -> None:
    assert DEFAULT_MIN_SAMPLES >= 1
    assert DEFAULT_MAX_BUCKETS >= 1
