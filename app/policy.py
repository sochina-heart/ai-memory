"""Pure policy helpers shared by the MCP tools.

Everything here is dependency-free and side-effect-free so the security and
data-shaping rules can be tested without starting ai-memory, Qdrant, or the server.
"""

from __future__ import annotations

import calendar
import hashlib
import logging
import math
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

CATEGORIES = frozenset(
    {"preference", "decision", "gotcha", "command", "fact", "workflow", "summary"}
)
MAX_SPLIT_ITEMS = 24

SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk", re.compile(r"\bsk-[A-Za-z0-9._-]{12,}\b")),
    ("github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("akia", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    # Require a credential-looking value so "token: refresh flow" is not rejected.
    (
        "assignment",
        re.compile(
            r"(?i)\b(password|passwd|secret|api[_\-]?key|token)"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9_\-./+=]{8,}"
        ),
    ),
    ("private_key", re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    # https://user:password@host and postgres://user:secret@host/db
    ("url_userinfo", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@:]{1,64}:[^\s/@]{8,}@")),
    # JWT compact serialization. The header segment of a real token starts with eyJ.
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    ("zh_secret", re.compile(r"(?:密码|口令|密钥|秘钥|私钥)\s*[:：=]\s*\S{8,}")),
)
SECRET_PATTERNS = tuple(pattern for _kind, pattern in SECRET_RULES)
# Personal information patterns. They only run when the PII switch is on, and are
# kept separate from credential rules so existing writes stay unchanged by default.
PII_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")),
    ("phone", re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)")),
    (
        "id_card",
        re.compile(
            r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
            r"(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?![0-9A-Za-z])"
        ),
    ),
)
PII_PATTERNS = tuple(pattern for _kind, pattern in PII_RULES)
PII_KINDS = frozenset(kind for kind, _pattern in PII_RULES)
# Labels a local PII detector may emit. Guard's stock model only emits
# `common_secret`; a model trained with these labels is accepted when PII is on.
PII_MODEL_KINDS = frozenset({"email", "phone", "id_card", "person_name", "name", "address"})
# Order is what the config page shows in its dropdown; both is the default.
SECRET_POLICY_CHOICES = ("both", "regex", "model", "reject", "allow")
SECRET_POLICIES = frozenset(SECRET_POLICY_CHOICES)
_MODEL_REQUIRED = frozenset({"reject", "both", "model"})
_REDACT_KEEP = 0.3
_secret_log = logging.getLogger("ai-memory-mcp.secret")

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RELATIVE_DAY = re.compile(r"(?<!\d)(\d{1,3})天(?:以后|后)")
_RELATIVE_MONTH = re.compile(r"下个月|下月")
_RELATIVE_OFFSETS: tuple[tuple[str, int], ...] = (
    ("今天", 0),
    ("今日", 0),
    ("明天", 1),
    ("明日", 1),
    ("后天", 2),
    ("下周", 7),
)
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d{1,2}[.)、])\s+(.*\S)\s*$")
_NUMBERED_RE = re.compile(r"^\s*\d{1,2}[.)、]\s+\S")
_GIT_SCP = re.compile(r"^(?:ssh://)?git@(?P<host>[^:/]+)[:/](?P<path>.+)$", re.IGNORECASE)
_GIT_URL = re.compile(
    r"^(?:https?|ssh|git)://(?:[^@/\s]+@)?(?P<host>[^/:]+)(?::\d+)?/(?P<path>.+)$",
    re.IGNORECASE,
)
_GIT_SHORTHAND = re.compile(
    r"^(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,})/(?P<path>[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+)$"
)
# SVN URL keeps its port in the key: legacy SVN-derived scopes already include it.
_SVN_URL = re.compile(
    r"^svn(?:\+ssh)?://(?:[^@/\s]+@)?(?P<host>[^/\s]+)/(?P<path>.+)$",
    re.IGNORECASE,
)
_NAME = re.compile(r"^[\w][\w.-]{0,63}$", re.UNICODE)
# Drive-letter path. Windows filesystems are case-insensitive, so two spellings of
# one directory must hash to one scope; POSIX paths stay case-sensitive.
_WINDOWS_PATH = re.compile(r"^[A-Za-z]:/")
_REMOTE_PREFIX = re.compile(r"^(?:git@|ssh://|https?://|git://|svn(?:\+ssh)?://)", re.IGNORECASE)
_COMMAND_RE = re.compile(
    r"(?m)^\s*(\$|>|git |npm |pnpm |docker |kubectl |python |uv |pip |systemctl |curl |ssh )"
)


def contains_secret(text: str) -> bool:
    """Return True when text looks like it carries a credential."""
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


def parse_secret_policy(raw: str | None, *, default: str = "both") -> str:
    """Read AI_MEMORY_SECRET_POLICY. Blank means `both`. Unknown values fail startup."""
    value = (raw or "").strip().lower()
    if not value:
        return default
    if value not in SECRET_POLICIES:
        allowed = ", ".join(sorted(SECRET_POLICIES))
        raise RuntimeError(f"AI_MEMORY_SECRET_POLICY must be one of: {allowed}, got {raw!r}")
    return value


@dataclass(frozen=True)
class SecretSpan:
    """A half-open character range. `source` is `regex` or `model`."""

    start: int
    end: int
    kind: str
    source: str


class SecretDetector(Protocol):
    """Local detector. Implementations return spans and never log the text."""

    def detect(self, text: str) -> Sequence[SecretSpan]: ...


@dataclass(frozen=True)
class ScreenResult:
    """What to do with one text, plus counts for the comparison log.

    `redactions` lists kinds that were actually replaced. Counts include both
    detectors even when the policy only applies one of them.
    """

    action: str
    text: str
    policy: str
    redactions: tuple[str, ...]
    regex_kinds: dict[str, int]
    model_kinds: dict[str, int]
    regex_only: int
    model_only: int
    overlap: int
    chars_in: int
    chars_out: int
    model_status: str
    redaction_counts: dict[str, int] | None = None


def _overlaps(left: SecretSpan, right: SecretSpan) -> bool:
    return left.start < right.end and right.start < left.end


def _cluster(spans: Sequence[SecretSpan]) -> list[SecretSpan]:
    """Merge overlapping ranges. A regex kind wins over a model kind."""
    ordered = sorted(spans, key=lambda span: (span.start, span.end))
    groups: list[list[SecretSpan]] = []
    for span in ordered:
        if groups and span.start < max(item.end for item in groups[-1]):
            groups[-1].append(span)
            continue
        groups.append([span])
    covered: list[SecretSpan] = []
    for group in groups:
        regex = [item for item in group if item.source == "regex"]
        named = [item for item in regex if item.kind != "entropy"]
        kind = (named or regex or group)[0].kind
        source = "regex" if regex else "model"
        covered.append(
            SecretSpan(
                min(item.start for item in group),
                max(item.end for item in group),
                kind,
                source,
            )
        )
    return covered


_ENTROPY_TOKEN = re.compile(r"[A-Za-z0-9_+\-/=]{20,64}")
_ENTROPY_CONTEXT = re.compile(r"key|token|secret|password|密码|密钥", re.IGNORECASE)
_ENTROPY_MIN = 4.2


def _shannon(token: str) -> float:
    counts = Counter(token)
    total = len(token)
    return -sum((count / total) * math.log2(count / total) for count in counts.values())


def entropy_spans(text: str) -> list[SecretSpan]:
    """High-entropy tokens only count when a secret word sits within 50 characters."""
    found: list[SecretSpan] = []
    for match in _ENTROPY_TOKEN.finditer(text or ""):
        if _shannon(match.group()) <= _ENTROPY_MIN:
            continue
        start, end = match.span()
        window = text[max(0, start - 50) : min(len(text), end + 50)]
        if _ENTROPY_CONTEXT.search(window) is None:
            continue
        found.append(SecretSpan(start, end, "entropy", "regex"))
    return found


def pii_spans(text: str) -> list[SecretSpan]:
    """Personal-information spans from the built-in regex rules (no credentials)."""
    found: list[SecretSpan] = []
    for kind, pattern in PII_RULES:
        for match in pattern.finditer(text or ""):
            if match.start() < match.end():
                found.append(SecretSpan(match.start(), match.end(), kind, "regex"))
    return _cluster(found)


def contains_pii(text: str) -> bool:
    """True when text matches one of the built-in PII rules."""
    return bool(pii_spans(text))


def regex_spans(text: str, *, pii: bool = False) -> list[SecretSpan]:
    found: list[SecretSpan] = []
    for kind, pattern in SECRET_RULES:
        for match in pattern.finditer(text or ""):
            if match.start() < match.end():
                found.append(SecretSpan(match.start(), match.end(), kind, "regex"))
    found.extend(entropy_spans(text or ""))
    if pii:
        for kind, pattern in PII_RULES:
            for match in pattern.finditer(text or ""):
                if match.start() < match.end():
                    found.append(SecretSpan(match.start(), match.end(), kind, "regex"))
    return _cluster(found)


def _kind_counts(spans: Sequence[SecretSpan]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for span in spans:
        counts[span.kind] = counts.get(span.kind, 0) + 1
    return dict(sorted(counts.items()))


def _redact(text: str, spans: Sequence[SecretSpan]) -> tuple[str, tuple[str, ...], dict[str, int]]:
    pieces: list[str] = []
    kinds: list[str] = []
    counts: dict[str, int] = {}
    cursor = 0
    for span in spans:
        pieces.append(text[cursor : span.start])
        pieces.append(f"[REDACTED:{span.kind}]")
        counts[span.kind] = counts.get(span.kind, 0) + 1
        if span.kind not in kinds:
            kinds.append(span.kind)
        cursor = span.end
    pieces.append(text[cursor:])
    return "".join(pieces), tuple(kinds), dict(sorted(counts.items()))


def _model_spans(
    text: str, detector: SecretDetector | None, *, pii: bool = False
) -> tuple[list[SecretSpan], str]:
    if detector is None:
        return [], "off"
    allowed = {"common_secret"}
    if pii:
        allowed |= PII_MODEL_KINDS
        detect = getattr(detector, "detect_pii", None)
        if not callable(detect):
            detect = detector.detect
    else:
        detect = detector.detect
    try:
        found = detect(text)
    except Exception:
        return [], "error"
    spans: list[SecretSpan] = []
    limit = len(text)
    for span in found or []:
        if not isinstance(span, SecretSpan) or span.kind not in allowed:
            continue
        start = max(0, span.start)
        end = min(limit, span.end)
        if start < end:
            spans.append(SecretSpan(start, end, span.kind, "model"))
    return _cluster(spans), "ok"


def screen(
    text: str, policy: str, detector: SecretDetector | None = None, *, pii: bool = False
) -> ScreenResult:
    """Apply one secret policy. The detector is optional and runs outside any write lock.

    Policies that require the model (`reject`, `both`, `model`) reject the text
    when the detector is missing or raises, so a load failure cannot store the
    original. `regex` and `allow` still run. After a redaction, an empty result
    or a result shorter than 30% of the original is rejected. `pii` adds the
    personal-information rules (and PII model labels) to the same pass.
    """
    chosen = parse_secret_policy(policy)
    raw = text or ""
    regex = regex_spans(raw, pii=pii)
    model, model_status = _model_spans(raw, detector, pii=pii)
    regex_only = sum(1 for span in regex if not any(_overlaps(span, other) for other in model))
    model_only = sum(1 for span in model if not any(_overlaps(span, other) for other in regex))
    overlap = len(regex) - regex_only
    base = ScreenResult(
        action="store",
        text=raw,
        policy=chosen,
        redactions=(),
        regex_kinds=_kind_counts(regex),
        model_kinds=_kind_counts(model),
        regex_only=regex_only,
        model_only=model_only,
        overlap=overlap,
        chars_in=len(raw),
        chars_out=len(raw),
        model_status=model_status,
    )
    if chosen in _MODEL_REQUIRED and model_status != "ok":
        return _rejected(base)
    if chosen == "allow" or not raw:
        return base
    if chosen == "reject":
        if regex or model:
            return _rejected(base)
        return base
    applied = {"both": [*regex, *model], "regex": regex, "model": model}[chosen]
    if not applied:
        return base
    redacted, kinds, counts = _redact(raw, _cluster(applied))
    if not redacted.strip() or len(redacted) < _REDACT_KEEP * len(raw):
        return _rejected(base)
    return ScreenResult(
        action="redact",
        text=redacted,
        policy=chosen,
        redactions=kinds,
        redaction_counts=counts,
        regex_kinds=base.regex_kinds,
        model_kinds=base.model_kinds,
        regex_only=regex_only,
        model_only=model_only,
        overlap=overlap,
        chars_in=len(raw),
        chars_out=len(redacted),
        model_status=model_status,
    )


def _rejected(result: ScreenResult) -> ScreenResult:
    return ScreenResult(
        action="reject",
        text=result.text,
        policy=result.policy,
        redactions=(),
        regex_kinds=result.regex_kinds,
        model_kinds=result.model_kinds,
        regex_only=result.regex_only,
        model_only=result.model_only,
        overlap=result.overlap,
        chars_in=result.chars_in,
        chars_out=0,
        model_status=result.model_status,
    )


REDACTION_MARK = "[REDACTED:"
POINTER_MAX_CHARS = 200


def carries_redaction(text: str) -> bool:
    """True when a stored text still shows a redaction marker."""
    return REDACTION_MARK in (text or "")


def pointer_note(secret_ref: str | None) -> str:
    """Suffix appended after a redaction: where the real value lives.

    `secret_ref` is a location (a password-manager entry, a vault path), never the
    value itself. Blank returns "" so the caller flags the write instead of
    storing a dangling `[REDACTED:key]`.
    """
    value = " ".join(str(secret_ref or "").split())
    if not value:
        return ""
    return f" → 真实值：{value[:POINTER_MAX_CHARS]}"


def with_pointer(text: str, note: str) -> str:
    """Attach the pointer to a text that was actually redacted. Never doubles it."""
    raw = text or ""
    if not note or not carries_redaction(raw) or note in raw:
        return raw
    return f"{raw}{note}"


def _count_text(counts: Mapping[str, int]) -> str:
    if not counts:
        return "-"
    return ",".join(f"{kind}:{counts[kind]}" for kind in sorted(counts))


def log_screen(tool: str, result: ScreenResult) -> None:
    """Record detector agreement. The line never includes the memory text."""
    quiet = result.action == "store" and not result.regex_kinds and not result.model_kinds
    if quiet and result.model_status in {"ok", "off"}:
        return
    _secret_log.info(
        "tool=%s policy=%s action=%s regex=%s model=%s regex_only=%s "
        "model_only=%s overlap=%s chars_in=%s chars_out=%s model_status=%s",
        tool,
        result.policy,
        result.action,
        _count_text(result.regex_kinds),
        _count_text(result.model_kinds),
        result.regex_only,
        result.model_only,
        result.overlap,
        result.chars_in,
        result.chars_out,
        result.model_status,
    )


def looks_like_command(text: str) -> bool:
    """Paths and shell lines stay verbatim. Fact extraction skips them."""
    raw = text or ""
    if _COMMAND_RE.search(raw):
        return True
    stripped = raw.strip()
    if "\n" in stripped or " " in stripped:
        return False
    has_path = "/" in stripped or "\\" in stripped
    return bool(re.fullmatch(r"[\w./\\:~-]{4,}", stripped) and has_path)


def norm_text(text: str) -> str:
    """Case-fold, NFKC-normalize and collapse whitespace for duplicate detection."""
    value = unicodedata.normalize("NFKC", text or "").lower()
    value = re.sub(r"\s+", " ", value).strip()
    return value.rstrip(" .。;；!！?")


def text_digest(text: str) -> str:
    # Content fingerprint for dedupe, not a security primitive; keep SHA1 for stored hashes.
    # nosemgrep
    return hashlib.sha1(norm_text(text).encode("utf-8"), usedforsecurity=False).hexdigest()


def canonical_key(user_id: str | None, text: str) -> str:
    """Same scope and same normalized text share one key. Blank scope is global."""
    scope = str(user_id or "").strip() or "global"
    return f"{scope}:{text_digest(text)}"


# Distilled facts, daily summaries, and core slots are the three layers that
# can repeat one sentence. Document chunks are not one of these layers.
FACT_LAYER_SOURCE = "distilled_fact"
FACT_LAYER_KIND = "fact"
SUMMARY_LAYER_SOURCE = "daily_summary"
# Brief may fold two same-category facts at this cosine. Write-path near
# dedupe stays on AI_MEMORY_DEDUPE_COSINE and is a different decision.
BRIEF_FOLD_COSINE = 0.94


def is_fact_layer(payload: Mapping[str, Any]) -> bool:
    """True only for a distilled fact, not for an episode or a document chunk."""
    return payload.get("source") == FACT_LAYER_SOURCE and payload.get("kind") == FACT_LAYER_KIND


TOPIC_CARD_SOURCE = "topic_card"


def is_topic_card(payload: Mapping[str, Any]) -> bool:
    return str(payload.get("source") or "").strip() == TOPIC_CARD_SOURCE


def topic_fact_candidate(payload: Mapping[str, Any]) -> bool:
    """A distilled fact that may be counted and quoted on a topic card.

    Hidden, staged, private, core, document, command, and topic-card points
    are not candidates. The caller still groups by category.
    """
    if is_hidden(payload) or not is_fact_layer(payload):
        return False
    if is_core(payload) or is_topic_card(payload) or is_staged(payload) or is_private(payload):
        return False
    if str(payload.get("source") or "").strip() == "document":
        return False
    category = str(payload.get("category") or "").strip().lower()
    if not category or category == "command":
        return False
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and looks_like_command(value):
            return False
    return True


def is_summary_layer(payload: Mapping[str, Any]) -> bool:
    return payload.get("source") == SUMMARY_LAYER_SOURCE


def excluded_from_ranked_search(payload: Mapping[str, Any], *, category: str | None) -> bool:
    """Core stays on brief. Daily summaries stay out of search unless asked for."""
    if is_core(payload) or payload.get("source") == "core":
        return True
    return is_summary_layer(payload) and category != "summary"


def parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def is_expired(payload: Mapping[str, Any], *, now: datetime | None = None) -> bool:
    """Expiry is authoritative only when `expiration_date` parses.

    A `YYYY-MM-DD` value stays visible through that UTC date, matching ai-memory.
    A timestamp expires at that instant.
    """
    raw = payload.get("expiration_date")
    if raw is None or raw == "":
        return False
    current = now or datetime.now(UTC)
    if isinstance(raw, str) and _DATE_ONLY.fullmatch(raw.strip()):
        try:
            day = date.fromisoformat(raw.strip())
        except ValueError:
            return False
        return day < current.date()
    expiry = parse_ts(raw)
    return expiry is not None and expiry <= current


def is_superseded(payload: Mapping[str, Any]) -> bool:
    """A memory is hidden once a later write records `superseded_by`."""
    value = payload.get("superseded_by")
    return isinstance(value, str) and bool(value.strip())


def _moment(now: datetime | None, as_of: datetime | date | None) -> datetime:
    if isinstance(as_of, datetime):
        return as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=UTC)
    if isinstance(as_of, date):
        return datetime.combine(as_of, datetime.max.time().replace(microsecond=0), tzinfo=UTC)
    return now or datetime.now(UTC)


def parse_as_of(value: str | None) -> tuple[datetime | None, str | None]:
    """Accept YYYY-MM-DD (end of that UTC day) or an ISO timestamp. Blank means now."""
    if value is None or not str(value).strip():
        return None, None
    text = str(value).strip()
    if _DATE_ONLY.fullmatch(text):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None, "as_of must be YYYY-MM-DD or an ISO timestamp"
        return _moment(None, day), None
    parsed = parse_ts(text)
    if parsed is None:
        return None, "as_of must be YYYY-MM-DD or an ISO timestamp"
    return parsed, None


def parse_valid_from(value: str | None) -> tuple[datetime | None, str | None]:
    """Same calendar rules as `as_of`. Blank means the write time."""
    moment, error = parse_as_of(value)
    if error:
        return None, "valid_from must be YYYY-MM-DD or an ISO timestamp"
    return moment, None


def is_hidden(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
    as_of: datetime | date | None = None,
) -> bool:
    """Hide expired and superseded memories.

    World time wins when it was stored: a fact starts at `valid_from` (else
    `created_at`) and ends at `valid_to` (else `invalid_at`). Older rows have
    neither field, so they still follow the write clock. Without `as_of`, a
    superseded memory with no end stamp stays hidden.
    """
    moment = _moment(now, as_of)
    started = parse_ts(payload.get("valid_from")) or parse_ts(payload.get("created_at"))
    if started is not None and started > moment:
        return True
    if is_expired(payload, now=moment):
        return True
    ended = parse_ts(payload.get("valid_to")) or parse_ts(payload.get("invalid_at"))
    if is_superseded(payload):
        if ended is not None:
            return ended <= moment
        if as_of is None:
            return True
        updated = parse_ts(payload.get("updated_at"))
        return updated is None or updated <= moment
    return ended is not None and ended <= moment


def access_factor(
    stamp: datetime | None,
    *,
    now: datetime | None = None,
    half_life_days: float = 14.0,
) -> float:
    """Ranking multiplier in [0.3, 1.5]. Never removes a candidate.

    A fresh touch is 1.5. The factor falls toward 0.3 and does not go below it.
    """
    if stamp is None or half_life_days <= 0:
        return 1.0
    current = now or datetime.now(UTC)
    aware = stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)
    age_days = max(0.0, (current - aware).total_seconds() / 86400.0)
    raw = 0.3 + 1.2 * (0.5 ** (age_days / half_life_days))
    return max(0.3, min(1.5, raw))


def is_core(payload: Mapping[str, Any]) -> bool:
    value = payload.get("core")
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() == "true"


# One blob used to hold identity, environment, and the current task. Each slot
# has a fixed share of AI_MEMORY_CORE_MAX_CHARS so a task rewrite cannot evict the others.
CORE_SLOTS = ("who", "where", "task")


def parse_core_slot(value: str | None) -> str | None:
    """Blank means `who`. Any other unknown name is rejected by the caller."""
    text = (value or "").strip().lower()
    if not text:
        return "who"
    if text in CORE_SLOTS:
        return text
    return None


def core_slot_of(payload: Mapping[str, Any]) -> str:
    """Slot stored on a core point. Older points have no slot and stay `who`."""
    raw = str(payload.get("core_slot") or "").strip().lower()
    if raw in CORE_SLOTS:
        return raw
    return "who"


def core_slot_limit(slot: str, max_chars: int) -> int:
    """`who` gets half the budget. `where` and `task` each get a quarter."""
    cap = max(1, int(max_chars))
    if slot == "who":
        return max(1, cap // 2)
    return max(1, cap // 4)


def link_id(value: Any) -> str | None:
    """Return a non-empty supersedes / superseded_by id, or None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def walk_version_chain(
    start_id: str,
    nodes: Mapping[str, Mapping[str, Any]],
    *,
    max_depth: int = 32,
) -> list[str]:
    """Walk supersedes (older) and superseded_by (newer). Return oldest→newest ids.

    `nodes` maps memory id → payload (or any mapping with those two fields).
    Missing neighbours stop that direction. Cycles are cut by a visited set.
    """
    wanted = (start_id or "").strip()
    if not wanted or wanted not in nodes:
        return []
    depth = max(1, int(max_depth))

    oldest = wanted
    seen: set[str] = {wanted}
    for _ in range(depth - 1):
        prev = link_id(nodes[oldest].get("supersedes"))
        if prev is None or prev not in nodes or prev in seen:
            break
        seen.add(prev)
        oldest = prev

    ordered = [oldest]
    current = oldest
    for _ in range(depth - 1):
        nxt = link_id(nodes[current].get("superseded_by"))
        if nxt is None or nxt not in nodes or nxt in ordered:
            break
        ordered.append(nxt)
        current = nxt
    return ordered


STORAGE_HOT = "hot"
STORAGE_COLD = "cold"


def storage_tier(payload: Mapping[str, Any]) -> str:
    """Missing or unknown tier counts as hot so older points stay searchable."""
    value = str(payload.get("storage_tier") or STORAGE_HOT).strip().lower()
    return STORAGE_COLD if value == STORAGE_COLD else STORAGE_HOT


def is_cold(payload: Mapping[str, Any]) -> bool:
    return storage_tier(payload) == STORAGE_COLD


def access_stamp(payload: Mapping[str, Any]) -> datetime | None:
    return parse_ts(
        payload.get("last_accessed_at") or payload.get("updated_at") or payload.get("created_at")
    )


def is_protected(payload: Mapping[str, Any]) -> bool:
    """True when the point is pinned against cold storage, distill, and evolve."""
    value = payload.get("protected")
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes"}


def should_cold(
    payload: Mapping[str, Any],
    *,
    after_days: float = 64.0,
    now: datetime | None = None,
) -> bool:
    """True when a non-core memory has gone unused for `after_days`.

    Age is `last_accessed_at`, then `updated_at`, then `created_at`.
    Search ranking's half-life is not an input, so tuning that decay
    cannot change which memories are marked cold. `after_days <= 0`
    marks nothing. A missing stamp marks nothing. A protected point
    stays hot.
    """
    if after_days <= 0 or is_core(payload) or is_protected(payload) or is_hidden(payload, now=now):
        return False
    stamp = access_stamp(payload)
    if stamp is None:
        return False
    current = now or datetime.now(UTC)
    age_days = (current - stamp).total_seconds() / 86400.0
    return age_days >= after_days


CATEGORY_QUALITY = {
    "decision": 1.2,
    "gotcha": 1.2,
    "preference": 1.1,
    "workflow": 1.08,
    "command": 1.05,
    "summary": 1.02,
    "fact": 1.0,
}


def quality_factor(payload: Mapping[str, Any]) -> float:
    """Ranking multiplier roughly in [0.85, 1.25]. Core memories skip this path."""
    if is_core(payload):
        return 1.0
    category = str(payload.get("category") or "fact").strip().lower()
    score = CATEGORY_QUALITY.get(category, 1.0)
    kind = str(payload.get("kind") or "").strip().lower()
    if kind in {"fact", "lesson"}:
        score *= 1.1
    try:
        count = int(payload.get("access_count") or 0)
    except (TypeError, ValueError):
        count = 0
    try:
        cites = int(payload.get("cite_count") or 0)
    except (TypeError, ValueError):
        cites = 0
    try:
        rejects = int(payload.get("reject_count") or 0)
    except (TypeError, ValueError):
        rejects = 0
    score *= 1.0 + min(0.25, math.log1p(max(0, count)) * 0.05)
    score *= 1.0 + min(0.15, math.log1p(max(0, cites)) * 0.06)
    score *= max(0.7, 1.0 - min(0.3, math.log1p(max(0, rejects)) * 0.12))
    if str(payload.get("source") or "").strip() == "__self_evo__":
        score *= 1.05
    confidence = payload.get("provenance_confidence")
    if confidence not in (None, ""):
        try:
            parsed = float(confidence)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            bounded = max(0.0, min(1.0, parsed))
            score *= 0.85 + 0.15 * bounded
    return max(0.85, min(1.25, score))


def is_staged(payload: Mapping[str, Any]) -> bool:
    """True when a point is waiting out of brief and default search."""
    value = payload.get("staging")
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def _payload_count(payload: Mapping[str, Any], key: str) -> int:
    try:
        number = int(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def is_workflow(payload: Mapping[str, Any]) -> bool:
    return str(payload.get("category") or "").strip().lower() == "workflow"


def skill_draft_minimum(raw: str | None) -> int:
    """Successes or retrievals required before a workflow becomes a draft. Blank means 3."""
    text = (raw or "").strip()
    if text.isdigit() and int(text) >= 1:
        return int(text)
    return 3


def is_skill_draft_candidate(payload: Mapping[str, Any], minimum: int) -> bool:
    """A workflow with no failures and enough successes or retrievals.

    `success_count` only rises on useful feedback, which production rarely
    repeats, so `access_count` from search hits also qualifies. Hidden points
    stay out.
    """
    if minimum < 1 or not is_workflow(payload) or is_hidden(payload):
        return False
    fail = _payload_count(payload, "fail_count")
    if fail != 0:
        return False
    success = _payload_count(payload, "success_count")
    access = _payload_count(payload, "access_count")
    return success >= minimum or access >= minimum


_SKILL_STEP_LINE = re.compile(r"(?m)^\s*(?:步骤\s*)?[1-9]\d?(?:[.)、]|）)\s*\S")
_SKILL_STEP_INLINE = re.compile(r"(?:步骤\s*[1-9]\d?|(?<![\d.])[1-9]\d?[.)、）]\s+\S)")
_SKILL_ORDER = re.compile(r"先.{0,60}再|首先|然后|接着|之后|最后|依次")
_SKILL_ACTION = re.compile(
    r"执行|运行|安装|重启|备份|部署|提交|推送|拉取|检查|确认|写入|复制|"
    r"启动|停止|授权|验证|构建|编译|下载|上传|替换|回滚|加入|编写|更新|"
    r"join|curl|ssh|systemctl|npm |git |mvn |pytest|cargo "
)
_SKILL_FLOW = re.compile(r"步骤|流程|做法|方式|方法")
_SKILL_SCENE = re.compile(r"部署|安装|启动|迁移|备份")


def looks_like_skill_draft(text: str) -> bool:
    """True when the text has ordered steps a skill draft can keep.

    One-line conventions, gotchas, and preferences stay in the memory store.
    IP addresses and decimals are not counted as step numbers.
    """
    body = (text or "").strip()
    if not body:
        return False
    steps = max(len(_SKILL_STEP_LINE.findall(body)), len(_SKILL_STEP_INLINE.findall(body)))
    if steps >= 2:
        return True
    actions = len(_SKILL_ACTION.findall(body))
    if _SKILL_ORDER.search(body) and actions >= 1:
        return True
    if _SKILL_FLOW.search(body) and actions >= 2 and len(body) >= 80:
        return True
    return len(body) >= 100 and actions >= 3 and _SKILL_SCENE.search(body) is not None


def workflow_recheck(payload: Mapping[str, Any]) -> bool:
    """Two failures and no successes drop a workflow from the default brief.

    The point stays stored. Search and memory_get still return it.
    """
    if not is_workflow(payload):
        return False
    return (
        _payload_count(payload, "fail_count") >= 2 and _payload_count(payload, "success_count") == 0
    )


# Writer names are matched case-insensitively. A name listed as both high and
# low is low, so an operator override cannot accidentally trust a denied writer.
TRUST_TIERS = ("high", "normal", "low")
TRUST_HIGH_BUILTIN = frozenset({"user", "operator", "dashboard"})
TRUST_LOW_BUILTIN = frozenset({"hook", "untrusted"})
# Historical transcript import. Not a builtin low name: the absorb write unions
# it into the low set for that call, the same rule as AI_MEMORY_TRUST_LOW=import.
IMPORT_WRITER = "import"
STAGING_LOW_TRUST = "low_trust"


def parse_trust_names(raw: str | None) -> frozenset[str]:
    """Comma-separated writer names. Blank segments are ignored."""
    names: set[str] = set()
    for part in (raw or "").split(","):
        name = part.strip().lower()[:64]
        if name:
            names.add(name)
    return frozenset(names)


def parse_trust_default(raw: str | None) -> str:
    """Read AI_MEMORY_TRUST_DEFAULT. Blank means normal. Unknown values fail startup."""
    value = (raw or "").strip().lower()
    if not value:
        return "normal"
    if value not in TRUST_TIERS:
        allowed = ", ".join(TRUST_TIERS)
        raise RuntimeError(f"AI_MEMORY_TRUST_DEFAULT must be one of: {allowed}, got {raw!r}")
    return value


def trust_tier(
    writer: str | None,
    *,
    high: frozenset[str],
    low: frozenset[str],
    default: str = "normal",
) -> str:
    """Map a provenance writer onto high, normal, or low.

    A missing writer uses `default`, so today's clients that omit the field
    stay on the normal path. Lookup is case-insensitive and capped at 64
    characters, matching the stored provenance_writer.
    """
    chosen = default if default in TRUST_TIERS else "normal"
    name = (writer or "").strip().lower()[:64]
    if not name:
        return chosen
    if name in low:
        return "low"
    if name in high:
        return "high"
    return chosen


def import_trust_extra(writer: str | None) -> frozenset[str]:
    """Low-trust names added for this absorb write.

    `import` is included so a historical transcript stays in staging even when
    the process was started without AI_MEMORY_TRUST_LOW=import. Any other writer,
    including the hook default, adds nothing.
    """
    name = (writer or "").strip().lower()[:64]
    if name == IMPORT_WRITER:
        return frozenset({IMPORT_WRITER})
    return frozenset()


def stages_for_trust(tier: str, payload: Mapping[str, Any]) -> bool:
    """Low-trust writes wait in staging. Excluded layers never do."""
    return tier == "low" and not staging_excluded(payload)


# Organized products wait in the review queue. Daily summaries are included.
# Core slots, document chunks, and command or path lines are not.
REVIEW_TOOLS = (
    "distill",
    "evolve",
    "summary",
    "absorb",
    "injection",
    "gap_cluster",
    "pii",
    "fact_audit",
    "cross_scope",
)
REVIEW_STATUSES = ("pending", "accepted", "rejected")
# `all` queues every eligible product; `low_trust` queues only what write-time
# staging already held back, and lets the rest into search without a human.
REVIEW_SCOPE_CHOICES = ("all", "low_trust")
# Buckets the nightly triage may decide on its own. `hold` is never applied: it
# exists to mark the rows a human still has to read.
TRIAGE_APPLY_CHOICES = ("reject", "accept", "suggest")
_TRIAGE_DEFAULT_BUCKETS = ("reject", "accept")


def parse_clock(value: str | None, fallback: tuple[int, int]) -> tuple[int, int]:
    """`HH:MM` in local time. Anything unparsable falls back instead of raising.

    A typo in the settings page should not stop the service from starting; the
    caller logs the fallback so the mistake is still visible in the log.
    """
    text = (value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if match is None:
        return fallback
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return fallback
    return hour, minute


def parse_triage_buckets(value: str | None) -> tuple[str, ...]:
    """Comma-separated bucket names, unknown segments dropped.

    An empty result falls back to `reject,accept`: a page save that leaves the
    field blank must not turn the nightly pass into a no-op nobody noticed.
    """
    chosen = tuple(
        segment
        for segment in (part.strip().lower() for part in (value or "").split(","))
        if segment in TRIAGE_APPLY_CHOICES
    )
    return chosen or _TRIAGE_DEFAULT_BUCKETS


def review_eligible(payload: Mapping[str, Any]) -> bool:
    """True when a stored point may take a review-queue row.

    Daily summaries are eligible. Core slots, document chunks, and command or
    path lines are not. This is separate from staging: a summary stays out of
    the confidence and trust staging rules and still enters the queue.
    """
    if is_core(payload):
        return False
    source = str(payload.get("source") or "").strip()
    if source == "document":
        return False
    category = str(payload.get("category") or "").strip().lower()
    if category == "command":
        return False
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and looks_like_command(value):
            return False
    return True


def parse_review_scope(value: str | None) -> str:
    """`low_trust` only when spelled exactly; anything else keeps full review."""
    text = (value or "").strip().lower().replace("-", "_")
    return "low_trust" if text == "low_trust" else "all"


def needs_review(
    payload: Mapping[str, Any], scope: str, *, low_writers: Collection[str] = ()
) -> bool:
    """True when a product should wait for a human before default search.

    `all` queues every eligible product. `low_trust` trusts the write-time
    staging decision instead of repeating it, so a product that already passed
    the trust and confidence gates goes straight into search and only the ones
    held back there wait here.

    Two signals count as held back, and either one is enough: the staging flag,
    and the writer name being on the low-trust list. The second covers a product
    whose staging was cleared after the write — a hook product that reflect later
    promoted would otherwise skip review entirely. Summaries stay queued either
    way: they never enter ranked search, so the gate says nothing about them and
    the queue is the only place they show up.
    """
    if scope != "low_trust":
        return True
    if is_summary_layer(payload):
        return True
    if is_staged(payload):
        return True
    writer = str(payload.get("provenance_writer") or "").strip().lower()
    if not writer:
        return False
    return writer in {str(name).strip().lower() for name in low_writers}


def review_blocks_retrieval(status: str | None) -> bool:
    """Pending and rejected rows stay out of default retrieval when the gate is on."""
    return status in {"pending", "rejected"}


def staging_excluded(payload: Mapping[str, Any]) -> bool:
    """Core, documents, daily summaries, and command or path lines stay out of staging."""
    if is_core(payload):
        return True
    source = str(payload.get("source") or "").strip()
    if source in {"document", "daily_summary"}:
        return True
    category = str(payload.get("category") or "").strip().lower()
    if category in {"command", "summary"}:
        return True
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return looks_like_command(value)
    return False


def normalize_confidence(value: Any) -> float | None:
    """Accept 0..1 float or blank. Invalid values raise ValueError."""
    if value is None or value == "":
        return None
    try:
        score = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("provenance_confidence must be a number between 0 and 1") from exc
    if score < 0 or score > 1:
        raise ValueError("provenance_confidence must be a number between 0 and 1")
    return score


def provenance_fields(
    *,
    writer: str | None = None,
    method: str | None = None,
    confidence: Any = None,
    source_ref: str | None = None,
    scope_key: str | None = None,
) -> dict[str, Any]:
    """Build flat provenance payload fields bound to a scope key."""
    fields: dict[str, Any] = {}
    if writer and str(writer).strip():
        fields["provenance_writer"] = str(writer).strip()[:64]
    if method and str(method).strip():
        fields["provenance_method"] = str(method).strip()[:64]
    conf = normalize_confidence(confidence)
    if conf is not None:
        fields["provenance_confidence"] = round(conf, 3)
    if source_ref and str(source_ref).strip():
        fields["provenance_ref"] = str(source_ref).strip()[:256]
    if scope_key and str(scope_key).strip():
        fields["provenance_scope"] = str(scope_key).strip()[:128]
    return fields


def provenance_scope_mismatch(
    payload: Mapping[str, Any], *, expected_scope: str | None
) -> str | None:
    """Return an error when an incoming provenance_scope disagrees with the write scope."""
    declared = payload.get("provenance_scope")
    if declared is None or declared == "" or expected_scope is None:
        return None
    if str(declared).strip() != str(expected_scope).strip():
        return "provenance_scope does not match the target project/global scope"
    return None


def parse_sensitivity(value: str | None) -> str | None:
    """Blank means normal. Unknown names are rejected by the caller."""
    text = (value or "").strip().lower()
    if not text:
        return "normal"
    if text in {"normal", "private"}:
        return text
    return None


def is_private(payload: Mapping[str, Any]) -> bool:
    return str(payload.get("sensitivity") or "").strip().lower() == "private"


def private_expiration(today: date | None = None) -> str:
    """Default lifetime of a private memory: 90 UTC days from today."""
    day = today or datetime.now(UTC).date()
    return (day + timedelta(days=90)).isoformat()


def normalize_expiration_date(value: str | None) -> str | None:
    """Accept `YYYY-MM-DD`. Blank means unset. Anything else raises ValueError."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError("expiration_date must be YYYY-MM-DD") from exc


def _shift_months(day: date, months: int) -> date:
    index = day.month - 1 + months
    year, month0 = divmod(index, 12)
    month = month0 + 1
    last = calendar.monthrange(day.year + year, month)[1]
    return date(day.year + year, month, min(day.day, last))


def relative_expiration(text: str, anchor: datetime | None) -> str | None:
    """Earliest `YYYY-MM-DD` named by a relative phrase, or None.

    `anchor` is the episode's timezone-aware `created_at`. A missing anchor
    or a naive datetime produces no date. Phrases are measured from the
    anchor's own calendar date: 今天/今日, 明天/明日, 后天, 下周 (seven days),
    下个月/下月 (the same day next month, clamped to that month's last day),
    and `N天后` / `N天以后` for an integer N from 1 to 365. Several phrases
    in one sentence keep the earliest date.
    """
    if not isinstance(anchor, datetime) or anchor.tzinfo is None or not text:
        return None
    body = unicodedata.normalize("NFKC", text)
    base = anchor.date()
    found: list[date] = []
    for phrase, offset in _RELATIVE_OFFSETS:
        if phrase in body:
            found.append(base + timedelta(days=offset))
    if _RELATIVE_MONTH.search(body):
        found.append(_shift_months(base, 1))
    for match in _RELATIVE_DAY.finditer(body):
        count = int(match.group(1))
        if 1 <= count <= 365:
            found.append(base + timedelta(days=count))
    if not found:
        return None
    return min(found).isoformat()


def is_valid_category(category: str | None) -> bool:
    value = (category or "").strip().lower()
    return value in CATEGORIES or value == "auto"


def infer_category(text: str) -> str:
    """Cheap rule-based category guess; used when category="auto"."""
    lowered = text.lower()
    if any(
        key in lowered
        for key in ("坑", "踩坑", "注意", "不要", "别再", "avoid", "gotcha", "regression", "trap")
    ):
        return "gotcha"
    if any(
        key in lowered
        for key in ("决定", "采用", "改成", "切换", "decided", "chose", "we use", "instead of")
    ):
        return "decision"
    if any(
        key in lowered for key in ("偏好", "习惯", "prefer", "always use", "never use", "我总是")
    ):
        return "preference"
    if _COMMAND_RE.search(text):
        return "command"
    return "fact"


def is_numbered_procedure(text: str, *, max_items: int = MAX_SPLIT_ITEMS) -> bool:
    """True when the text is one ordered procedure that must stay in order.

    Two to `max_items` lines shaped like `1.` / `1)` / `1、`, plus at most one
    lead-in line. Dash and star lists are facts and stay splittable.
    """
    lines = text.splitlines()
    if len(lines) < 2:
        return False
    bullets = 0
    numbered = 0
    for line in lines:
        match = _BULLET_RE.match(line)
        if not match or not match.group(1).strip():
            continue
        bullets += 1
        if _NUMBERED_RE.match(line):
            numbered += 1
    nonempty = sum(1 for line in lines if line.strip())
    return 2 <= numbered <= max_items and numbered == bullets and numbered >= nonempty - 1


def split_memories(text: str, *, max_items: int = MAX_SPLIT_ITEMS) -> list[str]:
    """Structural extraction instead of LLM extraction.

    A dash or star list is already a set of atomic facts, so store them
    separately verbatim. A numbered procedure stays one memory so step order
    survives. A single lead-in line before the list is allowed; longer dumps
    are stored whole to avoid dozens of round trips.
    """
    if is_numbered_procedure(text, max_items=max_items):
        return [text]
    lines = text.splitlines()
    if len(lines) < 2:
        return [text]
    bullets = []
    for line in lines:
        match = _BULLET_RE.match(line)
        if match:
            bullets.append(match.group(1).strip())
    nonempty = [line for line in lines if line.strip()]
    if 2 <= len(bullets) <= max_items and len(bullets) >= len(nonempty) - 1:
        cleaned = [bullet for bullet in bullets if bullet]
        if cleaned:
            return cleaned
    return [text]


def clean_project(project: str | None) -> str | None:
    """Normalize a repository path so both clients hash to one scope."""
    if project is None:
        return None
    value = str(project).strip().replace("\\", "/").rstrip("/")
    if not value:
        return None
    normalized = os.path.normpath(value).replace("\\", "/")
    return normalized or None


@dataclass(frozen=True)
class ProjectRef:
    """Canonical project identity. `key` is what gets hashed into the Qdrant user id."""

    key: str
    label: str
    kind: str
    legacy_key: str | None = None


def _scope_user_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}"


def project_user_id(key: str) -> str:
    """Scope id. Drive-letter paths arrive already folded; other path keys keep case so
    distinct Linux paths stay distinct."""
    return _scope_user_id("project", key)


_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def group_user_id(key: str) -> str:
    """Scope id for a shared group. The slug is not a tenant and not a project path."""
    return _scope_user_id("group", key)


def resolve_group(group: str | None) -> tuple[str | None, str | None]:
    """Normalize a group slug. Blank means no group. Paths and spaces are rejected."""
    if group is None:
        return None, None
    raw = str(group).strip()
    if not raw:
        return None, None
    if _GROUP_RE.fullmatch(raw) is None:
        return None, "group must be a slug of letters, digits, dot, dash, or underscore"
    return raw, None


def _canonical_remote(host: str, path: str) -> str | None:
    cleaned_host = host.strip().lower().strip(".")
    cleaned_path = path.strip().strip("/")
    if cleaned_path.lower().endswith(".git"):
        cleaned_path = cleaned_path[: -len(".git")]
    cleaned_path = cleaned_path.strip("/")
    if not cleaned_host or not cleaned_path or "/" not in cleaned_path:
        return None
    return f"{cleaned_host}/{cleaned_path.lower()}"


def resolve_project(project: str | None) -> tuple[ProjectRef | None, str | None]:
    """Classify a client project argument.

    Returns `(None, None)` for global memory. Otherwise `(ref, None)` or `(None, error)`.

    Kinds:
    - `remote`: git URL, SVN URL (`svn://`, `svn+ssh://`), `git@host:org/repo`, or
      `host/org/repo` (host contains a dot). Canonical key is `host/org/repo`,
      lowercased, without `.git`. SVN URLs keep their port.
    - `name`: a single slug with no slash. This is the stable id to use going forward.
    - `path`: anything with a slash or a drive letter. A drive-letter path is
      folded to lower case because Windows is case-insensitive; the original
      spelling is kept as `legacy_key` so rows written before the fold are still
      read. Other paths keep their case (POSIX is case-sensitive) and also keep a
      folded `legacy_key` for rows written by older clients.
    """
    if project is None:
        return None, None
    raw = str(project).strip()
    if not raw:
        return None, None
    slashed = raw.replace("\\", "/")

    remote = None
    for pattern in (_GIT_SCP, _GIT_URL, _SVN_URL):
        match = pattern.match(slashed)
        if match:
            remote = _canonical_remote(match.group("host"), match.group("path"))
            break
    if remote is None and _REMOTE_PREFIX.match(slashed):
        return None, "unrecognized git remote"
    if remote is None:
        match = _GIT_SHORTHAND.match(slashed.strip("/"))
        if match:
            remote = _canonical_remote(match.group("host"), match.group("path"))
    if remote is not None:
        return ProjectRef(key=remote, label=remote, kind="remote"), None

    if "/" in slashed or re.match(r"^[A-Za-z]:", slashed):
        cleaned = clean_project(slashed)
        if cleaned is None:
            return None, "project path is empty"
        if _WINDOWS_PATH.match(cleaned):
            # Fold the whole path, not just the spelling: "C:/Work/Repo" and
            # "c:/work/repo" are the same directory on every Windows volume, and
            # keeping case split one project into two scopes (7 rows in one, 23 in
            # the other on the live collection). Older clients already wrote the
            # folded form, so folding also points new writes at the fuller scope.
            key = cleaned.lower()
            legacy = cleaned if cleaned != key else None
        else:
            key = cleaned
            folded = cleaned.lower()
            legacy = folded if folded != cleaned else None
        return ProjectRef(key=key, label=cleaned, kind="path", legacy_key=legacy), None

    if _NAME.fullmatch(slashed):
        name = slashed.lower()
        return ProjectRef(key=name, label=name, kind="name"), None
    return None, "project must be a git remote, a slug, or a repository path"
