"""Pure, Discord/DB-free helpers for the events / deadlines cog (events_cog.py).
Kept separate so they are trivially unit-testable (see tests/test_events.py).

Everything here is timezone-aware. User input is given as a local wall-clock
time in Europe/Prague ("YYYY-MM-DD HH:MM"); we convert it to an aware datetime
in that zone. Reminder maths are done on aware datetimes so DST is handled by
the zone, not by us.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Local zone of the VŠB student community.
PRAGUE_TZ_NAME = "Europe/Prague"


def prague_tz() -> timezone | ZoneInfo:
    """Return the Europe/Prague tzinfo.

    Prefers the IANA zone (correct DST). If the tz database is unavailable
    (e.g. a bare Windows interpreter without the ``tzdata`` package), fall back
    to a fixed +01:00 offset so the rest of the code keeps working. Production
    runs on Linux / installs ``tzdata`` so the real zone is used there.
    """
    try:
        return ZoneInfo(PRAGUE_TZ_NAME)
    except (ZoneInfoNotFoundError, KeyError):  # pragma: no cover - platform dep
        return timezone(timedelta(hours=1), name="CET")


# Accept "YYYY-MM-DD HH:MM" with one-or-more spaces (or a 'T') between date/time.
_DT_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})[ T]+(\d{2}):(\d{2})\s*$")


class EventTimeError(ValueError):
    """Raised for an unparseable date/time string."""


def parse_event_datetime(text: str, *, tz: ZoneInfo | timezone | None = None) -> datetime:
    """Parse an absolute ``YYYY-MM-DD HH:MM`` string into a tz-aware datetime.

    The result is interpreted as a wall-clock time in Europe/Prague (or the
    supplied ``tz``). Rules:

      * Strict format ``YYYY-MM-DD HH:MM`` (a single ``T`` separator is also
        tolerated, e.g. ``2026-06-01T18:30``).
      * Whitespace around the whole string is ignored.
      * Out-of-range parts (month 13, hour 24, day 32, ...) raise
        ``EventTimeError``.
      * Empty / garbage input raises ``EventTimeError``.
    """
    if text is None:
        raise EventTimeError("Prázdné datum.")
    m = _DT_RE.match(text)
    if not m:
        raise EventTimeError(
            f"Neplatný formát data: {text!r} (použij formát RRRR-MM-DD HH:MM, "
            "např. 2026-06-15 18:30)."
        )
    year, month, day, hour, minute = (int(g) for g in m.groups())
    zone = tz if tz is not None else prague_tz()
    try:
        return datetime(year, month, day, hour, minute, tzinfo=zone)
    except ValueError as e:
        raise EventTimeError(f"Neexistující datum/čas: {text!r} ({e}).") from e


# Default lead times for reminders, in hours before the event start.
DEFAULT_REMINDER_OFFSETS_HOURS: tuple[int, ...] = (24, 1)

# Bounds for a single reminder offset (1 hour .. 30 days before start) and how
# many distinct reminders one event may have.
MIN_REMINDER_OFFSET_HOURS = 1
MAX_REMINDER_OFFSET_HOURS = 24 * 30
MAX_REMINDERS = 5


def parse_reminder_offsets(text: str | None) -> list[int]:
    """Parse a user-supplied reminder spec into a sorted list of hour-offsets.

    Accepts a comma/space/semicolon separated list of whole-hour offsets, e.g.
    ``"24, 1"`` or ``"48 12 1"``. Returns offsets de-duplicated and sorted
    descending (soonest-to-start last), so the event gets reminders furthest-out
    first.

    Rules:
      * ``None`` / empty / whitespace -> the default offsets.
      * Each offset must be a positive whole number of hours within
        [MIN_REMINDER_OFFSET_HOURS, MAX_REMINDER_OFFSET_HOURS].
      * At most ``MAX_REMINDERS`` distinct offsets.
      * Any non-integer / out-of-range / too-many token raises ``EventTimeError``.
    """
    if text is None or not text.strip():
        return list(DEFAULT_REMINDER_OFFSETS_HOURS)

    tokens = [t for t in re.split(r"[\s,;]+", text.strip()) if t]
    offsets: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        if not re.fullmatch(r"\d+", tok):
            raise EventTimeError(
                f"Neplatná připomínka: {tok!r} (zadej celé hodiny, např. '24, 1')."
            )
        val = int(tok)
        if val < MIN_REMINDER_OFFSET_HOURS or val > MAX_REMINDER_OFFSET_HOURS:
            raise EventTimeError(
                f"Připomínka {val}h je mimo rozsah "
                f"({MIN_REMINDER_OFFSET_HOURS}–{MAX_REMINDER_OFFSET_HOURS} h)."
            )
        if val not in seen:
            seen.add(val)
            offsets.append(val)
    if not offsets:
        return list(DEFAULT_REMINDER_OFFSETS_HOURS)
    if len(offsets) > MAX_REMINDERS:
        raise EventTimeError(f"Maximálně {MAX_REMINDERS} připomínek na event.")
    return sorted(offsets, reverse=True)


def reminder_times(
    start_at: datetime,
    *,
    offsets_hours: tuple[int, ...] = DEFAULT_REMINDER_OFFSETS_HOURS,
) -> dict[int, datetime]:
    """Compute the absolute fire-times for each reminder offset.

    Given an event ``start_at`` (aware datetime) and offsets in hours, return a
    mapping ``{offset_hours: fire_at}`` where ``fire_at = start_at - offset``.

    Offsets are de-duplicated and the mapping preserves the supplied order via
    Python dict insertion order. ``start_at`` must be timezone-aware.
    """
    if start_at.tzinfo is None:
        raise ValueError("start_at musí být timezone-aware.")
    out: dict[int, datetime] = {}
    for off in offsets_hours:
        if off in out:
            continue
        out[off] = start_at - timedelta(hours=off)
    return out


def is_reminder_due(fire_at: datetime, now: datetime) -> bool:
    """A reminder is due when its fire-time has been reached (``fire_at <= now``).

    Both arguments must be timezone-aware. Comparison is done in absolute time,
    so mixing zones is fine.
    """
    if fire_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("Obě hodnoty musí být timezone-aware.")
    return fire_at <= now


# How late a reminder may still be delivered. Beyond this its wording ("in a day")
# would be wrong, e.g. a 24 h reminder for an event created 3 h before the start.
REMINDER_GRACE = timedelta(minutes=15)


def is_reminder_stale(fire_at: datetime, now: datetime, grace: timedelta = REMINDER_GRACE) -> bool:
    """True when a due reminder is so overdue it should be skipped, not sent."""
    if fire_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("Obě hodnoty musí být timezone-aware.")
    return now - fire_at > grace


def is_event_past(start_at: datetime, now: datetime) -> bool:
    """True once the event start time has passed (``start_at <= now``)."""
    if start_at.tzinfo is None or now.tzinfo is None:
        raise ValueError("Obě hodnoty musí být timezone-aware.")
    return start_at <= now


# RSVP states stored verbatim in the DB and used as button custom-id suffixes.
RSVP_GOING = "going"
RSVP_NOT_GOING = "not_going"
RSVP_MAYBE = "maybe"
RSVP_STATES: tuple[str, ...] = (RSVP_GOING, RSVP_NOT_GOING, RSVP_MAYBE)

RSVP_LABELS = {
    RSVP_GOING: "Půjdu",
    RSVP_NOT_GOING: "Nepůjdu",
    RSVP_MAYBE: "Možná",
}


def count_rsvps(rsvps: list[dict]) -> dict[str, int]:
    """Tally RSVP rows into ``{state: count}`` for every known state.

    ``rsvps`` is a list of dict-like rows each carrying a ``"status"`` key.
    Unknown / missing statuses are ignored. Every known state is always present
    in the result (zero-filled), so the embed can render a stable layout.
    """
    counts: dict[str, int] = dict.fromkeys(RSVP_STATES, 0)
    for row in rsvps:
        status = row.get("status") if isinstance(row, dict) else None
        if status in counts:
            counts[status] += 1
    return counts
