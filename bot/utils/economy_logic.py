# bot/utils/economy_logic.py
#
# Pure (Discord-free, DB-free) mechanics of the XP / points economy.
#
# WHY THIS EXISTS
# ---------------
# The owner asked for "better XP collection", but every number in an economy
# that already has ~4 years of history is a *policy* decision, not a technical
# one. So this module ships the mechanics and leaves the numbers alone:
#
#   * every knob lives in the ``economy`` section of ``bot_config`` (contract
#     docs/2026-07-28-db-kontrakt-web.md §3), deep-merged over these defaults;
#   * the defaults below reproduce TODAY'S behaviour bit for bit — 5 XP + 1
#     point per message on a 15 s cooldown, 2 XP + 1 point per received
#     reaction on a 60 s per-(reactor, author) cooldown, 500 XP daily cap;
#   * every new mechanic (diminishing returns, length bonus, reaction weight,
#     account-age gate) is DISABLED or neutral by default, so nothing changes
#     until somebody flips it from the web.
#
# Everything here is a pure function or a bounded in-memory helper, so it is
# unit-testable without a bot, a gateway or a database.
from __future__ import annotations

import math
import re
from collections import deque
from datetime import datetime, timedelta
from typing import Any

# --------------------------------------------------------------------------- #
# Defaults — MUST equal today's behaviour. Changing anything here is an
# economy change and needs the owner's sign-off.
# --------------------------------------------------------------------------- #

ECONOMY_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "message": {
        "xp": 5,
        "points": 1,
        "cooldown_sec": 15,
    },
    "reaction": {
        "xp": 2,
        "points": 1,
        "cooldown_sec": 60,
        # Multiplier on the *received* reaction award. 1.0 == today. The web
        # design wants "reactions weigh more than messages"; raising this to
        # 2.0 is the single switch that does it. NOT enabled here.
        "weight": 1.0,
        # Today a reaction from a bot account is awarded like any other.
        "ignore_bot_reactors": False,
        # 0 = off. Ignore reactions from accounts younger than N days
        # (throwaway alt farming). Self-reactions are always ignored — that is
        # hardcoded in the cog and not configurable.
        "min_account_age_days": 0,
    },
    # 0 = unlimited. Today: 500 XP/day, enforced against xp_stats.daily_xp.
    "daily_cap_xp": 500,
    # `/xp daily` — until now three constants hardcoded in the cog (a TODO(config)
    # had been there since the first wave). They are numbers like any other in this
    # section, so they belong here: an admin changes them from the web without
    # having to redeploy the bot.
    "daily": {
        "base": 100,  # base reward in points
        "streak_bonus": 25,  # increment for each day of the streak
        "cooldown_hours": 24,  # how often it can be claimed
    },
    "diminishing": {
        "enabled": False,
        "window_min": 10,
        # "after N awarded messages inside the window, multiply by factor".
        # Steps are cumulative: the LAST matching step wins.
        "steps": [
            {"after": 10, "factor": 0.5},
            {"after": 20, "factor": 0.25},
        ],
    },
    "length_bonus": {
        "enabled": False,
        # Measured on the CLEANED text (see :func:`effective_length`).
        "min_chars": 120,
        "bonus_xp": 2,
        "bonus_points": 0,
    },
}

# Sanity clamps — a bad value from the web must never produce a 10^9 XP award.
_MAX_AWARD = 1000
_MAX_COOLDOWN_SEC = 86_400
_MAX_WEIGHT = 10.0
_MAX_DAILY_CAP = 1_000_000
_MAX_ACCOUNT_AGE_DAYS = 3650
_MAX_WINDOW_MIN = 1440
_MAX_STEPS = 10
_MAX_MIN_CHARS = 4000
_MAX_DAILY_REWARD = 100_000
_MAX_DAILY_COOLDOWN_H = 8760  # one year


# --------------------------------------------------------------------------- #
# Coercion helpers
# --------------------------------------------------------------------------- #


def _as_int(value: Any, default: int, *, lo: int, hi: int) -> int:
    """Best-effort int with clamping. Anything unusable falls back to default."""
    try:
        if isinstance(value, bool):
            raise TypeError
        out = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, out))


def _as_float(value: Any, default: float, *, lo: float, hi: float) -> float:
    try:
        if isinstance(value, bool):
            raise TypeError
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    return max(lo, min(hi, out))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _section(raw: Any, key: str) -> dict[str, Any]:
    sub = (raw or {}).get(key) if isinstance(raw, dict) else None
    return sub if isinstance(sub, dict) else {}


def normalize_steps(raw: Any, fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Coerce the diminishing-returns ladder into a sorted, clamped list.

    Garbage entries are dropped rather than raising — one bad row from the web
    must not disable the whole economy. An entirely unusable list falls back to
    the shipped default ladder (which is inert while ``enabled`` is false).
    """
    if not isinstance(raw, list):
        return [dict(s) for s in fallback]
    out: list[dict[str, Any]] = []
    for item in raw[: _MAX_STEPS * 4]:
        if not isinstance(item, dict):
            continue
        after = _as_int(item.get("after"), 0, lo=0, hi=10_000)
        if after < 1:
            continue
        factor = _as_float(item.get("factor"), -1.0, lo=0.0, hi=1.0)
        if factor < 0:
            continue
        out.append({"after": after, "factor": factor})
    if not out:
        return [dict(s) for s in fallback]
    out.sort(key=lambda s: s["after"])
    return out[:_MAX_STEPS]


def normalize_economy_config(raw: Any) -> dict[str, Any]:
    """
    Turn anything the web wrote into a complete, safe economy config.

    Never raises and never returns a partial dict, so every caller can index it
    without ``.get`` gymnastics. Missing keys fall back to
    :data:`ECONOMY_DEFAULTS`, i.e. to today's behaviour.
    """
    d = ECONOMY_DEFAULTS
    raw = raw if isinstance(raw, dict) else {}

    msg = _section(raw, "message")
    rx = _section(raw, "reaction")
    dim = _section(raw, "diminishing")
    lb = _section(raw, "length_bonus")
    daily = _section(raw, "daily")

    return {
        "enabled": _as_bool(raw.get("enabled"), d["enabled"]),
        "message": {
            "xp": _as_int(msg.get("xp"), d["message"]["xp"], lo=0, hi=_MAX_AWARD),
            "points": _as_int(msg.get("points"), d["message"]["points"], lo=0, hi=_MAX_AWARD),
            "cooldown_sec": _as_int(
                msg.get("cooldown_sec"),
                d["message"]["cooldown_sec"],
                lo=0,
                hi=_MAX_COOLDOWN_SEC,
            ),
        },
        "reaction": {
            "xp": _as_int(rx.get("xp"), d["reaction"]["xp"], lo=0, hi=_MAX_AWARD),
            "points": _as_int(rx.get("points"), d["reaction"]["points"], lo=0, hi=_MAX_AWARD),
            "cooldown_sec": _as_int(
                rx.get("cooldown_sec"),
                d["reaction"]["cooldown_sec"],
                lo=0,
                hi=_MAX_COOLDOWN_SEC,
            ),
            "weight": _as_float(rx.get("weight"), d["reaction"]["weight"], lo=0.0, hi=_MAX_WEIGHT),
            "ignore_bot_reactors": _as_bool(
                rx.get("ignore_bot_reactors"), d["reaction"]["ignore_bot_reactors"]
            ),
            "min_account_age_days": _as_int(
                rx.get("min_account_age_days"),
                d["reaction"]["min_account_age_days"],
                lo=0,
                hi=_MAX_ACCOUNT_AGE_DAYS,
            ),
        },
        "daily_cap_xp": _as_int(
            raw.get("daily_cap_xp"), d["daily_cap_xp"], lo=0, hi=_MAX_DAILY_CAP
        ),
        "daily": {
            "base": _as_int(daily.get("base"), d["daily"]["base"], lo=0, hi=_MAX_DAILY_REWARD),
            "streak_bonus": _as_int(
                daily.get("streak_bonus"), d["daily"]["streak_bonus"], lo=0, hi=_MAX_DAILY_REWARD
            ),
            # Zero would mean "claim as often as you like" — the daily reward would
            # become a button for infinite points, so the minimum is one hour.
            "cooldown_hours": _as_int(
                daily.get("cooldown_hours"),
                d["daily"]["cooldown_hours"],
                lo=1,
                hi=_MAX_DAILY_COOLDOWN_H,
            ),
        },
        "diminishing": {
            "enabled": _as_bool(dim.get("enabled"), d["diminishing"]["enabled"]),
            "window_min": _as_int(
                dim.get("window_min"), d["diminishing"]["window_min"], lo=1, hi=_MAX_WINDOW_MIN
            ),
            "steps": normalize_steps(dim.get("steps"), d["diminishing"]["steps"]),
        },
        "length_bonus": {
            "enabled": _as_bool(lb.get("enabled"), d["length_bonus"]["enabled"]),
            "min_chars": _as_int(
                lb.get("min_chars"), d["length_bonus"]["min_chars"], lo=1, hi=_MAX_MIN_CHARS
            ),
            "bonus_xp": _as_int(
                lb.get("bonus_xp"), d["length_bonus"]["bonus_xp"], lo=0, hi=_MAX_AWARD
            ),
            "bonus_points": _as_int(
                lb.get("bonus_points"), d["length_bonus"]["bonus_points"], lo=0, hi=_MAX_AWARD
            ),
        },
    }


def merge_economy(base: Any, overlay: Any) -> dict[str, Any]:
    """
    Layer ``overlay`` over ``base`` and normalize the result.

    The schema is exactly two levels deep, so a plain per-section update is all
    the merge needs. ``base`` is the cog's env-derived default, which is why
    this exists at all: falling back to :data:`ECONOMY_DEFAULTS` when the
    overlay is missing a key would silently discard an ``XP_PER_MESSAGE`` set in
    the deployment.
    """
    out = normalize_economy_config(base)
    for key, value in (overlay or {}).items() if isinstance(overlay, dict) else ():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = value
    return normalize_economy_config(out)


def build_economy_defaults(bot_config: Any) -> dict[str, Any]:
    """
    Seed the ``economy`` defaults from the legacy env-var config object.

    The env vars (``XP_PER_MESSAGE`` & co.) predate this module and may be set
    in the deployment, so they — not the literals above — are the real "today".
    The result is what gets registered as the bot_config whitelist default and
    mirrored into ``effective.economy``; the web overlay merges on top of it.
    """
    cfg = normalize_economy_config(
        {
            "enabled": getattr(bot_config, "xp_enabled", ECONOMY_DEFAULTS["enabled"]),
            "message": {
                "xp": getattr(bot_config, "xp_per_message", ECONOMY_DEFAULTS["message"]["xp"]),
                "points": getattr(
                    bot_config, "points_per_message", ECONOMY_DEFAULTS["message"]["points"]
                ),
                "cooldown_sec": getattr(
                    bot_config,
                    "xp_message_cooldown_sec",
                    ECONOMY_DEFAULTS["message"]["cooldown_sec"],
                ),
            },
            "reaction": {
                "xp": getattr(
                    bot_config, "xp_per_reaction_received", ECONOMY_DEFAULTS["reaction"]["xp"]
                ),
                "points": getattr(
                    bot_config,
                    "points_per_reaction_received",
                    ECONOMY_DEFAULTS["reaction"]["points"],
                ),
                "cooldown_sec": getattr(
                    bot_config,
                    "xp_reaction_cooldown_sec",
                    ECONOMY_DEFAULTS["reaction"]["cooldown_sec"],
                ),
            },
            "daily_cap_xp": getattr(bot_config, "xp_daily_cap", ECONOMY_DEFAULTS["daily_cap_xp"]),
            "daily": {
                "base": getattr(bot_config, "daily_reward_base", ECONOMY_DEFAULTS["daily"]["base"]),
                "streak_bonus": getattr(
                    bot_config,
                    "daily_reward_streak_bonus",
                    ECONOMY_DEFAULTS["daily"]["streak_bonus"],
                ),
                "cooldown_hours": getattr(
                    bot_config,
                    "daily_reward_cooldown_hours",
                    ECONOMY_DEFAULTS["daily"]["cooldown_hours"],
                ),
            },
        }
    )
    return cfg


# --------------------------------------------------------------------------- #
# Text cleaning — the length bonus must not be farmable with "aaaaaa…"
# --------------------------------------------------------------------------- #

_RE_CODE_FENCE = re.compile(r"```.*?```", re.DOTALL)
_RE_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_RE_CUSTOM_EMOJI = re.compile(r"<a?:\w{2,32}:\d{15,25}>")
_RE_MENTION = re.compile(r"<(@[!&]?|#|t:)\d+(:[tTdDfFR])?>")
_RE_UNICODE_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"  # pictographs, emoticons, transport, symbols
    "←-⇿"  # arrows
    "☀-➿"  # misc symbols & dingbats
    "⬀-⯿"
    "︀-️"  # variation selectors
    "\U0001f1e6-\U0001f1ff"  # regional indicators (flags)
    "‍"  # ZWJ
    "]+"
)
# Three or more identical characters collapse to two ("aaaaa" -> "aa").
_RE_REPEAT_CHAR = re.compile(r"(.)\1{2,}", re.DOTALL)
_RE_WS = re.compile(r"\s+")


def clean_text(content: str | None) -> str:
    """
    Strip the things that inflate a message without adding content.

    Removed: fenced code blocks, URLs, custom and unicode emoji, mentions and
    timestamp tags. Runs of the same character collapse to two, whitespace
    collapses to a single space. Deliberately a cheap heuristic — its only job
    is to make the length bonus (which is opt-in) not trivially farmable.
    """
    text = str(content or "")
    text = _RE_CODE_FENCE.sub(" ", text)
    text = _RE_URL.sub(" ", text)
    text = _RE_CUSTOM_EMOJI.sub(" ", text)
    text = _RE_MENTION.sub(" ", text)
    text = _RE_UNICODE_EMOJI.sub(" ", text)
    text = _RE_REPEAT_CHAR.sub(r"\1\1", text)
    return _RE_WS.sub(" ", text).strip()


def effective_length(content: str | None) -> int:
    """Length of :func:`clean_text` — what the length bonus is measured against."""
    return len(clean_text(content))


# --------------------------------------------------------------------------- #
# Diminishing returns
# --------------------------------------------------------------------------- #


def diminishing_factor(recent_count: int, steps: list[dict[str, Any]] | None) -> float:
    """
    Multiplier for the ``recent_count``-th awarded message inside the window.

    ``recent_count`` counts the current message (1 = first in window). A step
    ``{"after": 10, "factor": 0.5}`` means messages 1-10 keep the full award and
    the 11th onwards gets half. The last matching step wins, so the ladder can
    keep stepping down.
    """
    factor = 1.0
    try:
        count = int(recent_count)
    except (TypeError, ValueError):
        return 1.0
    for step in steps or []:
        try:
            if count > int(step["after"]):
                factor = float(step["factor"])
        except (KeyError, TypeError, ValueError):
            continue
    return max(0.0, min(1.0, factor))


def scale_award(value: int, factor: float) -> int:
    """
    Scale an award, floor-rounded, but never down to zero while both the base
    award and the factor are positive — a user who is still talking should still
    see *something*, otherwise the mechanic reads as "the bot broke".
    """
    if value <= 0 or factor <= 0:
        return 0
    scaled = math.floor(value * factor + 1e-9)
    return max(1, int(scaled))


class ActivityWindow:
    """
    Bounded per-user sliding window of award timestamps.

    Only awarded messages are recorded (the cooldown already throttles the
    rest), so the deques stay short. Entries older than the window are dropped
    on every touch and empty users are evicted, so this cannot grow unbounded.
    """

    def __init__(self, *, max_per_user: int = 200) -> None:
        self._hits: dict[int, deque[float]] = {}
        self._max_per_user = max(1, int(max_per_user))

    def record(self, user_id: int, now: float, window_sec: float) -> int:
        """Record an award and return how many fall inside the window (incl. it)."""
        window_sec = max(0.0, float(window_sec))
        dq = self._hits.get(user_id)
        if dq is None:
            dq = self._hits[user_id] = deque()
        cutoff = now - window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()
        dq.append(now)
        while len(dq) > self._max_per_user:
            dq.popleft()
        return len(dq)

    def count(self, user_id: int, now: float, window_sec: float) -> int:
        """Current in-window count without recording anything."""
        dq = self._hits.get(user_id)
        if not dq:
            return 0
        cutoff = now - max(0.0, float(window_sec))
        return sum(1 for ts in dq if ts > cutoff)

    def sweep(self, now: float, window_sec: float) -> int:
        """Drop expired timestamps and empty users. Returns users evicted."""
        cutoff = now - max(0.0, float(window_sec))
        evicted = 0
        for user_id in list(self._hits):
            dq = self._hits[user_id]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                del self._hits[user_id]
                evicted += 1
        return evicted

    def __len__(self) -> int:  # pragma: no cover - trivial
        return len(self._hits)


# --------------------------------------------------------------------------- #
# Award computation
# --------------------------------------------------------------------------- #


def compute_message_award(
    content: str | None, cfg: dict[str, Any], *, recent_count: int = 1
) -> dict[str, Any]:
    """
    XP/points for one message that already passed the cooldown.

    Returns ``{"xp", "points", "factor", "bonus_xp", "bonus_points"}`` — the
    breakdown is kept so ``/diag`` and the tests can assert *why* an award came
    out the size it did. The length bonus is added AFTER the diminishing factor:
    writing something substantial should stay worth it even while the ladder is
    throttling volume.
    """
    msg = cfg["message"]
    factor = 1.0
    if cfg["diminishing"]["enabled"]:
        factor = diminishing_factor(recent_count, cfg["diminishing"]["steps"])
    xp = scale_award(int(msg["xp"]), factor)
    points = scale_award(int(msg["points"]), factor)

    bonus_xp = bonus_points = 0
    lb = cfg["length_bonus"]
    if lb["enabled"] and effective_length(content) >= int(lb["min_chars"]):
        bonus_xp = int(lb["bonus_xp"])
        bonus_points = int(lb["bonus_points"])

    return {
        "xp": xp + bonus_xp,
        "points": points + bonus_points,
        "factor": factor,
        "bonus_xp": bonus_xp,
        "bonus_points": bonus_points,
    }


def compute_reaction_award(cfg: dict[str, Any]) -> dict[str, Any]:
    """XP/points for one received reaction, with the reaction weight applied."""
    rx = cfg["reaction"]
    weight = float(rx["weight"])
    return {
        "xp": scale_award_weighted(int(rx["xp"]), weight),
        "points": scale_award_weighted(int(rx["points"]), weight),
        "weight": weight,
    }


def scale_award_weighted(value: int, weight: float) -> int:
    """
    Like :func:`scale_award` but allows weights above 1.0 (reactions can be made
    worth *more* than they are today, which is the point of the knob).
    """
    if value <= 0 or weight <= 0:
        return 0
    return max(1, math.floor(value * weight + 1e-9))


def clamp_to_daily_cap(xp: int, todays_xp: int, cap: int) -> int:
    """
    Trim an award so ``daily_xp`` never exceeds the cap. ``cap <= 0`` disables
    the cap entirely. Mirrors what the cog does today (``min(xp, cap - todays)``)
    but never returns a negative number.
    """
    xp = max(0, int(xp))
    if cap is None or int(cap) <= 0:
        return xp
    remaining = int(cap) - max(0, int(todays_xp))
    if remaining <= 0:
        return 0
    return min(xp, remaining)


def account_age_ok(created_at: datetime | None, now: datetime | None, min_days: int) -> bool:
    """
    Anti-abuse gate for reaction farming from fresh alt accounts.

    ``min_days <= 0`` disables the check (the default). An unknown creation date
    passes: refusing XP because we could not read a timestamp would be a silent,
    unexplainable penalty for a legitimate user.
    """
    try:
        min_days = int(min_days)
    except (TypeError, ValueError):
        return True
    if min_days <= 0:
        return True
    if created_at is None or now is None:
        return True
    try:
        return (now - created_at) >= timedelta(days=min_days)
    except (TypeError, ValueError):
        return True


def should_award_reaction(
    cfg: dict[str, Any],
    *,
    reactor_is_bot: bool,
    reactor_id: int,
    author_id: int,
    reactor_created_at: datetime | None = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """
    All the non-cooldown reaction gates in one pure place.

    Returns ``(allowed, reason)``; ``reason`` is "" when allowed and a short
    machine-readable tag otherwise (``self``, ``bot``, ``young_account``), which
    is what the diagnostics counters group by.
    """
    if reactor_id == author_id:
        return False, "self"
    if reactor_is_bot and cfg["reaction"]["ignore_bot_reactors"]:
        return False, "bot"
    if not account_age_ok(reactor_created_at, now, cfg["reaction"]["min_account_age_days"]):
        return False, "young_account"
    return True, ""
