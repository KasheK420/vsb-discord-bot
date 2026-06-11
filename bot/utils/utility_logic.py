# bot/utils/utility_logic.py
#
# Pure, Discord/DB-free helpers for the utility cogs. Kept separate so they are
# trivially unit-testable (see tests/test_utility.py).
from __future__ import annotations

import re
import secrets
from collections.abc import Sequence

# Supported duration units -> seconds. Order in the regex does not matter; we
# scan all unit groups and sum them, so "1d2h30m" works as well as "10m".
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}

_DURATION_TOKEN = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)

# Max poll options Discord can reasonably display with buttons / number emojis.
MAX_POLL_OPTIONS = 10
MIN_POLL_OPTIONS = 2

# Sane bounds for durations (1s .. 365d).
MIN_DURATION_SECONDS = 1
MAX_DURATION_SECONDS = 365 * 86400

# Limits used by the reminder + tag commands.
MAX_REMINDERS_PER_USER = 25
MAX_TAG_NAME_LEN = 64
MAX_TAG_CONTENT_LEN = 2000


class TagNameError(ValueError):
    """Raised for an invalid tag name."""


def normalize_tag_name(name: str) -> str:
    """Normalise a tag name for storage / lookup.

    * Strips surrounding whitespace, lower-cases.
    * Collapses internal whitespace to single dashes so ``"hello  world"`` and
      ``"hello world"`` resolve to the same tag (``hello-world``).
    * Allows letters (incl. diacritics), digits, ``-`` and ``_``.
    * Length 1..MAX_TAG_NAME_LEN.

    Raises ``TagNameError`` on invalid input.
    """
    if name is None:
        raise TagNameError("Prázdný název tagu.")
    n = name.strip().lower()
    n = re.sub(r"\s+", "-", n)
    if not n:
        raise TagNameError("Prázdný název tagu.")
    if len(n) > MAX_TAG_NAME_LEN:
        raise TagNameError(f"Název tagu je příliš dlouhý (max {MAX_TAG_NAME_LEN} znaků).")
    # Disallow control chars / leading-dot etc.; keep it word-like.
    if not re.fullmatch(r"[\w\-]+", n, re.UNICODE):
        raise TagNameError("Název tagu smí obsahovat jen písmena, číslice, '-' a '_'.")
    return n


def sanitize_mentions(text: str) -> str:
    """Defang mass/role/user mentions in user-supplied content so tags and polls
    cannot be used to ping ``@everyone``/``@here``/roles.

    We insert a zero-width space after the ``@`` so it renders normally but does
    not trigger a mention. Used as defence-in-depth alongside Discord's
    ``allowed_mentions``.
    """
    if not text:
        return text
    return text.replace("@everyone", "@​everyone").replace("@here", "@​here")


def poll_results(question: str, options: Sequence[str], counts: dict[int, int]) -> str:
    """Build a plain-text results summary (used when a poll is closed)."""
    total = sum(counts.values())
    lines = [f"📊 Výsledky ankety: {question}", ""]
    # rank options by votes desc, then original order
    ranked = sorted(range(len(options)), key=lambda i: (-counts.get(i, 0), i))
    for rank, idx in enumerate(ranked, start=1):
        c = counts.get(idx, 0)
        pct = (c / total * 100) if total else 0
        lines.append(f"{rank}. {options[idx]} — {c} hlasů ({pct:.0f}%)")
    lines.append("")
    lines.append(f"Celkem hlasů: {total}")
    return "\n".join(lines)


class DurationError(ValueError):
    """Raised for an unparseable or out-of-range duration string."""


def parse_duration(text: str) -> int:
    """Parse a human duration like ``10m``, ``2h``, ``1d``, ``30s`` or a compound
    ``1d2h30m`` into a number of seconds.

    Rules:
      * Units: s (sec), m (min), h (hour), d (day), w (week).
      * Whitespace between number and unit is tolerated ("10 m").
      * Case-insensitive ("2H" == "2h").
      * Result must be within [1s, 365d]; otherwise ``DurationError``.
      * Empty / unit-less / garbage input raises ``DurationError``.
    """
    if text is None:
        raise DurationError("Prázdná doba trvání.")
    raw = text.strip().lower()
    if not raw:
        raise DurationError("Prázdná doba trvání.")

    matches = list(_DURATION_TOKEN.finditer(raw))
    if not matches:
        raise DurationError(f"Neplatný formát doby: {text!r} (použij např. 10m, 2h, 1d).")

    # Reject stray characters that are not part of any matched token (e.g. "10x",
    # "abc", "10m!"). We rebuild the consumed substring and compare length.
    consumed = "".join(m.group(0).replace(" ", "") for m in matches)
    stripped = raw.replace(" ", "")
    if consumed != stripped:
        raise DurationError(f"Neplatný formát doby: {text!r}.")

    total = 0
    for m in matches:
        value = int(m.group(1))
        unit = m.group(2).lower()
        total += value * _UNIT_SECONDS[unit]

    if total < MIN_DURATION_SECONDS:
        raise DurationError("Doba musí být alespoň 1 sekunda.")
    if total > MAX_DURATION_SECONDS:
        raise DurationError("Doba je příliš dlouhá (max 365 dní).")
    return total


def format_duration(seconds: int) -> str:
    """Human-readable Czech-ish compact form, e.g. 90 -> '1m 30s'."""
    if seconds <= 0:
        return "0s"
    parts: list[str] = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            qty, seconds = divmod(seconds, size)
            parts.append(f"{qty}{unit}")
    return " ".join(parts)


def validate_poll_options(options: Sequence[str]) -> list[str]:
    """Validate and normalise poll options.

    * Strips each option, drops empties.
    * Requires between MIN_POLL_OPTIONS and MAX_POLL_OPTIONS distinct options.
    * Rejects duplicates (case-insensitive).

    Returns the cleaned list. Raises ``ValueError`` on invalid input.
    """
    cleaned = [o.strip() for o in options if o and o.strip()]
    if len(cleaned) < MIN_POLL_OPTIONS:
        raise ValueError(f"Anketa potřebuje alespoň {MIN_POLL_OPTIONS} možnosti.")
    if len(cleaned) > MAX_POLL_OPTIONS:
        raise ValueError(f"Anketa může mít nejvýše {MAX_POLL_OPTIONS} možností.")
    seen = set()
    for o in cleaned:
        low = o.lower()
        if low in seen:
            raise ValueError(f"Duplicitní možnost: {o!r}.")
        seen.add(low)
    return cleaned


def draw_winners(
    entrants: Sequence[int],
    count: int,
    *,
    rng: secrets.SystemRandom | None = None,
) -> list[int]:
    """Fairly draw up to ``count`` distinct winners from ``entrants``.

    Uses ``secrets.SystemRandom`` (CSPRNG) by default for unbiased, unpredictable
    selection. A custom ``rng`` (e.g. ``random.Random(seed)``) may be injected
    for deterministic testing.

    * Deduplicates entrants while preserving first-seen order.
    * If there are fewer unique entrants than ``count``, returns all of them.
    * Returns an empty list when there are no entrants or ``count`` <= 0.
    """
    if count <= 0:
        return []
    # dedupe, preserve order
    unique: list[int] = []
    seen = set()
    for e in entrants:
        if e not in seen:
            seen.add(e)
            unique.append(e)
    if not unique:
        return []

    picker = rng if rng is not None else secrets.SystemRandom()
    if len(unique) <= count:
        return unique
    return picker.sample(unique, count)
