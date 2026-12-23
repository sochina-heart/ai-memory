"""Local AstrLink Guard loader.

Weights stay on disk (`AI_MEMORY_GUARD_DIR`, the 0.1.3 `int8/` folder). This module
never downloads them. Only `common_secret` spans at score >= 0.8 are returned.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app import onnx_support
from app.policy import PII_MODEL_KINDS, SecretSpan

WINDOW = 512
OVERLAP = 128
MIN_SCORE = 0.8
_FILES = ("model_int8.onnx", "tokenizer.json", "labels.json")
_MODEL_POLICIES = frozenset({"reject", "both", "model"})


def window_bounds(
    count: int, *, window: int = WINDOW, overlap: int = OVERLAP
) -> list[tuple[int, int]]:
    """Half-open token windows. The last window always reaches `count`."""
    return onnx_support.window_bounds(count, window=window, overlap=overlap)


def spans_from_tags_typed(
    offsets: Sequence[tuple[int, int]],
    label_ids: Sequence[int],
    scores: Sequence[float],
    id2label: dict[str, str],
    *,
    min_score: float = MIN_SCORE,
    kinds: Sequence[str] = ("common_secret",),
) -> list[tuple[int, int, float, str]]:
    """BIO-decode one window. Returns (start, end, score, kind) for allowed kinds."""
    allowed = set(kinds)
    found: list[tuple[int, int, float, str]] = []
    current: dict[str, Any] | None = None

    def close() -> None:
        nonlocal current
        if current is None:
            return
        if current["score"] >= min_score and current["end"] > current["start"]:
            found.append(
                (current["start"], current["end"], float(current["score"]), current["kind"])
            )
        current = None

    for label_id, score, (start, end) in zip(label_ids, scores, offsets, strict=False):
        if start == end:
            continue
        name = id2label.get(str(label_id), "O")
        tag, _, kind = name.partition("-")
        if tag == "O" or kind not in allowed:
            close()
            continue
        if tag == "B" or current is None or current["kind"] != kind:
            close()
            current = {"start": start, "end": end, "score": float(score), "kind": kind}
            continue
        current["end"] = end
        current["score"] = min(float(current["score"]), float(score))
    close()
    return found


def spans_from_tags(
    offsets: Sequence[tuple[int, int]],
    label_ids: Sequence[int],
    scores: Sequence[float],
    id2label: dict[str, str],
    *,
    min_score: float = MIN_SCORE,
) -> list[tuple[int, int, float]]:
    """BIO-decode one window. Returns (start, end, score) for `common_secret` only."""
    return [
        (start, end, score)
        for start, end, score, _kind in spans_from_tags_typed(
            offsets, label_ids, scores, id2label, min_score=min_score
        )
    ]


def merge_scored_typed(
    spans: Sequence[tuple[int, int, float, str]],
) -> list[SecretSpan]:
    """Merge overlapping windows of the same kind; score is the minimum part."""
    ordered = sorted(spans, key=lambda item: (item[0], item[1]))
    merged: list[list[Any]] = []
    for start, end, score, kind in ordered:
        if start >= end:
            continue
        if merged and start < merged[-1][1] and merged[-1][3] == kind:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2] = min(merged[-1][2], score)
            continue
        merged.append([start, end, score, kind])
    return [
        SecretSpan(int(start), int(end), str(kind), "model")
        for start, end, score, kind in merged
        if score >= MIN_SCORE
    ]


def merge_scored(spans: Sequence[tuple[int, int, float]]) -> list[SecretSpan]:
    """Merge overlapping windows. The span score is the minimum of its parts."""
    return merge_scored_typed([(start, end, score, "common_secret") for start, end, score in spans])


def _ready(directory: Path) -> bool:
    return directory.is_dir() and all((directory / name).is_file() for name in _FILES)


def open_guard(directory: str, policy: str) -> GuardModel | None:
    """Load the INT8 model. Policies that require it refuse to start without the files."""
    path = Path(directory).expanduser() if directory and directory.strip() else None
    needs = policy in _MODEL_POLICIES
    if path is None or not _ready(path):
        if needs:
            raise RuntimeError(
                "AI_MEMORY_GUARD_DIR must point at an AstrLink Guard int8 directory "
                "(model_int8.onnx, tokenizer.json, labels.json) "
                f"when AI_MEMORY_SECRET_POLICY is {policy}"
            )
        return None
    return GuardModel(path)


class GuardModel:
    """ONNX Runtime session. `detect` is safe to call outside the write lock."""

    def __init__(self, directory: Path) -> None:
        labels = json.loads((directory / "labels.json").read_text(encoding="utf-8"))
        mapping = labels.get("id2label") if isinstance(labels, dict) else None
        if not isinstance(mapping, dict):
            raise RuntimeError(f"{directory / 'labels.json'} has no id2label map")
        self._id2label = {str(key): str(value) for key, value in mapping.items()}
        try:
            self._onnx = onnx_support.open_session(directory / "model_int8.onnx", threads=None)
            self._tokenizer = onnx_support.open_tokenizer(directory / "tokenizer.json")
        except ImportError as exc:
            raise RuntimeError(
                "onnxruntime and tokenizers are required to load AI_MEMORY_GUARD_DIR"
            ) from exc

    def detect(self, text: str) -> list[SecretSpan]:
        return self._detect(text, kinds=("common_secret",))

    def detect_pii(self, text: str) -> list[SecretSpan]:
        """Also surface PII labels when the loaded model carries them."""
        return self._detect(text, kinds=("common_secret", *sorted(PII_MODEL_KINDS)))

    def _detect(self, text: str, *, kinds: Sequence[str]) -> list[SecretSpan]:
        raw = text or ""
        if not raw:
            return []
        encoded = self._tokenizer.encode(raw)
        ids = list(encoded.ids)
        offsets = [(int(start), int(end)) for start, end in encoded.offsets]
        scored: list[tuple[int, int, float, str]] = []
        for start, end in window_bounds(len(ids)):
            scored.extend(self._run_window(ids[start:end], offsets[start:end], kinds=kinds))
        return merge_scored_typed(scored)

    def _run_window(
        self,
        ids: Sequence[int],
        offsets: Sequence[tuple[int, int]],
        *,
        kinds: Sequence[str] = ("common_secret",),
    ) -> list[tuple[int, int, float, str]]:
        if not ids:
            return []
        np = self._onnx.np
        array = np.array([list(ids)], dtype=np.int64)
        logits = self._onnx.run_logits(array, np.ones_like(array))[0]
        shifted = logits - logits.max(axis=-1, keepdims=True)
        exp = np.exp(shifted)
        probs = exp / exp.sum(axis=-1, keepdims=True)
        label_ids = probs.argmax(axis=-1)
        scores = probs.max(axis=-1)
        return spans_from_tags_typed(
            offsets,
            [int(item) for item in label_ids],
            [float(item) for item in scores],
            self._id2label,
            kinds=kinds,
        )
