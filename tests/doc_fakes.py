"""In-memory harness for document-ingest tests.

No test opens a socket or the real secrets store. `memory_add` / `memory_update`
/ `memory_delete`, the existing-point scroll, and the audit write are replaced,
while the ingest flow itself stays the real implementation.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app import document_ingest, document_parser, policy, scope_field
from tests.fakes import Point


class FakeQueue:
    """One in-process queue for the document-ingest worker tests."""

    name = "fake"

    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self.put_ok = True
        self.fail_puts = 0

    def put(self, user_id: str, payload: str) -> bool:
        if self.fail_puts > 0:
            self.fail_puts -= 1
            return False
        if not self.put_ok:
            return False
        self.items.append((user_id, payload))
        return True

    def get(self, timeout: float) -> tuple[str, str] | None:
        del timeout
        return self.get_nowait()

    def get_nowait(self) -> tuple[str, str] | None:
        return self.items.pop(0) if self.items else None

    def depth(self) -> int:
        return len(self.items)


class IngestHarness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.points: list[Point] = []
        self.add_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.delete_calls: list[str] = []
        self.events: list[str] = []
        self.screen_calls: list[str] = []
        self.record_calls: list[dict[str, Any]] = []
        self.ingest_id = 7
        self.screen_override: Callable[[str], Any] | None = None
        self.real_screen: Callable[[str, str], Any] | None = None
        self.fail_add = False
        self.fail_update = False

    def existing(
        self,
        relative: str,
        ref: str,
        text: str,
        *,
        memory_id: str = "",
        **extra: Any,
    ) -> str:
        point_id = memory_id or f"old{len(self.points) + 1}"
        if "user_id" in extra and "scope_id" not in extra:
            extra = dict(extra)
            extra["scope_id"] = extra.pop("user_id")
        payload: dict[str, Any] = {
            "scope_id": "global",
            "source": "document",
            "document_path": relative,
            "provenance_ref": ref,
            "norm_hash": policy.text_digest(text),
            "data": text,
            **extra,
        }
        self.points.append(Point(point_id, payload))
        return point_id

    def use(self, root: Path, strategy: str = "heading") -> None:
        document_parser.ensure_registered()
        classes = {
            "heading": document_parser.HeadingParser,
            "fixed": document_parser.FixedParser,
            "code-aware": document_parser.CodeAwareParser,
        }
        parser = classes[strategy]()
        self.monkeypatch.setattr(document_parser, "snapshot", lambda: (parser, Path(root)))

    def scan(self, project: str | None = None) -> dict[str, Any]:
        return document_ingest.memory_ingest_documents(project)

    def add(self, text: str, **kwargs: Any) -> dict[str, Any]:
        if self.fail_add:
            return {"ok": False, "error": "写入失败"}
        call = {"text": text, **kwargs}
        self.add_calls.append(call)
        self.events.append("add")
        point_id = f"new{len(self.add_calls)}"
        self.existing(
            str(kwargs.get("document_path") or ""),
            str(kwargs.get("provenance_ref") or ""),
            text,
            memory_id=point_id,
            source=kwargs.get("source", "document"),
        )
        return {"ok": True, "added": [{"id": point_id}]}

    def update(self, memory_id: str, *, text: str | None = None, **kwargs: Any) -> dict[str, Any]:
        if self.fail_update:
            return {"ok": False, "error": "写入失败"}
        self.update_calls.append({"memory_id": memory_id, "text": text, **kwargs})
        self.events.append("update")
        for point in self.points:
            if point.id != memory_id:
                continue
            if text is not None:
                point.payload["data"] = text
                point.payload["norm_hash"] = policy.text_digest(text.strip())
        return {"ok": True}

    def delete(self, memory_id: str) -> dict[str, Any]:
        self.delete_calls.append(memory_id)
        self.events.append("delete")
        self.points = [point for point in self.points if point.id != memory_id]
        return {"ok": True}

    def screen(self, text: str, tool: str) -> Any:
        self.screen_calls.append(text)
        if self.screen_override is not None:
            return self.screen_override(text)
        assert self.real_screen is not None
        return self.real_screen(text, tool)

    def record(self, path: Path, **kwargs: Any) -> int | None:
        del path
        self.record_calls.append(kwargs)
        return self.ingest_id


@pytest.fixture()
def ingest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> IngestHarness:
    harness = IngestHarness(monkeypatch)
    rt = document_ingest.rt
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(
        rt,
        "_write_scope",
        lambda project: ("global", None, "global", None, None),
    )
    monkeypatch.setattr(rt, "_dedupe_user_ids", lambda user_id, ref: ["global"])
    monkeypatch.setattr(
        rt,
        "_scroll_user",
        lambda user_id: [
            p for p in harness.points if scope_field.payload_scope(p.payload) == user_id
        ],
    )
    monkeypatch.setattr(document_ingest.doc_ingest_history, "record", harness.record)
    monkeypatch.setattr(document_ingest.write, "memory_add", harness.add)
    monkeypatch.setattr(document_ingest.write, "memory_update", harness.update)
    monkeypatch.setattr(document_ingest.write, "memory_delete", harness.delete)
    harness.real_screen = rt.screen_secret
    monkeypatch.setattr(rt, "screen_secret", harness.screen)
    return harness


def screen_result(action: str, text: str) -> Any:
    """A ScreenResult for the redact / reject policies without a detector."""
    return policy.ScreenResult(
        action=action,
        text=text,
        policy="regex",
        redactions=("openai",) if action == "redact" else (),
        regex_kinds={},
        model_kinds={},
        regex_only=0,
        model_only=0,
        overlap=0,
        chars_in=len(text),
        chars_out=len(text),
        model_status="ok",
    )
