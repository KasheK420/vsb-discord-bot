"""
Unit tests for the pure (Discord/DB-free) building blocks of the onboarding
extras cog:

  * compute_expiry  — duration string -> absolute UTC expiry (reuses the shared
    parse_duration, so we mainly assert the arithmetic + error propagation),
  * format_member_ordinal / member_count_caption — welcome-card text,
  * parse_role_ids  — defensive JSONB normalisation for the autorole table.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_onboarding_extras.py -v
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.onboarding_extras_cog import (  # noqa: E402
    compute_expiry,
    format_member_ordinal,
    member_count_caption,
)
from bot.database.queries.onboarding_extras_queries import parse_role_ids  # noqa: E402
from bot.utils.utility_logic import DurationError  # noqa: E402


# --------------------------------------------------------------------------- #
# compute_expiry
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "duration,seconds",
    [
        ("30m", 1800),
        ("1h", 3600),
        ("1d", 86400),
        ("7d", 7 * 86400),
        ("1d2h30m", 86400 + 7200 + 1800),
    ],
)
def test_compute_expiry_adds_correct_offset(duration, seconds):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert compute_expiry(now, duration) == now + timedelta(seconds=seconds)


def test_compute_expiry_preserves_timezone():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    out = compute_expiry(now, "1h")
    assert out.tzinfo is timezone.utc


def test_compute_expiry_is_in_the_future():
    now = datetime.now(timezone.utc)
    assert compute_expiry(now, "1d") > now


@pytest.mark.parametrize("bad", ["", "abc", "10", "10x", "0s", "400d"])
def test_compute_expiry_invalid_raises(bad):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(DurationError):
        compute_expiry(now, bad)


# --------------------------------------------------------------------------- #
# welcome card text helpers
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "count,expected",
    [
        (1, "#1"),
        (42, "#42"),
        (1000, "#1000"),
        (0, "#1"),       # clamp non-positive
        (-5, "#1"),      # clamp negative
    ],
)
def test_format_member_ordinal(count, expected):
    assert format_member_ordinal(count) == expected


def test_format_member_ordinal_handles_garbage():
    assert format_member_ordinal(None) == "#1"  # type: ignore[arg-type]
    assert format_member_ordinal("oops") == "#1"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, "Jsi náš 1. člen!"),
        (42, "Jsi náš 42. člen!"),
        (0, "Jsi náš 1. člen!"),
    ],
)
def test_member_count_caption(count, expected):
    assert member_count_caption(count) == expected


# --------------------------------------------------------------------------- #
# parse_role_ids
# --------------------------------------------------------------------------- #

def test_parse_role_ids_from_list():
    assert parse_role_ids([1, 2, 3]) == [1, 2, 3]


def test_parse_role_ids_from_json_string():
    assert parse_role_ids("[10, 20, 30]") == [10, 20, 30]


def test_parse_role_ids_dedupes_preserving_order():
    assert parse_role_ids([5, 5, 7, 5, 9]) == [5, 7, 9]


def test_parse_role_ids_coerces_string_numbers():
    assert parse_role_ids(["1", "2", 3]) == [1, 2, 3]


def test_parse_role_ids_skips_garbage_entries():
    assert parse_role_ids([1, "x", None, 2, {}]) == [1, 2]


@pytest.mark.parametrize("bad", [None, "", "not json", "{}", 123, {"a": 1}])
def test_parse_role_ids_bad_input_returns_empty(bad):
    assert parse_role_ids(bad) == []
