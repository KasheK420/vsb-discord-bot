"""
Unit tests for the pure (Discord/DB-free) building blocks of the events cog:

  * absolute date/time parsing ("YYYY-MM-DD HH:MM", valid / invalid / ranges),
  * reminder fire-time computation (24h / 1h before start),
  * is-due / is-past decisions,
  * RSVP counting.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_events.py -v
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.events_logic import (  # noqa: E402
    DEFAULT_REMINDER_OFFSETS_HOURS,
    MAX_REMINDERS,
    RSVP_GOING,
    RSVP_MAYBE,
    RSVP_NOT_GOING,
    RSVP_STATES,
    EventTimeError,
    count_rsvps,
    is_event_past,
    is_reminder_due,
    parse_event_datetime,
    parse_reminder_offsets,
    reminder_times,
)

# Fixed offset zone for deterministic tests (no IANA db dependency).
TZ = timezone(timedelta(hours=2), name="TEST")


# --------------------------------------------------------------------------- #
# parse_event_datetime
# --------------------------------------------------------------------------- #

def test_parse_basic():
    dt = parse_event_datetime("2026-06-15 18:30", tz=TZ)
    assert (dt.year, dt.month, dt.day, dt.hour, dt.minute) == (2026, 6, 15, 18, 30)
    assert dt.tzinfo is TZ


def test_parse_is_tz_aware():
    dt = parse_event_datetime("2026-01-01 00:00", tz=TZ)
    assert dt.tzinfo is not None
    assert dt.utcoffset() == timedelta(hours=2)


def test_parse_tolerates_surrounding_whitespace():
    dt = parse_event_datetime("   2026-12-31 23:59  ", tz=TZ)
    assert (dt.hour, dt.minute) == (23, 59)


def test_parse_t_separator():
    dt = parse_event_datetime("2026-06-01T08:05", tz=TZ)
    assert (dt.hour, dt.minute) == (8, 5)


def test_parse_uses_prague_by_default():
    # Should not raise even without an explicit tz (falls back to +01:00 if no
    # IANA db is present).
    dt = parse_event_datetime("2026-06-15 18:30")
    assert dt.tzinfo is not None


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "garbage",
        "2026/06/15 18:30",   # wrong separators
        "2026-6-15 18:30",    # not zero-padded
        "2026-06-15 18",      # missing minutes
        "2026-06-15",         # no time
        "18:30",              # no date
        "2026-13-01 10:00",   # month 13
        "2026-06-32 10:00",   # day 32
        "2026-06-15 24:00",   # hour 24
        "2026-06-15 10:60",   # minute 60
        "2026-02-30 10:00",   # non-existent date
    ],
)
def test_parse_invalid_raises(bad):
    with pytest.raises(EventTimeError):
        parse_event_datetime(bad, tz=TZ)


def test_parse_none_raises():
    with pytest.raises(EventTimeError):
        parse_event_datetime(None, tz=TZ)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# reminder_times
# --------------------------------------------------------------------------- #

def test_reminder_times_default_offsets():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    times = reminder_times(start)
    assert set(times) == set(DEFAULT_REMINDER_OFFSETS_HOURS)
    assert times[24] == start - timedelta(hours=24)
    assert times[1] == start - timedelta(hours=1)


def test_reminder_times_preserves_order():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    times = reminder_times(start, offsets_hours=(48, 24, 1))
    assert list(times.keys()) == [48, 24, 1]


def test_reminder_times_dedupes():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    times = reminder_times(start, offsets_hours=(24, 24, 1))
    assert list(times.keys()) == [24, 1]


def test_reminder_times_requires_aware():
    naive = datetime(2026, 6, 15, 18, 0)
    with pytest.raises(ValueError):
        reminder_times(naive)


# --------------------------------------------------------------------------- #
# is_reminder_due / is_event_past
# --------------------------------------------------------------------------- #

def test_reminder_due_at_or_after_fire_time():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    fire_24 = reminder_times(start)[24]  # 2026-06-14 18:00

    # 25h before start: 24h reminder not due yet.
    now_early = start - timedelta(hours=25)
    assert is_reminder_due(fire_24, now_early) is False

    # exactly at fire time: due.
    assert is_reminder_due(fire_24, fire_24) is True

    # after fire time: due.
    assert is_reminder_due(fire_24, fire_24 + timedelta(minutes=5)) is True


def test_one_hour_reminder_due_timing():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    fire_1 = reminder_times(start)[1]  # 2026-06-15 17:00

    assert is_reminder_due(fire_1, start - timedelta(hours=2)) is False
    assert is_reminder_due(fire_1, start - timedelta(minutes=30)) is True


def test_reminder_due_cross_timezone():
    # fire_at in TZ (+02:00), now in UTC — comparison is absolute.
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    fire_24 = reminder_times(start)[24]  # 14th 18:00 +02:00 == 16:00 UTC
    now_utc = datetime(2026, 6, 14, 16, 0, tzinfo=timezone.utc)
    assert is_reminder_due(fire_24, now_utc) is True


def test_reminder_due_requires_aware():
    aware = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    naive = datetime(2026, 6, 15, 18, 0)
    with pytest.raises(ValueError):
        is_reminder_due(naive, aware)
    with pytest.raises(ValueError):
        is_reminder_due(aware, naive)


def test_is_event_past():
    start = datetime(2026, 6, 15, 18, 0, tzinfo=TZ)
    assert is_event_past(start, start - timedelta(minutes=1)) is False
    assert is_event_past(start, start) is True
    assert is_event_past(start, start + timedelta(hours=1)) is True


# --------------------------------------------------------------------------- #
# count_rsvps
# --------------------------------------------------------------------------- #

def test_count_rsvps_basic():
    rows = [
        {"user_id": 1, "status": RSVP_GOING},
        {"user_id": 2, "status": RSVP_GOING},
        {"user_id": 3, "status": RSVP_NOT_GOING},
        {"user_id": 4, "status": RSVP_MAYBE},
    ]
    counts = count_rsvps(rows)
    assert counts[RSVP_GOING] == 2
    assert counts[RSVP_NOT_GOING] == 1
    assert counts[RSVP_MAYBE] == 1


def test_count_rsvps_empty_is_zero_filled():
    counts = count_rsvps([])
    assert counts == {s: 0 for s in RSVP_STATES}


def test_count_rsvps_ignores_unknown_status():
    rows = [
        {"user_id": 1, "status": "weird"},
        {"user_id": 2, "status": RSVP_GOING},
        {"user_id": 3},  # missing status
    ]
    counts = count_rsvps(rows)
    assert counts[RSVP_GOING] == 1
    assert sum(counts.values()) == 1


def test_count_rsvps_all_states_present():
    counts = count_rsvps([{"status": RSVP_GOING}])
    assert set(counts.keys()) == set(RSVP_STATES)


# --------------------------------------------------------------------------- #
# parse_reminder_offsets
# --------------------------------------------------------------------------- #

def test_reminder_offsets_default_when_empty():
    assert parse_reminder_offsets(None) == list(DEFAULT_REMINDER_OFFSETS_HOURS)
    assert parse_reminder_offsets("") == list(DEFAULT_REMINDER_OFFSETS_HOURS)
    assert parse_reminder_offsets("   ") == list(DEFAULT_REMINDER_OFFSETS_HOURS)


def test_reminder_offsets_parses_and_sorts_desc():
    assert parse_reminder_offsets("1, 24") == [24, 1]
    assert parse_reminder_offsets("12 48 1") == [48, 12, 1]
    # mixed separators
    assert parse_reminder_offsets("48; 24, 1") == [48, 24, 1]


def test_reminder_offsets_dedupes():
    assert parse_reminder_offsets("24, 24, 1, 1") == [24, 1]


@pytest.mark.parametrize(
    "bad",
    [
        "0",              # below min
        "abc",            # not a number
        "1.5",            # not whole
        "-3",             # negative -> token "-3" not all-digits
        "721",            # > 30 days (720h)
    ],
)
def test_reminder_offsets_invalid_raises(bad):
    with pytest.raises(EventTimeError):
        parse_reminder_offsets(bad)


def test_reminder_offsets_too_many_raises():
    too_many = ", ".join(str(h) for h in range(1, MAX_REMINDERS + 2))
    with pytest.raises(EventTimeError):
        parse_reminder_offsets(too_many)


# --------------------------------------------------------------------------- #
# events_cog._humanize_lead (Czech grammar for arbitrary reminder offsets)
# --------------------------------------------------------------------------- #

def test_humanize_lead_czech_grammar():
    from bot.cogs.events_cog import _humanize_lead

    assert _humanize_lead(1) == "už za hodinu"
    assert _humanize_lead(2) == "za 2 hodiny"
    assert _humanize_lead(4) == "za 4 hodiny"
    assert _humanize_lead(5) == "za 5 hodin"
    assert _humanize_lead(24) == "za 1 den"
    assert _humanize_lead(48) == "za 2 dny"
    assert _humanize_lead(96) == "za 4 dny"
    assert _humanize_lead(120) == "za 5 dní"
