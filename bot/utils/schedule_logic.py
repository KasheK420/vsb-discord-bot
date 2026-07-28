# bot/utils/schedule_logic.py
#
# Plánování zpráv: parser cronu a výpočet dalšího spuštění
# (kontrakt docs/2026-07-28-db-kontrakt-web.md §7, tabulka `scheduled_messages`).
#
# PROČ VLASTNÍ PARSER A ŽÁDNÁ KNIHOVNA
# ------------------------------------
# `croniter` i `APScheduler` umí mnohem víc, než tenhle bot potřebuje, a obojí
# by přibylo do `requirements.txt` kvůli jedné funkci, která se vejde na dvě
# obrazovky. Bot běží v produkci na 3000členném serveru; každá další závislost
# je další věc, která se může rozbít při buildu image. Podmnožina cronu níž je
# schválně malá a celá otestovaná.
#
# CO PARSER UMÍ (a co ne)
# -----------------------
# Pět polí oddělených mezerami: ``minuta hodina den měsíc den_v_týdnu``.
#   * ``*``          — cokoli
#   * ``5``          — konkrétní hodnota
#   * ``1,5,9``      — seznam
#   * ``1-5``        — rozsah (potřebný pro krok, viz níž)
#   * ``*/15``       — krok přes celý rozsah
#   * ``0-30/10``    — krok v rozsahu
# Neumí: jména měsíců a dnů (``MON``, ``JAN``), ``@daily``, ``L``, ``W``, ``#``,
# vteřiny ani roky. Neplatný výraz = :class:`CronError` s českou větou, kterou
# web ukáže u pole — nikdy ne pád smyčky.
#
# ČASOVÉ PÁSMO
# ------------
# Cron se počítá v LOKÁLNÍM čase (Europe/Prague), protože „každý den v 9:00“
# znamená devět ráno v Ostravě, ne v UTC. Výsledek je vždycky tz-aware datetime;
# do databáze jde jako `timestamptz`, takže se uloží správný okamžik. Přechod
# letního času řeší zóna sama: hodina, která v dané noci neexistuje, se posune,
# hodina, která je dvakrát, se použije jednou (fold=0).
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .events_logic import prague_tz

# Kolik dní dopředu se smí hledat, než se hledání vzdá. Kalendářně nemožný
# výraz (``0 0 31 2 *`` — 31. února) jinak roztočí nekonečnou smyčku uvnitř
# smyčky bota. Pět let stačí i na „29. února“, které přijde nejvýš po čtyřech.
MAX_SEARCH_DAYS = 5 * 366

#: Meze intervalu v minutách. Spodní hranice není kosmetická: zpráva každou
#: minutu je spam a zároveň nejrychlejší cesta k rate limitu.
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 60 * 24 * 31

SCHEDULE_KINDS = ("once", "cron", "interval")

_FIELD_NAMES = ("minuta", "hodina", "den v měsíci", "měsíc", "den v týdnu")
_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))

_STEP_RE = re.compile(r"^(.+)/(\d{1,4})$")
_RANGE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")


class CronError(ValueError):
    """Neplatný cron výraz. Text je česky a míří na konkrétní pole."""


@dataclass(frozen=True)
class CronSpec:
    """Rozparsovaný cron: pět množin povolených hodnot + dva příznaky."""

    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    #: Bylo pole „den v měsíci“ omezené (tj. není to `*`)?
    day_restricted: bool
    #: Bylo pole „den v týdnu“ omezené?
    weekday_restricted: bool


# --------------------------------------------------------------------------- #
# Parsování
# --------------------------------------------------------------------------- #


def _parse_field(raw: str, index: int) -> frozenset[int]:
    """Jedno pole cronu na množinu hodnot. Vyhazuje :class:`CronError`."""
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

    Neděle je 0 i 7, jak je u cronu zvykem; 7 se převede na 0, aby se
    ``0,7`` nepočítalo jako dva různé dny.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise CronError("Cron výraz je prázdný.")
    fields = expr.split()
    if len(fields) != 5:
        raise CronError(
            f"Cron má mít pět polí (minuta hodina den měsíc den_v_týdnu), "
            f"tenhle jich má {len(fields)}."
        )

    # Neděle jako 7 se musí srovnat před kontrolou rozsahu 0-6.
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
    """Rychlá otázka bez výjimky — pro validace, které jen ano/ne."""
    try:
        parse_cron(expr)
        return True
    except CronError:
        return False


# --------------------------------------------------------------------------- #
# Vyhodnocení
# --------------------------------------------------------------------------- #


def _weekday(dt: datetime) -> int:
    """Cronový den v týdnu: 0 = neděle (Python má 0 = pondělí)."""
    return (dt.weekday() + 1) % 7


def _day_matches(spec: CronSpec, dt: datetime) -> bool:
    """
    Den podle klasické (Vixie) sémantiky cronu.

    Když jsou omezená OBĚ pole (den v měsíci i den v týdnu), platí SJEDNOCENÍ —
    ``0 0 13 * 5`` znamená „třináctého a k tomu každý pátek“, ne „pátek
    třináctého“. Je to překvapivé, ale je to to, co dělá cron všude jinde, a
    rozcházet se s ním by bylo horší.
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
    První okamžik po ``after``, který výrazu vyhovuje. ``None`` = kalendářně nikdy.

    Hledá se po dnech, ne po minutách: den se zamítne jedním testem a teprve
    ve vyhovujícím dni se prochází setříděné hodiny a minuty. Pět let dopředu
    je tak nejvýš ~1800 iterací vnějšího cyklu místo dvou a půl milionu.

    ``after`` se bere jako VÝLUČNÁ hranice: když je právě 9:00 a cron je „v 9:00“,
    vrátí se zítřejších devět. Jinak by se stejná zpráva poslala dvakrát za
    minutu, ve které smyčka běží dvakrát.
    """
    zone = tz if tz is not None else prague_tz()
    local = after.astimezone(zone) if after.tzinfo else after.replace(tzinfo=zone)
    # Začínáme následující celou minutou — vteřiny a mikrosekundy cron nezná.
    cursor = local.replace(second=0, microsecond=0) + timedelta(minutes=1)

    hours = sorted(spec.hours)
    minutes = sorted(spec.minutes)

    day = cursor.date()
    for offset in range(MAX_SEARCH_DAYS):
        probe = datetime(day.year, day.month, day.day, tzinfo=zone) + timedelta(days=offset)
        # Aritmetika s timedelta na aware datetime v zóně počítá absolutně,
        # takže po přechodu času se den může „posunout“ o hodinu; normalizujeme
        # zpět na půlnoc daného kalendářního dne.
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
    Další běh opakované zprávy.

    Zmeškané časy se PŘESKAKUJÍ. Když byl bot čtyři hodiny dole a interval je
    deset minut, nikdo nechce dvacet čtyři zpráv naráz — chce další zprávu za
    deset minut. Proto se posouvá po celých intervalech, dokud se výsledek
    nedostane před současnost.
    """
    step = timedelta(minutes=max(MIN_INTERVAL_MIN, min(MAX_INTERVAL_MIN, int(interval_min))))
    if last_run_at is None:
        return now + step
    nxt = last_run_at + step
    if nxt > now:
        return nxt
    # Kolik celých kroků od posledního běhu uplynulo (bez cyklu, ať to je O(1)).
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
    Jednotný výpočet `next_run_at` pro všechny tři druhy plánu.

    Vrací ``(kdy, chyba)`` — právě jedno z nich je vyplněné. Chyba je česká věta,
    která se zapíše do `scheduled_messages.last_error`, aby ji web ukázal
    u řádku; plán se tím zároveň považuje za neproveditelný a bot ho vypne.

    ``once`` po odeslání (`last_run_at` vyplněné) vrací ``(None, None)``: je
    hotové, není co plánovat.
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
    Propásla jednorázová zpráva svůj termín natolik, že už se posílat nemá?

    Bez tohohle by zpráva „v pátek v 18:00“, kterou bot kvůli výpadku minul,
    dorazila v pondělí ráno — a přesně tahle zpráva je typicky pozvánka na
    něco, co už bylo. Po uplynutí tolerance se plán vypne s vysvětlením.
    """
    if str(kind or "").lower() != "once" or last_run_at is not None or run_at is None:
        return False
    return now - run_at > timedelta(hours=tolerance_h)
