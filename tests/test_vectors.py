from pathlib import Path
from types import SimpleNamespace

import pytest

from app.vectors import (
    collection_counts,
    dense_size,
    embed_action,
    load_embed_config,
    load_reembed_done,
    point_count,
    reembed_targets,
    require_dims,
    save_embed_config,
    save_reembed_done,
)


class _Name:
    def __init__(self, name: str) -> None:
        self.name = name


class _Listed:
    def __init__(self, names: list[str]) -> None:
        self.collections = [_Name(name) for name in names]


class _Size:
    def __init__(self, size: int) -> None:
        self.size = size


class _Params:
    def __init__(self, vectors: object) -> None:
        self.vectors = vectors


class _Config:
    def __init__(self, vectors: object) -> None:
        self.params = _Params(vectors)


class _Info:
    def __init__(self, vectors: object) -> None:
        self.config = _Config(vectors)


class _Client:
    def __init__(self, names: list[str], size: int) -> None:
        self._names = names
        self._size = size

    def get_collections(self) -> _Listed:
        return _Listed(self._names)

    def get_collection(self, name: str) -> _Info:
        assert name == "ai-memory"
        return _Info(_Size(self._size))


def test_dense_size_reads_named_vectors() -> None:
    assert dense_size({"dense": _Size(1024)}) == 1024
    assert dense_size(None) is None


def test_collection_counts_ignores_missing_and_boolean_fields() -> None:
    assert collection_counts(
        SimpleNamespace(points_count=4, indexed_vectors_count=0, segments_count=2)
    ) == {"points": 4, "indexed": 0, "segments": 2}
    assert collection_counts(SimpleNamespace(points_count=True, indexed_vectors_count="0")) == {
        "points": None,
        "indexed": None,
        "segments": None,
    }


def test_require_dims_rejects_a_mismatch_and_ignores_a_missing_collection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    require_dims(_Client([], 1024), "ai-memory", 1024)
    # ai-memory-mcp logger has propagate=False, so capture on that logger directly
    # instead of relying on propagation to the root caplog handler.
    with (
        caplog.at_level("ERROR", logger="ai-memory-mcp"),
        pytest.raises(RuntimeError, match="768-dimensional"),
    ):
        require_dims(_Client(["ai-memory"], 768), "ai-memory", 1024)
    assert "collection ai-memory vector size is 768, AI_MEMORY_EMBED_DIMS is 1024" in caplog.text


def test_reembed_skips_finished_points_and_empty_text(tmp_path: Path) -> None:
    path = tmp_path / "reembed.json"
    save_reembed_done(path, model="text-embedding-v4", dims=1024, done={"done-1"})
    done, reset = load_reembed_done(path, model="text-embedding-v4", dims=1024)
    assert reset is False
    assert done == {"done-1"}
    pending, skipped = reembed_targets(
        [("done-1", "kept"), ("empty", "  "), ("new-1", "用中文回复")],
        done,
    )
    assert pending == [("new-1", "用中文回复")]
    assert skipped == ["empty"]
    discarded, reset = load_reembed_done(path, model="qwen3-embedding-0.6b", dims=1024)
    assert discarded == set()
    assert reset is True


def test_startup_compares_config_file_with_environment(tmp_path: Path) -> None:
    assert (
        embed_action(
            stored_model="text-embedding-v4",
            stored_dims=1024,
            model="text-embedding-v4",
            dims=1024,
            points=92,
        )
        == "skip"
    )
    assert (
        embed_action(
            stored_model="qwen3-embedding-0.6b",
            stored_dims=1024,
            model="text-embedding-v4",
            dims=1024,
            points=92,
        )
        == "reembed"
    )
    assert (
        embed_action(
            stored_model="text-embedding-v4",
            stored_dims=768,
            model="text-embedding-v4",
            dims=1024,
            points=92,
        )
        == "reembed"
    )
    assert (
        embed_action(
            stored_model=None,
            stored_dims=None,
            model="text-embedding-v4",
            dims=1024,
            points=0,
        )
        == "stamp"
    )
    path = tmp_path / "embed.json"
    save_embed_config(path, model="text-embedding-v4", dims=1024)
    assert load_embed_config(path) == ("text-embedding-v4", 1024)
    assert load_embed_config(tmp_path / "missing.json") == (None, None)

    class _Info:
        points_count = 3

    assert point_count(_Info()) == 3
