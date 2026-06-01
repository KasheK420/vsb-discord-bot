"""
Unit tests for the pure (Discord/DB-free) building blocks of the utility cogs:

  * duration parsing (10m -> 600, 2h, 1d, 30s, compound, invalid input),
  * winner drawing (deterministic with an injected RNG; CSPRNG path bounds),
  * poll option validation (count bounds, dedupe, trimming).

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_utility.py -v
"""

import os
import random
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.utility_logic import (  # noqa: E402
    MAX_TAG_NAME_LEN,
    DurationError,
    TagNameError,
    draw_winners,
    format_duration,
    normalize_tag_name,
    parse_duration,
    poll_results,
    sanitize_mentions,
    validate_poll_options,
)


# --------------------------------------------------------------------------- #
# parse_duration
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text,seconds",
    [
        ("30s", 30),
        ("10m", 600),
        ("2h", 7200),
        ("1d", 86400),
        ("1w", 604800),
        ("10 m", 600),       # whitespace tolerated
        ("2H", 7200),        # case-insensitive
        ("1d2h30m", 86400 + 7200 + 1800),  # compound
        ("90s", 90),
        ("  5m  ", 300),     # surrounding whitespace
    ],
)
def test_parse_duration_valid(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "abc",
        "10",        # no unit
        "10x",       # bad unit
        "m",         # no number
        "10m!",      # trailing garbage
        "10minutes", # 'inutes' is stray text
        "-5m",       # leading minus is stray
    ],
)
def test_parse_duration_invalid_raises(text):
    with pytest.raises(DurationError):
        parse_duration(text)


def test_parse_duration_none_raises():
    with pytest.raises(DurationError):
        parse_duration(None)  # type: ignore[arg-type]


def test_parse_duration_out_of_range():
    with pytest.raises(DurationError):
        parse_duration("0s")          # below min
    with pytest.raises(DurationError):
        parse_duration("400d")        # above 365d max


def test_format_duration_roundtrip_compact():
    assert format_duration(90) == "1m 30s"
    assert format_duration(3600) == "1h"
    assert format_duration(86400 + 3600) == "1d 1h"
    assert format_duration(0) == "0s"


# --------------------------------------------------------------------------- #
# draw_winners
# --------------------------------------------------------------------------- #

def test_draw_winners_deterministic_with_seeded_rng():
    entrants = [10, 20, 30, 40, 50]
    rng = random.Random(1234)
    first = draw_winners(entrants, 2, rng=rng)
    # same seed -> same result
    rng2 = random.Random(1234)
    second = draw_winners(entrants, 2, rng=rng2)
    assert first == second
    assert len(first) == 2
    assert set(first).issubset(set(entrants))


def test_draw_winners_returns_all_when_fewer_than_count():
    entrants = [1, 2]
    assert sorted(draw_winners(entrants, 5)) == [1, 2]


def test_draw_winners_dedupes_entrants():
    entrants = [7, 7, 7, 8, 8]
    # count larger than unique -> returns the 2 unique ones
    out = draw_winners(entrants, 5)
    assert sorted(out) == [7, 8]


def test_draw_winners_empty_or_zero_count():
    assert draw_winners([], 3) == []
    assert draw_winners([1, 2, 3], 0) == []
    assert draw_winners([1, 2, 3], -1) == []


def test_draw_winners_distinct_no_repeats():
    entrants = list(range(100))
    out = draw_winners(entrants, 10)
    assert len(out) == 10
    assert len(set(out)) == 10  # no duplicate winners


# --------------------------------------------------------------------------- #
# validate_poll_options
# --------------------------------------------------------------------------- #

def test_validate_poll_options_ok():
    assert validate_poll_options(["Ano", "Ne"]) == ["Ano", "Ne"]
    assert validate_poll_options([" Ano ", "Ne", "Možná"]) == ["Ano", "Ne", "Možná"]


def test_validate_poll_options_trims_and_drops_empty():
    assert validate_poll_options(["A", "  ", "B", ""]) == ["A", "B"]


def test_validate_poll_options_too_few():
    with pytest.raises(ValueError):
        validate_poll_options(["jen jedna"])
    with pytest.raises(ValueError):
        validate_poll_options([])


def test_validate_poll_options_too_many():
    with pytest.raises(ValueError):
        validate_poll_options([f"opt{i}" for i in range(11)])


def test_validate_poll_options_rejects_duplicates_case_insensitive():
    with pytest.raises(ValueError):
        validate_poll_options(["Ano", "ano"])


# --------------------------------------------------------------------------- #
# normalize_tag_name
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Hello", "hello"),
        ("  Mixed Case  ", "mixed-case"),
        ("hello   world", "hello-world"),   # collapse internal whitespace
        ("FAQ_1", "faq_1"),
        ("příkaz", "příkaz"),               # diacritics preserved
        ("a-b_c", "a-b_c"),
    ],
)
def test_normalize_tag_name_valid(raw, expected):
    assert normalize_tag_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "bad!name",
        "with@symbol",
        "emoji😀",
        "x" * (MAX_TAG_NAME_LEN + 1),
    ],
)
def test_normalize_tag_name_invalid(raw):
    with pytest.raises(TagNameError):
        normalize_tag_name(raw)


def test_normalize_tag_name_none_raises():
    with pytest.raises(TagNameError):
        normalize_tag_name(None)  # type: ignore[arg-type]


def test_normalize_tag_name_idempotent():
    once = normalize_tag_name("Hello World")
    assert normalize_tag_name(once) == once


# --------------------------------------------------------------------------- #
# sanitize_mentions
# --------------------------------------------------------------------------- #

def test_sanitize_mentions_defangs_everyone_and_here():
    out = sanitize_mentions("hey @everyone and @here!")
    assert "@everyone" not in out
    assert "@here" not in out
    # zero-width space is inserted right after the @
    assert "everyone" in out and "here" in out


def test_sanitize_mentions_passthrough_plain_text():
    assert sanitize_mentions("normal text") == "normal text"
    assert sanitize_mentions("") == ""


def test_sanitize_mentions_leaves_user_mentions():
    # role/user numeric mentions are governed by allowed_mentions, not this helper
    assert sanitize_mentions("<@123>") == "<@123>"


# --------------------------------------------------------------------------- #
# poll_results
# --------------------------------------------------------------------------- #

def test_poll_results_ranks_and_percentages():
    options = ["Ano", "Ne", "Možná"]
    counts = {0: 3, 1: 1, 2: 0}
    out = poll_results("Otázka?", options, counts)
    assert "Otázka?" in out
    assert "Celkem hlasů: 4" in out
    # winner first
    lines = [ln for ln in out.splitlines() if ln and ln[0].isdigit()]
    assert lines[0].startswith("1. Ano")
    assert "75%" in lines[0]


def test_poll_results_zero_votes_no_div_by_zero():
    out = poll_results("Q", ["A", "B"], {})
    assert "Celkem hlasů: 0" in out
    assert "0%" in out
