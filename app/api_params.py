"""Query and body checks shared by the dashboard handlers.

Every dashboard route reads strings out of a query map or JSON body. These keep
the error text and the accepted range in one place, so the same field does not
get two different rules on two routes.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any


def blank(value: str | None) -> str | None:
    """Trim a query value. Empty becomes None so callers can use `or`."""
    if value is None or not value.strip():
        return None
    return value.strip()


def boolean(value: str | None, default: bool, name: str) -> tuple[bool, str | None]:
    """Read `1/true` and `0/false`. Anything else is an error, not a default."""
    if value is None:
        return default, None
    if value.lower() in {"1", "true"}:
        return True, None
    if value.lower() in {"0", "false"}:
        return False, None
    return default, f"{name} must be true or false"


def integer(
    value: str | None, default: int, low: int, high: int, name: str
) -> tuple[int, str | None]:
    """Read a whole number from a query value, bounded on both ends."""
    if value is None:
        return default, None
    if not value.isdigit():
        return default, f"{name} must be an integer between {low} and {high}"
    number = int(value)
    if number < low or number > high:
        return default, f"{name} must be an integer between {low} and {high}"
    return number, None


def stamp_filter(value: str | None, name: str) -> tuple[str, str | None]:
    """Normalize a user-supplied timestamp to the UTC format stored in history."""
    text = blank(value)
    if text is None:
        return "", None
    if len(text) > 40:
        return "", f"{name} must be an ISO date or timestamp"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return "", f"{name} must be an ISO date or timestamp"
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds"), None


def json_bool(body: Mapping[str, Any], key: str, default: bool) -> tuple[bool, str | None]:
    """Read a JSON boolean. A string `"true"` is rejected on purpose."""
    if key not in body:
        return default, None
    value = body[key]
    if isinstance(value, bool):
        return value, None
    return default, f"{key} must be true or false"


def json_optional_float(
    body: Mapping[str, Any], key: str, low: float, high: float
) -> tuple[float | None, str | None]:
    """Read an optional JSON number. Missing stays None. `true` is not `1`."""
    if key not in body or body[key] is None:
        return None, None
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{key} must be a number between {low:g} and {high:g}"
    number = float(value)
    if number < low or number > high:
        return None, f"{key} must be a number between {low:g} and {high:g}"
    return number, None


def json_int(
    body: Mapping[str, Any], key: str, default: int, low: int, high: int
) -> tuple[int, str | None]:
    """Read a JSON integer, bounded. `true` is not `1`."""
    if key not in body or body[key] is None:
        return default, None
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, int):
        return default, f"{key} must be an integer between {low} and {high}"
    if value < low or value > high:
        return default, f"{key} must be an integer between {low} and {high}"
    return value, None
