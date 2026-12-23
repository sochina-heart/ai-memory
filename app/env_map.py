"""Read-only map from page configuration fields to environment variable names.

Every FieldSpec carries its own env binding as a literal string; there is no
central prefix switch yet. This module lists that mapping for the settings page
together with the current value/source of each field and the reserved
compatibility alias layer (ALIAS_PREFIXES).

Profile rows store field names without any prefix, so changing an env prefix
never rewrites data/secrets.sqlite; instead aliases are resolved per field. When
an alternate prefix is added to ALIAS_PREFIXES later, every field reports the
candidate alias env names and whether they are currently set.
"""

from __future__ import annotations

import os
from typing import Any

from app import secret_store

ENV_PREFIX = "AI_MEMORY_"
# Reserved for a future old/new prefix compatibility window. Empty means no
# alias env vars are read or reported as active.
ALIAS_PREFIXES: tuple[str, ...] = ()


def env_aliases(name: str) -> list[str]:
    """Candidate alternate-prefix env names for one canonical env binding."""
    if not name:
        return []
    suffix = name[len(ENV_PREFIX) :] if name.startswith(ENV_PREFIX) else name
    return [f"{prefix}{suffix}" for prefix in ALIAS_PREFIXES]


def alias_status(name: str) -> list[dict[str, Any]]:
    """Alias env names with whether each is currently set in the process env."""
    return [
        {"env": candidate, "configured": bool(os.environ.get(candidate, "").strip())}
        for candidate in env_aliases(name)
    ]


def _sensitive(field: secret_store.FieldSpec, secret_field: bool) -> bool:
    """True when a value must never be returned by the map endpoint."""
    if secret_field:
        return True
    lowered = field.name.lower()
    if any(token in lowered for token in ("key", "secret", "token", "password")):
        return True
    env = field.env.upper()
    return any(token in env for token in ("SECRET", "KEY", "PASSWORD", "TOKEN"))


def _coerce(field: secret_store.FieldSpec, raw: str) -> Any:
    if field.input == "bool":
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if field.input == "int":
        try:
            return int(raw)
        except ValueError:
            return raw
    if field.input == "float":
        try:
            return float(raw)
        except ValueError:
            return raw
    return raw


def _selected_profiles() -> tuple[dict[str, tuple[dict[str, Any], dict[str, str]]], bool]:
    key_ready = bool(secret_store.resolve_key())
    store: secret_store.SecretStore | None = None
    found: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    if key_ready and secret_store.secrets_path().is_file():
        try:
            store = secret_store.open_default()
        except secret_store.SecretError:
            store = None
    try:
        if store is not None:
            for kind in secret_store.KINDS:
                opened = store.get_selected(kind)
                if opened is not None:
                    found[kind] = opened
    finally:
        if store is not None:
            store.close()
    return found, key_ready


def build_view() -> dict[str, Any]:
    """Every config field with its env binding, current source/value and aliases."""
    selected, key_ready = _selected_profiles()
    kinds_out: list[dict[str, Any]] = []
    env_count = 0
    for spec in secret_store.KINDS.values():
        public, secret = selected.get(spec.kind, ({}, {}))
        fields: list[dict[str, Any]] = []
        groups: list[tuple[bool, tuple[secret_store.FieldSpec, ...]]] = [
            (False, spec.public),
            (True, spec.secret),
        ]
        for secret_field, source_fields in groups:
            for field in source_fields:
                if field.hidden:
                    continue
                if secret_field:
                    has_value = bool(secret.get(field.name))
                else:
                    raw_value = public.get(field.name)
                    has_value = raw_value is not None and raw_value != ""
                env_value = os.environ.get(field.env, "").strip() if field.env else ""
                if has_value:
                    source = "profile"
                elif env_value:
                    source = "env"
                else:
                    source = "default"
                sensitive = _sensitive(field, secret_field)
                value: Any = None
                if not sensitive:
                    if source == "profile":
                        value = public.get(field.name)
                    elif source == "env":
                        value = _coerce(field, env_value)
                item: dict[str, Any] = {
                    "name": field.name,
                    "label": field.label,
                    "secret": sensitive,
                    "env": field.env,
                    "source": source,
                    "value": value,
                    "configured": bool(has_value or source == "env"),
                    "aliases": alias_status(field.env),
                }
                if field.input != "text":
                    item["input"] = field.input
                if field.group:
                    item["group"] = field.group
                if field.optional:
                    item["optional"] = True
                fields.append(item)
                if field.env:
                    env_count += 1
        kinds_out.append(
            {
                "kind": spec.kind,
                "label": spec.label,
                "retired": spec.retired,
                "deprecated": spec.deprecated,
                "fields": fields,
            }
        )
    return {
        "ok": True,
        "prefix": ENV_PREFIX,
        "alias_prefixes": list(ALIAS_PREFIXES),
        "alias_enabled": bool(ALIAS_PREFIXES),
        "key_ready": key_ready,
        "overlay_enabled": not secret_store.overlay_disabled(),
        "count": env_count,
        "kinds": kinds_out,
    }
