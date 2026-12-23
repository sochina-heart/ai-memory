"""Shared plumbing for low-trust imports that feed `memory_absorb`.

Transcript and git imports both hand rendered text to `memory_absorb` with
`provenance_writer=import` so the facts stay staged and enter the review queue.
Keeping the call and the fact count here lets new importers reuse the same
low-trust contract without duplicating it.
"""

from __future__ import annotations

from typing import Any

from app import policy

# Same floor as memory_absorb. Shorter text is not sent to the model.
MIN_CHARS = 120


def absorb_import(
    text: str,
    *,
    project: str | None,
    source: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Send one rendered text through memory_absorb with the import writer."""
    from app.ai_memory_background import memory_absorb

    return memory_absorb(
        text,
        project=project,
        source=source,
        dry_run=dry_run,
        provenance_writer=policy.IMPORT_WRITER,
    )


def fact_count(outcome: dict[str, Any], *, dry_run: bool) -> int:
    """Facts represented by one absorb outcome (preview length on dry_run)."""
    if dry_run:
        preview = outcome.get("preview")
        return len(preview) if isinstance(preview, list) else 0
    facts = outcome.get("facts")
    if isinstance(facts, bool) or not isinstance(facts, int) or facts < 0:
        return 0
    return facts
