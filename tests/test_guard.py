from app.guard import merge_scored, open_guard, spans_from_tags, window_bounds
from app.policy import SecretSpan


def test_window_bounds_cover_the_end_with_overlap() -> None:
    assert window_bounds(10, window=512, overlap=128) == [(0, 10)]
    assert window_bounds(600, window=512, overlap=128) == [(0, 512), (384, 600)]


def test_spans_from_tags_keeps_common_secret_above_the_threshold() -> None:
    labels = {"0": "O", "1": "B-common_secret", "2": "I-common_secret", "3": "B-private_person"}
    offsets = [(0, 1), (1, 5), (5, 9), (10, 12)]
    found = spans_from_tags(offsets, [1, 2, 3, 1], [0.95, 0.9, 0.99, 0.2], labels)

    assert found == [(0, 5, 0.9)]


def test_merge_scored_joins_overlapping_windows() -> None:
    spans = merge_scored([(0, 4, 0.9), (3, 8, 0.85), (20, 24, 0.5)])

    assert spans == [SecretSpan(0, 8, "common_secret", "model")]


def test_open_guard_refuses_required_policies_without_weights(tmp_path) -> None:
    empty = tmp_path / "missing"
    for policy in ("reject", "both", "model"):
        try:
            open_guard(str(empty), policy)
        except RuntimeError as exc:
            assert "AI_MEMORY_GUARD_DIR" in str(exc)
        else:
            raise AssertionError(policy)
    assert open_guard("", "regex") is None
    assert open_guard("", "allow") is None
