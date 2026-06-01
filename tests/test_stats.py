"""
Unit tests for the aggregated statistics building blocks.

These cover the *pure* (Discord/DB-free) helpers used by StatsCog:

  * buffer aggregation (additive per-key counting),
  * member growth (joins - leaves),
  * top-N ranking (sort by count desc, stable tie-break by key),
  * parsing/clamping of the `days` range argument,
  * the duration formatter used by the userstats embed.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_stats.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from datetime import datetime, timezone  # noqa: E402

from bot.cogs.stats_cog import _fmt_duration  # noqa: E402
from bot.database.queries.stats_queries import (  # noqa: E402
    clamp_days,
    compute_growth,
    merge_message_buffer,
    top_n,
    utc_today_iso,
)


# --------------------------------------------------------------------------- #
# Buffer aggregation
# --------------------------------------------------------------------------- #

def test_merge_buffer_counts_per_channel_per_day():
    buf: dict = {}
    # two channels on the same day, plus the same channel on another day
    merge_message_buffer(buf, ("2026-05-31", 100), 1)
    merge_message_buffer(buf, ("2026-05-31", 100), 1)
    merge_message_buffer(buf, ("2026-05-31", 200), 1)
    merge_message_buffer(buf, ("2026-06-01", 100), 1)
    assert buf[("2026-05-31", 100)] == 2
    assert buf[("2026-05-31", 200)] == 1
    assert buf[("2026-06-01", 100)] == 1


def test_merge_buffer_custom_increment_and_missing_key_starts_at_zero():
    buf: dict = {}
    merge_message_buffer(buf, ("d", 1), 5)
    assert buf[("d", 1)] == 5
    merge_message_buffer(buf, ("d", 1), 3)
    assert buf[("d", 1)] == 8


def test_merge_buffer_returns_same_dict():
    buf: dict = {}
    out = merge_message_buffer(buf, ("d", 1))
    assert out is buf
    assert buf[("d", 1)] == 1


# --------------------------------------------------------------------------- #
# Growth
# --------------------------------------------------------------------------- #

def test_growth_positive():
    assert compute_growth(10, 3) == 7


def test_growth_negative_when_more_leaves():
    assert compute_growth(2, 9) == -7


def test_growth_zero_balanced():
    assert compute_growth(5, 5) == 0


# --------------------------------------------------------------------------- #
# Top-N ranking
# --------------------------------------------------------------------------- #

def test_top_n_orders_by_count_desc():
    items = [("a", 3), ("b", 10), ("c", 7)]
    assert top_n(items, 2) == [("b", 10), ("c", 7)]


def test_top_n_stable_tie_break_by_key_ascending():
    # equal counts -> deterministic order by key ascending
    items = [("z", 5), ("a", 5), ("m", 5)]
    assert top_n(items, 3) == [("a", 5), ("m", 5), ("z", 5)]


def test_top_n_clamps_and_handles_small_input():
    items = [("a", 1)]
    assert top_n(items, 5) == [("a", 1)]
    assert top_n(items, 0) == []
    assert top_n(items, -3) == []


def test_top_n_works_with_int_keys():
    items = [(100, 1), (200, 4), (300, 4)]
    # 200 and 300 tie on 4 -> key ascending => 200 before 300
    assert top_n(items, 2) == [(200, 4), (300, 4)]


# --------------------------------------------------------------------------- #
# days range parsing / clamping
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected",
    [
        (7, 7),
        (1, 1),
        (90, 90),
        (0, 1),        # below lo -> clamped up
        (-5, 1),
        (1000, 90),    # above hi -> clamped down
        ("30", 30),    # numeric string
        (14.9, 14),    # float truncated
    ],
)
def test_clamp_days_values(raw, expected):
    assert clamp_days(raw) == expected


def test_clamp_days_invalid_falls_back_to_default():
    assert clamp_days(None) == 7
    assert clamp_days("abc") == 7
    assert clamp_days("abc", default=30) == 30


def test_clamp_days_custom_bounds():
    assert clamp_days(100, hi=50) == 50
    assert clamp_days(2, lo=5) == 5


# --------------------------------------------------------------------------- #
# duration formatter
# --------------------------------------------------------------------------- #

def test_fmt_duration_hours_and_minutes():
    assert _fmt_duration(3 * 3600 + 12 * 60) == "3h 12m"


def test_fmt_duration_minutes_only():
    assert _fmt_duration(45 * 60) == "45m"


def test_fmt_duration_seconds_only():
    assert _fmt_duration(30) == "30s"


def test_fmt_duration_negative_clamped_to_zero():
    assert _fmt_duration(-100) == "0s"


def test_fmt_duration_exact_hour_shows_zero_minutes():
    assert _fmt_duration(3600) == "1h 0m"


# --------------------------------------------------------------------------- #
# UTC date key — collection and DB reads must agree on the day boundary.
# --------------------------------------------------------------------------- #

def test_utc_today_iso_matches_utc_date():
    assert utc_today_iso() == datetime.now(timezone.utc).date().isoformat()


def test_utc_today_iso_is_parseable_iso():
    # Must round-trip through date.fromisoformat (used by the flush path).
    from datetime import date as _date
    parsed = _date.fromisoformat(utc_today_iso())
    assert parsed == datetime.now(timezone.utc).date()
