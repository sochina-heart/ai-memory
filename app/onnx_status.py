"""Warmup and health/status aggregation for the local ONNX models."""

from __future__ import annotations

import logging
from typing import Any

from app import ai_memory_runtime as rt

logger = logging.getLogger("ai-memory-mcp")


def warmup_all() -> dict[str, Any]:
    """Load and run each enabled local ONNX model once. Failures stay soft."""
    from app import injection_guard, local_rerank, nli_guard

    result: dict[str, Any] = {}
    for name, module in (
        ("rerank", local_rerank),
        ("injection", injection_guard),
        ("nli", nli_guard),
    ):
        try:
            result[name] = module.warmup()
        except Exception:
            logger.warning("onnx warmup failed model=%s", name, exc_info=True)
            try:
                result[name] = module.status()
            except Exception:
                result[name] = {"enabled": False, "error": "warmup_failed"}
    return result


def health_payload() -> dict[str, Any]:
    """Current config, readiness, warmup and runtime counters; no model text."""
    from app import injection_guard, local_rerank, nli_guard

    return {
        "rerank": local_rerank.status(),
        "injection": injection_guard.status(),
        "nli": nli_guard.status(),
        "enabled": bool(
            getattr(rt, "ONNX_RERANK", False)
            or getattr(rt, "INJECTION_WRITE", False)
            or getattr(rt, "INJECTION_SEARCH", False)
            or getattr(rt, "FACT_AUDIT_NLI", False)
        ),
    }
