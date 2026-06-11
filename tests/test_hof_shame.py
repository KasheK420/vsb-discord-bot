"""
Unit tests for the pure (Discord/DB-free) helpers behind the Hall of Fame and
Hall of Shame cogs.

Covered:
  * Hall of Shame metric normalization (aliases -> real column).
  * Hall of Shame limit clamping (with custom bounds + bad input fallback).
  * Hall of Fame threshold predicate (self-star/bot exclusion semantics,
    non-positive threshold guard).

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_hof_shame.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.hall_of_fame_cog import build_hof_caption, should_use_image  # noqa: E402
from bot.database.queries.hof_queries import qualifies_for_fame  # noqa: E402
from bot.database.queries.shame_queries import (  # noqa: E402
    clamp_limit,
    normalize_metric,
)


# --------------------------------------------------------------------------- #
# Hall of Shame: normalize_metric
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("warnings", "warnings"),
        ("warns", "warnings"),
        ("warn", "warnings"),
        ("kicks", "kicks"),
        ("kick", "kicks"),
        ("bans", "bans"),
        ("ban", "bans"),
        ("timeouts", "timeouts"),
        ("timeout", "timeouts"),
        ("  Warnings  ", "warnings"),   # trimmed + lowercased
        ("KICK", "kicks"),
    ],
)
def test_normalize_metric_known(raw, expected):
    assert normalize_metric(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "garbage", "stars", "xp"])
def test_normalize_metric_unknown_falls_back_to_warnings(raw):
    assert normalize_metric(raw) == "warnings"


# --------------------------------------------------------------------------- #
# Hall of Shame: clamp_limit
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected",
    [
        (10, 10),
        (1, 1),
        (20, 20),
        (0, 1),       # below lo -> clamped up
        (-5, 1),
        (1000, 20),   # above hi -> clamped down
        ("7", 7),     # numeric string
        (14.9, 14),   # float truncated by int()
    ],
)
def test_clamp_limit_values(raw, expected):
    assert clamp_limit(raw) == expected


def test_clamp_limit_bad_input_uses_default():
    assert clamp_limit(None) == 10
    assert clamp_limit("abc") == 10
    assert clamp_limit("abc", default=5) == 5


def test_clamp_limit_custom_bounds():
    assert clamp_limit(100, hi=50) == 50
    assert clamp_limit(2, lo=5) == 5
    assert clamp_limit(3, lo=1, hi=20, default=5) == 3


# --------------------------------------------------------------------------- #
# Hall of Fame: qualifies_for_fame
# --------------------------------------------------------------------------- #

def test_qualifies_at_and_above_threshold():
    assert qualifies_for_fame(5, 5) is True
    assert qualifies_for_fame(6, 5) is True
    assert qualifies_for_fame(100, 5) is True


def test_does_not_qualify_below_threshold():
    assert qualifies_for_fame(4, 5) is False
    assert qualifies_for_fame(0, 5) is False


def test_non_positive_threshold_is_treated_as_one():
    # A misconfigured threshold of 0 / negative must NOT fame every message.
    assert qualifies_for_fame(0, 0) is False
    assert qualifies_for_fame(1, 0) is True
    assert qualifies_for_fame(0, -3) is False
    assert qualifies_for_fame(1, -3) is True


# --------------------------------------------------------------------------- #
# Hall of Fame: build_hof_caption (companion text around the screenshot)
# --------------------------------------------------------------------------- #

def test_build_hof_caption_contains_author_stars_and_link():
    cap = build_hof_caption("KasheK", 7, "https://discord.com/x/y/z")
    assert "KasheK" in cap
    assert "7" in cap
    assert "https://discord.com/x/y/z" in cap
    assert "Přejít na zprávu" in cap
    assert "⭐" in cap


def test_build_hof_caption_handles_blank_author_and_negative_total():
    cap = build_hof_caption("   ", -4, "https://example.com/m")
    assert "Někdo" in cap          # blank name falls back
    assert "⭐ 0" in cap            # negative total clamped to 0
    assert "https://example.com/m" in cap


def test_build_hof_caption_does_not_inject_raw_mentions():
    # Companion text must not turn into a real ping. It only echoes the
    # display name (already plain text), never an <@id> mention token.
    cap = build_hof_caption("someone", 5, "https://example.com/m")
    assert "<@" not in cap


# --------------------------------------------------------------------------- #
# Hall of Fame: should_use_image (render success vs. fallback decision)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "rendered,expected",
    [
        (b"\x89PNG\r\n\x1a\n....", True),   # real-ish PNG bytes
        (bytearray(b"abc"), True),          # bytearray also accepted
        (None, False),                      # render failed -> fallback
        (b"", False),                       # empty payload -> fallback
    ],
)
def test_should_use_image(rendered, expected):
    assert should_use_image(rendered) is expected


# --------------------------------------------------------------------------- #
# Hall of Fame: _famed fast-path set stays bounded (memory leak fix)
# --------------------------------------------------------------------------- #


def _bare_hof_cog(max_entries: int = 4096):
    """HallOfFameCog instance without a Discord bot (state attrs only)."""
    from bot.cogs.hall_of_fame_cog import HallOfFameCog

    cog = HallOfFameCog.__new__(HallOfFameCog)
    cog._famed = set()
    cog._famed_max = max_entries
    return cog


def test_mark_famed_keeps_fast_path():
    cog = _bare_hof_cog()
    cog._mark_famed(123)
    assert 123 in cog._famed


def test_mark_famed_is_bounded():
    cog = _bare_hof_cog(max_entries=100)
    for mid in range(1000):
        cog._mark_famed(mid)
    assert len(cog._famed) == 100
    # everything kept is a real message id we marked
    assert cog._famed <= set(range(1000))


def test_mark_famed_idempotent_under_bound():
    cog = _bare_hof_cog(max_entries=10)
    for _ in range(50):
        cog._mark_famed(7)   # same message repeatedly (reaction bursts)
    assert cog._famed == {7}
