import hashlib
import logging
from datetime import UTC, datetime, timedelta

import pytest

from app.policy import (
    POINTER_MAX_CHARS,
    STORAGE_COLD,
    STORAGE_HOT,
    SecretSpan,
    access_factor,
    carries_redaction,
    clean_project,
    contains_secret,
    core_slot_limit,
    core_slot_of,
    infer_category,
    is_cold,
    is_expired,
    is_hidden,
    is_numbered_procedure,
    is_superseded,
    is_valid_category,
    log_screen,
    normalize_confidence,
    normalize_expiration_date,
    parse_as_of,
    parse_core_slot,
    pointer_note,
    project_user_id,
    provenance_fields,
    provenance_scope_mismatch,
    quality_factor,
    resolve_project,
    screen,
    should_cold,
    split_memories,
    storage_tier,
    text_digest,
    walk_version_chain,
    with_pointer,
)


@pytest.mark.parametrize(
    "text",
    [
        "ANTHROPIC_API_KEY=sk-ant-1234567890abcdef",
        "password: hunter2hunter2",
        "token = ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "aws AKIAABCDEFGHIJKLMNOP",
        "postgres://ai-memory:ai-memory-secret@127.0.0.1:5432/ai-memory",
        (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
            ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
            ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        ),
        "密码：hunter2hunter2",
    ],
)
def test_contains_secret_flags_credentials(text: str) -> None:
    assert contains_secret(text)


@pytest.mark.parametrize(
    "text",
    [
        "token: refresh flow",
        "the password lives in .env, never in git",
        "端口 8765，路径 app/ai_memory_mcp.py",
        "密钥轮换流程写在文档里",
        "https://github.com/org/repo",
    ],
)
def test_contains_secret_allows_plain_prose(text: str) -> None:
    assert not contains_secret(text)


class _SpanGuard:
    def __init__(self, needle: str) -> None:
        self.needle = needle

    def detect(self, text: str) -> list[SecretSpan]:
        start = text.find(self.needle)
        if start < 0:
            return []
        return [SecretSpan(start, start + len(self.needle), "common_secret", "model")]


class _BrokenGuard:
    def detect(self, text: str) -> list[SecretSpan]:
        del text
        raise RuntimeError("guard down")


def test_core_slots_split_the_budget_and_keep_old_points_as_who() -> None:
    assert parse_core_slot("") == "who"
    assert parse_core_slot("TASK") == "task"
    assert parse_core_slot("persona") is None
    assert core_slot_of({}) == "who"
    assert core_slot_of({"core_slot": "where"}) == "where"
    assert core_slot_limit("who", 2000) == 1000
    assert core_slot_limit("where", 2000) == 500
    assert core_slot_limit("task", 2000) == 500
    assert (
        core_slot_limit("who", 2000)
        + core_slot_limit("where", 2000)
        + core_slot_limit("task", 2000)
        == 2000
    )


def test_screen_regex_redacts_and_leaves_the_sentence() -> None:
    result = screen("note the password: hunter2hunter2 in the runbook", "regex")

    assert result.action == "redact"
    assert "hunter2" not in result.text
    assert "[REDACTED:assignment]" in result.text
    assert result.redactions == ("assignment",)
    assert result.regex_only == 1
    assert result.model_status == "off"
    assert not contains_secret(result.text)


def test_entropy_redacts_a_random_token_beside_a_secret_word() -> None:
    token = "Ab3+Cd9/Ef2-Gh8_Ij4=Kl7+Mn1xOp5"
    result = screen(f"密钥是 {token} 记在本地", "regex")

    assert result.action == "redact"
    assert token not in result.text
    assert "[REDACTED:entropy]" in result.text


def test_entropy_ignores_format_talk_plain_text_and_a_bare_token() -> None:
    token = "Ab3+Cd9/Ef2-Gh8_Ij4=Kl7+Mn1xOp5"
    samples = (
        "key 格式是 sk- 开头，48 位",
        "这是一段普通中文，没有凭据",
        token,
        "password " + ("a" * 32),
    )
    for text in samples:
        result = screen(text, "regex")
        assert result.action == "store"
        assert result.text == text


def test_screen_rejects_when_redaction_eats_the_text() -> None:
    secret = "sk-" + ("a" * 48)
    result = screen(secret, "regex")

    assert result.action == "reject"
    assert result.chars_out == 0
    assert result.text == secret


def test_screen_both_unions_regex_and_model() -> None:
    text = "password: hunter2hunter2 plus MODELSECRET tail"
    result = screen(text, "both", _SpanGuard("MODELSECRET"))

    assert result.action == "redact"
    assert "hunter2" not in result.text
    assert "MODELSECRET" not in result.text
    assert result.regex_only == 1
    assert result.model_only == 1
    assert result.overlap == 0
    assert result.model_status == "ok"


def test_screen_model_policy_ignores_regex_only_hits() -> None:
    text = "password: hunter2hunter2 stays under model policy"
    result = screen(text, "model", _SpanGuard("absent"))

    assert result.action == "store"
    assert result.text == text
    assert result.regex_only == 1
    assert result.model_only == 0


def test_screen_allow_keeps_the_original() -> None:
    text = "password: hunter2hunter2"
    result = screen(text, "allow", _SpanGuard("password"))

    assert result.action == "store"
    assert result.text == text
    assert result.regex_kinds["assignment"] == 1


def test_screen_reject_on_either_detector() -> None:
    assert screen("hello", "reject", _SpanGuard("nope")).action == "store"
    assert screen("password: hunter2hunter2", "reject", _SpanGuard("nope")).action == "reject"
    assert screen("see MODELSECRET", "reject", _SpanGuard("MODELSECRET")).action == "reject"


def test_screen_required_model_failure_rejects() -> None:
    assert screen("plain note", "both", None).action == "reject"
    assert screen("plain note", "both", _BrokenGuard()).action == "reject"
    assert screen("plain note", "model", None).model_status == "off"
    kept = screen("password: hunter2hunter2", "regex", _BrokenGuard())
    assert kept.action == "redact"
    assert kept.model_status == "error"


def test_log_screen_omits_the_secret_text() -> None:
    result = screen("password: hunter2hunter2", "regex")
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger = logging.getLogger("ai-memory-mcp.secret")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        log_screen("memory_add", result)
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    message = records[0].getMessage()
    assert "hunter2" not in message
    assert "regex_only=1" in message
    assert "model_status=off" in message
    assert "action=redact" in message


def test_text_digest_ignores_case_width_whitespace_and_trailing_punctuation() -> None:
    assert text_digest("ＴＬＳ  端口：8765。") == text_digest("tls 端口:8765")


def test_is_expired_accepts_z_suffix_naive_timestamps_and_garbage() -> None:
    now = datetime(2026, 11, 29, tzinfo=UTC)

    assert is_expired({"expiration_date": "2026-11-28T00:00:00Z"}, now=now)
    assert is_expired({"expiration_date": "2026-11-28T00:00:00"}, now=now)
    assert not is_expired({"expiration_date": "2026-11-30T00:00:00+00:00"}, now=now)
    assert not is_expired({"expiration_date": "not-a-date"}, now=now)
    assert not is_expired({}, now=now)


def test_split_memories_extracts_bullets_after_a_lead_in() -> None:
    text = "本次结论：\n- 端口 8765\n- 使用 Qdrant"

    assert split_memories(text) == ["端口 8765", "使用 Qdrant"]


def test_split_memories_keeps_long_dumps_whole() -> None:
    text = "\n".join(f"- 条目 {index}" for index in range(30))

    assert split_memories(text) == [text]


def test_split_memories_does_not_split_a_single_bullet() -> None:
    assert split_memories("- 只有一条") == ["- 只有一条"]


def test_numbered_procedure_stays_whole_while_dash_lists_still_split() -> None:
    steps = "部署：\n1. rsync the tree\n2. uv sync\n3. systemctl restart"
    assert is_numbered_procedure(steps)
    assert split_memories(steps) == [steps]
    assert split_memories("1、同步代码\n2、安装依赖\n3、重启服务") == [
        "1、同步代码\n2、安装依赖\n3、重启服务"
    ]
    assert not is_numbered_procedure("- 端口 8765\n- 使用 Qdrant")
    assert not is_numbered_procedure("1. 只有一步")


def test_infer_category_rules() -> None:
    assert infer_category("踩坑：不要把 token 写进日志") == "gotcha"
    assert infer_category("决定改用 Qdrant") == "decision"
    assert infer_category("git status --short") == "command"
    assert infer_category("Qdrant 集合 ai-memory 有 92 个点") == "fact"


def test_category_validation_rejects_unknown_labels() -> None:
    assert is_valid_category("auto")
    assert is_valid_category("GOTCHA")
    assert not is_valid_category("note")
    assert not is_valid_category(None)


def test_clean_project_normalizes_separators_and_dot_segments() -> None:
    assert clean_project("D:\\repo\\app\\..\\app\\\\") == "D:/repo/app"
    assert clean_project("  /srv/repo//  ") == "/srv/repo"
    assert clean_project("   ") is None
    assert clean_project(None) is None


def test_date_only_expiration_lasts_through_that_utc_day() -> None:
    now = datetime(2026, 11, 29, 18, tzinfo=UTC)

    assert not is_expired({"expiration_date": "2026-11-29"}, now=now)
    assert is_expired({"expiration_date": "2026-11-28"}, now=now)
    assert is_superseded({"superseded_by": "mem-1"})
    assert not is_superseded({"superseded_by": "  "})
    assert is_hidden({"superseded_by": "mem-1"}, now=now)
    hangzhou = {
        "valid_from": "2026-03-01T23:59:59+00:00",
        "created_at": "2026-12-02T00:00:00+00:00",
    }
    beijing = {
        "superseded_by": "hz",
        "valid_to": "2026-03-01T23:59:59+00:00",
        "invalid_at": "2026-12-02T00:00:00+00:00",
        "created_at": "2025-01-01T00:00:00+00:00",
    }
    assert is_hidden(hangzhou, as_of=datetime(2026, 2, 1, tzinfo=UTC))
    assert not is_hidden(beijing, as_of=datetime(2026, 2, 1, tzinfo=UTC))
    assert not is_hidden(hangzhou, as_of=datetime(2026, 4, 1, tzinfo=UTC))
    assert is_hidden(beijing, as_of=datetime(2026, 4, 1, tzinfo=UTC))
    assert not is_hidden(
        {
            "superseded_by": "mem-1",
            "invalid_at": "2026-11-30T00:00:00+00:00",
            "created_at": "2026-11-01T00:00:00+00:00",
        },
        as_of=datetime(2026, 11, 29, tzinfo=UTC),
    )
    factor_now = access_factor(now, now=now)
    factor_old = access_factor(datetime(2026, 1, 1, tzinfo=UTC), now=now)
    assert factor_now == 1.5
    assert 0.3 <= factor_old < 0.5
    parsed, error = parse_as_of("2026-11-29")
    assert error is None and parsed is not None and parsed.date().isoformat() == "2026-11-29"
    assert normalize_expiration_date(" 2026-11-29 ") == "2026-11-29"
    assert normalize_expiration_date("  ") is None
    with pytest.raises(ValueError):
        normalize_expiration_date("11/29/2026")


def test_resolve_project_canonicalizes_remotes_and_names() -> None:
    remote, error = resolve_project("git@GitHub.com:Org/Repo.git")
    assert error is None
    assert remote is not None
    assert remote.key == "github.com/org/repo"
    assert remote.kind == "remote"
    assert remote.legacy_key is None

    url, _ = resolve_project("https://github.com/Org/Repo")
    ssh, _ = resolve_project("ssh://git@github.com/Org/Repo.git")
    short, _ = resolve_project("github.com/Org/Repo")
    assert url is not None and ssh is not None and short is not None
    assert url.key == ssh.key == short.key == remote.key
    assert project_user_id(remote.key) == project_user_id(url.key)

    name, name_error = resolve_project("AI-Memory")
    assert name_error is None
    assert name is not None
    assert name.kind == "name"
    assert name.key == "ai-memory"

    assert resolve_project(None) == (None, None)
    assert resolve_project("   ") == (None, None)
    bad, bad_error = resolve_project("not a project")
    assert bad is None
    assert bad_error is not None


def test_resolve_project_canonicalizes_svn_urls() -> None:
    ref, error = resolve_project("svn://172.31.19.20:8088/lcjsj/Diag-Pub/")
    assert error is None and ref is not None
    assert ref.kind == "remote"
    assert ref.key == "172.31.19.20:8088/lcjsj/diag-pub"
    assert ref.label == ref.key
    assert ref.legacy_key is None

    ssh, ssh_error = resolve_project("svn+ssh://user@SVN.Example.com/team/Repo")
    assert ssh_error is None and ssh is not None
    assert ssh.kind == "remote"
    assert ssh.key == "svn.example.com/team/repo"

    # Old SVN-derived path scopes hashed the same host:port/path string, so reads
    # keep working without a migration.
    legacy, legacy_error = resolve_project("172.31.19.20:8088/lcjsj/diag-pub")
    assert legacy_error is None and legacy is not None
    assert project_user_id(legacy.key) == project_user_id(ref.key)


def test_resolve_project_keeps_path_hashes_and_case_legacy() -> None:
    ref, error = resolve_project("D:\\Repo\\app\\..\\app\\\\")
    assert error is None
    assert ref is not None
    assert ref.kind == "path"
    # A drive-letter path folds to lower case: Windows volumes are case-insensitive,
    # and keeping case split one project into two scopes on the live collection.
    assert ref.key == "d:/repo/app"
    assert ref.legacy_key == "D:/Repo/app"
    assert ref.label == "D:/Repo/app"
    assert project_user_id(ref.key).startswith("project:")
    assert project_user_id(ref.key) != project_user_id(ref.legacy_key)

    spelled, _ = resolve_project("d:/repo/app")
    assert spelled is not None
    assert spelled.key == ref.key
    assert spelled.legacy_key is None

    folded, _ = resolve_project("/srv/repo")
    assert folded is not None
    assert folded.legacy_key is None
    assert project_user_id(folded.key) == "project:" + hashlib.sha256(b"/srv/repo").hexdigest()[:16]

    cased, _ = resolve_project("/srv/Repo")
    assert cased is not None
    assert cased.key == "/srv/Repo"
    assert cased.legacy_key == "/srv/repo"


def test_walk_version_chain_orders_oldest_to_newest() -> None:
    nodes = {
        "a": {"superseded_by": "b"},
        "b": {"supersedes": "a", "superseded_by": "c"},
        "c": {"supersedes": "b"},
    }

    assert walk_version_chain("b", nodes) == ["a", "b", "c"]
    assert walk_version_chain("missing", nodes) == []
    assert walk_version_chain("a", {"a": {"supersedes": "a", "superseded_by": "a"}}) == ["a"]


def test_storage_tier_and_should_cold() -> None:
    now = datetime(2026, 11, 30, tzinfo=UTC)
    assert storage_tier({}) == STORAGE_HOT
    assert storage_tier({"storage_tier": "cold"}) == STORAGE_COLD
    assert is_cold({"storage_tier": "COLD"})
    assert not should_cold({"core": True, "created_at": "2020-01-01T00:00:00+00:00"}, now=now)
    assert should_cold({"created_at": "2020-01-01T00:00:00+00:00"}, now=now)
    assert not should_cold({"last_accessed_at": now.isoformat()}, now=now)
    assert should_cold(
        {"last_accessed_at": (now - timedelta(days=64)).isoformat()},
        after_days=64,
        now=now,
    )
    assert not should_cold(
        {"last_accessed_at": (now - timedelta(days=63)).isoformat()},
        after_days=64,
        now=now,
    )
    assert not should_cold({"created_at": "2020-01-01T00:00:00+00:00"}, after_days=0, now=now)
    assert not should_cold(
        {"created_at": "2020-01-01T00:00:00+00:00", "last_accessed_at": now.isoformat()},
        now=now,
    )
    assert not should_cold(
        {
            "created_at": "2020-01-01T00:00:00+00:00",
            "superseded_by": "p2",
            "invalid_at": (now - timedelta(days=1)).isoformat(),
        },
        now=now,
    )
    with pytest.raises(TypeError):
        should_cold(
            {"created_at": "2020-01-01T00:00:00+00:00"},
            half_life_days=1,
            threshold=1.5,
            now=now,
        )


def test_quality_factor_boosts_facts_and_access_count() -> None:
    base = quality_factor({"category": "fact", "kind": "episode"})
    fact = quality_factor({"category": "fact", "kind": "fact"})
    decision = quality_factor({"category": "decision", "kind": "fact", "access_count": 20})
    cited = quality_factor({"category": "fact", "kind": "fact", "cite_count": 8})
    rejected = quality_factor({"category": "fact", "kind": "fact", "reject_count": 3})
    assert 0.85 <= base <= 1.25
    assert fact > base
    assert decision >= fact
    assert cited > fact
    assert rejected < fact
    assert quality_factor({"core": True, "category": "decision"}) == 1.0


def test_provenance_fields_bind_scope() -> None:
    fields = provenance_fields(
        writer="codex",
        method="typed",
        confidence=0.8,
        source_ref="chat:12",
        scope_key="ai-memory",
    )
    assert fields["provenance_scope"] == "ai-memory"
    assert fields["provenance_confidence"] == 0.8
    assert normalize_confidence(None) is None
    with pytest.raises(ValueError):
        normalize_confidence(2)
    assert provenance_scope_mismatch({"provenance_scope": "other"}, expected_scope="ai-memory")


def test_pointer_note_renders_the_location_and_stays_bounded() -> None:
    assert pointer_note(None) == ""
    assert pointer_note("   ") == ""
    assert pointer_note("  1Password:  prod-db ") == " → 真实值：1Password: prod-db"
    assert len(pointer_note("x" * 500)) == len(" → 真实值：") + POINTER_MAX_CHARS


def test_with_pointer_only_touches_a_redacted_text() -> None:
    note = pointer_note("1Password: prod-db")
    clean = "the queue lives on the server"
    marked = "the password is [REDACTED:assignment]"

    assert carries_redaction(clean) is False
    assert with_pointer(clean, note) == clean
    assert with_pointer(marked, note) == f"{marked}{note}"
    # Idempotent: a retried write must not stack two pointers.
    assert with_pointer(f"{marked}{note}", note) == f"{marked}{note}"
    assert with_pointer(marked, "") == marked


def test_screen_two_assignments_count_each_replacement() -> None:
    text = (
        "token: abcdefgh1234 and secret: watertiger5678 in the runbook "
        "are rotated together every quarter"
    )

    result = screen(text, "regex")

    assert result.action == "redact"
    assert result.redactions == ("assignment",)
    assert result.redaction_counts == {"assignment": 2}


def test_screen_without_a_hit_has_no_redaction_counts() -> None:
    result = screen("plain note about port 8765", "regex")

    assert result.action == "store"
    assert result.redactions == ()
    assert result.redaction_counts is None


def test_rejected_screen_has_no_redaction_counts() -> None:
    result = screen("sk-" + ("a" * 48), "regex")

    assert result.action == "reject"
    assert result.redactions == ()
    assert result.redaction_counts is None
