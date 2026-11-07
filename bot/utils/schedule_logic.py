# bot/utils/schedule_logic.py
#
# Message scheduling: cron parser and next-run computation
# (contract docs/2026-07-28-db-kontrakt-web.md §7, table `scheduled_messages`).
#
# WHY A CUSTOM PARSER AND NO LIBRARY
# ----------------------------------
# `croniter` and `APScheduler` both do far more than this bot needs, and either
# would be added to `requirements.txt` for a single function that fits on two
# screens. The bot runs in production on a 3000-member server; every extra
# dependency is one more thing that can break during the image build. The cron
# subset below is deliberately small and fully tested.
#
# WHAT THE PARSER SUPPORTS (and what not)
# ---------------------------------------
# Five space-separated fields: ``minute hour day month day_of_week``.
#   * ``*``          — anything
#   * ``5``          — a specific value
#   * ``1,5,9``      — a list
#   * ``1-5``        — a range (needed for steps, see below)
#   * ``*/15``       — a step over the whole range
#   * ``0-30/10``    — a step within a range
# Not supported: month and day names (``MON``, ``JAN``), ``@daily``, ``L``, ``W``,
# ``#``, seconds or years. An invalid expression = :class:`CronError` with a Czech
# sentence that the web shows next to the field — never a crash of the loop.
#
# TIME ZONE
# ---------
# Cron is evaluated in LOCAL time (Europe/Prague), because "every day at 9:00"
# means nine in the morning in Ostrava, not UTC. The result is always a tz-aware
# datetime; it goes to the database as `timestamptz`, so the correct instant is
# stored. The zone handles DST transitions itself: an hour that does not exist on
# a given night is shifted, an hour that occurs twice is used once (fold=0).
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .events_logic import prague_tz

# How many days ahead the search may look before giving up. A calendar-impossible
# expression (``0 0 31 2 *`` — 31 February) would otherwise spin an infinite loop
# inside the bot's loop. Five years is enough even for "29 February", which comes
# at most every four.
MAX_SEARCH_DAYS = 5 * 366

#: Interval limits in minutes. The lower bound is not cosmetic: a message every
#: minute is spam and also the fastest way to hit the rate limit.
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 60 * 24 * 31

SCHEDULE_KINDS = ("once", "cron", "interval")

_FIELD_NAMES = ("minuta", "hodina", "den v měsíci", "měsíc", "den v týdnu")
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))

_STEP_RE = re.compile(r"^(.+)/(\d{1,4})$")
_RANGE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")


class CronError(ValueError):
    """Invalid cron expression. The text is in Czech and points at a specific field."""


@dataclass(frozen=True)
class CronSpec:
    """Parsed cron: five sets of allowed values + two flags."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    #: Was the "day of month" field restricted (i.e. not `*`)?
    day_restricted: bool
    #: Was the "day of week" field restricted?
    weekday_restricted: bool


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _parse_field(raw: str, index: int) -> frozenset[int]:
    """One cron field to a set of values. Raises :class:`CronError`."""
    lo, hi = _FIELD_RANGES[index]
    name = _FIELD_NAMES[index]
    text = raw.strip()
    if not text:
        raise CronError(f"Pole „{name}“ je prázdné.")

    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"Pole „{name}“ má prázdnou položku v seznamu.")

        step = 1
        m = _STEP_RE.match(part)
        if m:
            part = m.group(1).strip()
            step = int(m.group(2))
            if step < 1:
                raise CronError(f"Pole „{name}“: krok musí být aspoň 1.")

        if part == "*":
            start, end = lo, hi
        elif (rng := _RANGE_RE.match(part)) is not None:
            start, end = int(rng.group(1)), int(rng.group(2))
            if start > end:
                raise CronError(f"Pole „{name}“: rozsah {start}-{end} je pozpátku.")
        elif part.isdigit():
            start = end = int(part)
        else:
            raise CronError(
                f"Pole „{name}“: {part!r} nerozumím. Povolené je *, číslo, "
                "seznam přes čárku, rozsah a krok (např. */15)."
            )

        if start < lo or end > hi:
            raise CronError(f"Pole „{name}“: hodnoty musí být mezi {lo} a {hi}.")
        values.update(range(start, end + 1, step))

    if not values:
        raise CronError(f"Pole „{name}“ nevybírá žádnou hodnotu.")
    return frozenset(values)


def parse_cron(expr: Any) -> CronSpec:
    """
    ``"0 9 * * 1-5"`` -> :class:`CronSpec`.

    Sunday is both 0 and 7, as is customary for cron; 7 is converted to 0 so that
    ``0,7`` does not count as two different days.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise CronError("Cron výraz je prázdný.")
    fields = expr.split()
    if len(fields) != 5:
        raise CronError(
            f"Cron má mít pět polí (minuta hodina den měsíc den_v_týdnu), "
            f"tenhle jich má {len(fields)}."
        )

    # Sunday as 7 has to be normalized before the 0-6 range check.
    weekday_raw = fields[4].replace("7", "0") if fields[4].strip() != "*" else fields[4]

    minutes = _parse_field(fields[0], 0)
    hours = _parse_field(fields[1], 1)
    days = _parse_field(fields[2], 2)
    months = _parse_field(fields[3], 3)
    weekdays = _parse_field(weekday_raw, 4)

    return CronSpec(
        minutes=minutes,
        hours=hours,
        days=days,
        months=months,
        weekdays=weekdays,
        day_restricted=fields[2].strip() != "*",
        weekday_restricted=fields[4].strip() != "*",
    )


def is_valid_cron(expr: Any) -> bool:
    """Quick check without an exception — for validations that only need yes/no."""
    try:
        parse_cron(expr)
        return True
    except CronError:
        return False


# --------------------------------------------------------------------------- #
# Evaluation
# --------------------------------------------------------------------------- #


def _weekday(dt: datetime) -> int:
    """Cron day of week: 0 = Sunday (Python has 0 = Monday)."""
    return (dt.weekday() + 1) % 7


def _day_matches(spec: CronSpec, dt: datetime) -> bool:
    """
    Day match according to classic (Vixie) cron semantics.

    When BOTH fields are restricted (day of month and day of week), the UNION
    applies — ``0 0 13 * 5`` means "the thirteenth and also every Friday", not
    "Friday the thirteenth". It is surprising, but it is what cron does everywhere
    else, and diverging from it would be worse.
    """
    if dt.month not in spec.months:
        return False
    dom = dt.day in spec.days
    dow = _weekday(dt) in spec.weekdays
    if spec.day_restricted and spec.weekday_restricted:
        return dom or dow
    return dom and dow


def next_cron_run(
    spec: CronSpec,
    after: datetime,
    *,
    tz: ZoneInfo | timezone | None = None,
) -> datetime | None:
    """
    The first instant after ``after`` that matches the expression. ``None`` = never
    (calendar-wise).

    The search goes by days, not minutes: a day is rejected with a single test and
    only within a matching day are the sorted hours and minutes walked. Five years
    ahead is thus at most ~1800 iterations of the outer loop instead of two and a
    half million.

    ``after`` is an EXCLUSIVE bound: when it is exactly 9:00 and the cron says
    "at 9:00", tomorrow's nine is returned. Otherwise the same message would be
    sent twice in a minute in which the loop runs twice.
    """
    zone = tz if tz is not None else prague_tz()
    local = after.astimezone(zone) if after.tzinfo else after.replace(tzinfo=zone)
    # Start at the next whole minute — cron knows no seconds or microseconds.
    cursor = local.replace(second=0, microsecond=0) + timedelta(minutes=1)

    hours = sorted(spec.hours)
    minutes = sorted(spec.minutes)

    day = cursor.date()
    for offset in range(MAX_SEARCH_DAYS):
        probe = datetime(day.year, day.month, day.day, tzinfo=zone) + timedelta(days=offset)
        # timedelta arithmetic on an aware datetime in a zone is absolute, so
        # after a DST transition the day can "shift" by an hour; normalize back
        # to midnight of the given calendar day.
        probe = datetime(probe.year, probe.month, probe.day, tzinfo=zone)
        if not _day_matches(spec, probe):
            continue
        for hour in hours:
            for minute in minutes:
                candidate = probe.replace(hour=hour, minute=minute)
                if candidate > local:
                    return candidate
    return None


def next_interval_run(
    *,
    interval_min: int,
    now: datetime,
    last_run_at: datetime | None,
) -> datetime:
    """
    Next run of a recurring message.

    Missed times are SKIPPED. When the bot was down for four hours and the
    interval is ten minutes, nobody wants twenty-four messages at once — they want
    the next message in ten minutes. So the time advances by whole intervals until
    the result is past the present.
    """
    step = timedelta(minutes=max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, int(interval_min))))
    if last_run_at is None:
        return now + step
    nxt = last_run_at + step
    if nxt > now:
        return nxt
    # How many whole steps have passed since the last run (no loop, so it is O(1)).
    missed = int((now - last_run_at).total_seconds() // step.total_seconds()) + 1
    return last_run_at + step * missed


def plan_next_run(
    *,
    kind: str,
    now: datetime,
    run_at: datetime | None = None,
    cron_expr: str | None = None,
    interval_min: int | None = None,
    last_run_at: datetime | None = None,
    tz: ZoneInfo | timezone | None = None,
) -> tuple[datetime | None, str | None]:
    """
    Unified computation of `next_run_at` for all three schedule kinds.

    Returns ``(when, error)`` — exactly one of them is set. The error is a Czech
    sentence written to `scheduled_messages.last_error` so the web shows it next
    to the row; the schedule is then also considered unrunnable and the bot
    disables it.

    ``once`` after sending (`last_run_at` set) returns ``(None, None)``: it is
    done, there is nothing to schedule.
    """
    kind = str(kind or "").lower()
    if kind == "once":
        if last_run_at is not None:
            return None, None
        if run_at is None:
            return None, "Jednorázová zpráva nemá vyplněný čas odeslání."
        return run_at, None

    if kind == "cron":
        try:
            spec = parse_cron(cron_expr)
        except CronError as e:
            return None, str(e)
        base = now if last_run_at is None or last_run_at < now else last_run_at
        nxt = next_cron_run(spec, base, tz=tz)
        if nxt is None:
            return None, "Tenhle cron výraz nikdy nenastane (např. 31. února)."
        return nxt, None

    if kind == "interval":
        try:
            minutes = int(interval_min)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None, "Opakovaná zpráva nemá vyplněný interval."
        if minutes < MIN_INTERVAL_MIN or minutes > MAX_INTERVAL_MIN:
            return None, (
                f"Interval musí být mezi {MIN_INTERVAL_MIN} minutami a "
                f"{MAX_INTERVAL_MIN // (60 * 24)} dny."
            )
        return next_interval_run(interval_min=minutes, now=now, last_run_at=last_run_at), None

    return None, f"Neznámý druh plánu: {kind!r}."


def is_stale_once(
    *,
    kind: str,
    run_at: datetime | None,
    last_run_at: datetime | None,
    now: datetime,
    tolerance_h: int = 24,
) -> bool:
    """
    Has a one-off message missed its time by so much that it should no longer be sent?

    Without this, a "Friday at 18:00" message that the bot missed due to an outage
    would arrive on Monday morning — and that kind of message is typically an
    invitation to something that has already happened. Once the tolerance passes,
    the schedule is disabled with an explanation.
    """
    if str(kind or "").lower() != "once" or last_run_at is not None or run_at is None:
        return False
    return now - run_at > timedelta(hours=tolerance_h)
