"""Online linear-ish rerank weights updated from citation feedback.

No offline training. Each cite nudges feature scales; scores stay multiplicative
so a cold start behaves like the fixed quality/access pipeline.

Per-scope/category buckets are OFF by default. When enabled, feedback in one
scope learns weights for that scope/category only; a bucket needs a few
observations before it replaces the global weights. The persisted JSON keeps the
original four top-level keys so existing readers and deployments stay valid.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app import policy

DEFAULT_PATH_NAME = "rerank.json"
DEFAULT_MIN_SAMPLES = 5
DEFAULT_MAX_BUCKETS = 64


@dataclass
class RerankWeights:
    access: float = 1.0
    quality: float = 1.0
    cite: float = 1.0
    layer: float = 1.0

    def clamp(self) -> RerankWeights:
        return RerankWeights(
            access=_clamp(self.access, 0.5, 1.5),
            quality=_clamp(self.quality, 0.5, 1.5),
            cite=_clamp(self.cite, 0.5, 1.8),
            layer=_clamp(self.layer, 0.5, 1.5),
        )


@dataclass
class BucketState:
    """Learned weights and audit trail for one scope/category pair."""

    weights: RerankWeights = field(default_factory=RerankWeights)
    observations: int = 0
    version: int = 0
    last_verdict: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "weights": asdict(self.weights),
            "observations": self.observations,
            "version": self.version,
            "last_verdict": self.last_verdict,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BucketState | None:
        if not isinstance(raw, dict):
            return None
        source = raw.get("weights")
        if not isinstance(source, dict):
            source = raw
        try:
            weights = RerankWeights(
                access=float(source.get("access", 1.0)),
                quality=float(source.get("quality", 1.0)),
                cite=float(source.get("cite", 1.0)),
                layer=float(source.get("layer", 1.0)),
            ).clamp()
        except (TypeError, ValueError):
            return None
        verdict = str(raw.get("last_verdict") or "").strip().lower()
        return cls(
            weights=weights,
            observations=max(0, _safe_int(raw.get("observations"))),
            version=max(0, _safe_int(raw.get("version"))),
            last_verdict=verdict if verdict in {"useful", "wrong"} else "",
            updated_at=str(raw.get("updated_at") or ""),
        )


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _bucket_key(scope: Any, category: Any) -> str:
    """Stable JSON key for one scope/category pair."""
    safe_scope = str(scope or "global").strip() or "global"
    safe_category = str(category or "fact").strip().lower() or "fact"
    return f"{safe_scope}|{safe_category}"


def _count(payload: Mapping[str, Any], key: str) -> int:
    try:
        return int(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def cite_factor(payload: Mapping[str, Any]) -> float:
    """Multiplier from cites minus rejections, roughly [0.5, 1.3]."""
    boost = min(0.3, math.log1p(max(0, _count(payload, "cite_count"))) * 0.08)
    penalty = min(0.5, math.log1p(max(0, _count(payload, "reject_count"))) * 0.15)
    return max(0.5, 1.0 + boost - penalty)


def blend(
    base: float,
    *,
    access: float,
    quality: float,
    cite: float,
    layer: float = 1.0,
    weights: RerankWeights | None = None,
) -> float:
    """Combine fusion score with factors raised to learned weights."""
    scale = (weights or RerankWeights()).clamp()
    score = float(base)
    score *= float(access) ** scale.access
    score *= float(quality) ** scale.quality
    score *= float(cite) ** scale.cite
    score *= float(layer) ** scale.layer
    return score


def features_of(payload: Mapping[str, Any], *, half_life_days: float = 14.0) -> dict[str, float]:
    access = policy.access_factor(policy.access_stamp(payload), half_life_days=half_life_days)
    quality = policy.quality_factor(payload)
    cite = cite_factor(payload)
    return {"access": access, "quality": quality, "cite": cite, "layer": 1.0}


def nudge(
    weights: RerankWeights,
    features: Mapping[str, float],
    *,
    lr: float = 0.05,
    useful: bool = True,
) -> RerankWeights:
    """Move weights toward (or away from) the cited item's strong features."""
    direction = 1.0 if useful else -1.0
    next_weights = RerankWeights(
        access=weights.access + direction * lr * (float(features.get("access") or 1.0) - 1.0),
        quality=weights.quality + direction * lr * (float(features.get("quality") or 1.0) - 1.0),
        cite=weights.cite + direction * lr * (float(features.get("cite") or 1.0) - 1.0),
        layer=weights.layer,
    )
    return next_weights.clamp()


class RerankStore:
    """Process-local weights with optional JSON persistence.

    Global weights are always maintained. When ``bucket_learn`` is on, an
    optional scope/category is also learned into a separate bucket that only
    takes effect after ``min_samples`` observations. Buckets are capped so a
    malicious or broken scope label cannot grow the file without bound.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        bucket_learn: bool = False,
        min_samples: int = DEFAULT_MIN_SAMPLES,
        max_buckets: int = DEFAULT_MAX_BUCKETS,
    ) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._weights = RerankWeights()
        self._buckets: dict[str, BucketState] = {}
        self._version = 0
        self._updated_at = ""
        self.bucket_learn = bool(bucket_learn)
        self.min_samples = max(1, int(min_samples))
        self.max_buckets = max(1, int(max_buckets))
        if path is not None:
            self.load()

    @property
    def weights(self) -> RerankWeights:
        with self._lock:
            return RerankWeights(**asdict(self._weights))

    @property
    def version(self) -> int:
        """Number of global observations recorded in this process."""
        with self._lock:
            return self._version

    def bucket_weights(self, scope: Any, category: Any) -> RerankWeights | None:
        """Return learned weights for a bucket, or None to use global weights.

        None is returned when bucket learning is off, the bucket is unknown, or
        it has fewer than ``min_samples`` observations. Callers must treat None
        as "use :attr:`weights`".
        """
        if not self.bucket_learn:
            return None
        with self._lock:
            state = self._buckets.get(_bucket_key(scope, category))
            if state is None or state.observations < self.min_samples:
                return None
            return RerankWeights(**asdict(state.weights))

    def load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        try:
            weights = RerankWeights(
                access=float(raw.get("access", 1.0)),
                quality=float(raw.get("quality", 1.0)),
                cite=float(raw.get("cite", 1.0)),
                layer=float(raw.get("layer", 1.0)),
            ).clamp()
        except (TypeError, ValueError):
            return
        buckets: dict[str, BucketState] = {}
        source = raw.get("buckets")
        if isinstance(source, dict):
            for key, value in source.items():
                if not isinstance(key, str):
                    continue
                state = BucketState.from_dict(value)
                if state is not None:
                    buckets[key] = state
        with self._lock:
            self._weights = weights
            self._buckets = buckets
            self._version = _safe_int(raw.get("version"))
            self._updated_at = str(raw.get("updated_at") or "")

    def save(self) -> None:
        if self._path is None:
            return
        with self._lock:
            payload: dict[str, Any] = asdict(self._weights)
            payload["version"] = self._version
            payload["updated_at"] = self._updated_at
            payload["buckets"] = {key: state.to_dict() for key, state in self._buckets.items()}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except OSError:
            return

    def observe(
        self,
        features: Mapping[str, float],
        *,
        useful: bool = True,
        lr: float = 0.05,
        scope: Any = None,
        category: Any = None,
    ) -> None:
        """Learn from one feedback event.

        Global weights move on every call. A bucket is updated only when bucket
        learning is on and both scope and category were supplied by the caller.
        """
        verdict = "useful" if useful else "wrong"
        now = datetime.now(UTC).isoformat()
        with self._lock:
            self._weights = nudge(self._weights, features, lr=lr, useful=useful)
            self._version += 1
            self._updated_at = now
            if self.bucket_learn and scope is not None and category is not None:
                key = _bucket_key(scope, category)
                state = self._buckets.get(key)
                if state is None and len(self._buckets) < self.max_buckets:
                    state = BucketState()
                    self._buckets[key] = state
                if state is not None:
                    state.weights = nudge(state.weights, features, lr=lr, useful=useful)
                    state.observations += 1
                    state.version += 1
                    state.last_verdict = verdict
                    state.updated_at = now
        self.save()
