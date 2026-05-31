"""
Unit tests for the revised XP / points economy.

These cover the *pure* (Discord/DB-free) building blocks of the point system:

  * the leveling curve (xp -> level) — monotonicity + concrete values,
  * the cooldown logic shared by message and reaction XP awards,
  * the reaction anti-farm cooldown keyed per (reactor, author) pair,
  * the per-view ``_processing`` double-click / double-spend guard behaviour,
  * the invariant that points can never go negative (``adjust_points``),

plus a couple of lightweight DB-shaped tests using an in-memory fake asyncpg
pool, so the leveling SQL and the negative-balance guard are exercised without a
real PostgreSQL instance.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_economy.py -v
"""

import asyncio
import math
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.economy_cog import _cooldown_ok  # noqa: E402
from bot.database.queries.economy_queries import (  # noqa: E402
    XP_PER_LEVEL_UNIT,
    EconomyQueries,
    level_to_xp,
    xp_to_level,
)


# --------------------------------------------------------------------------- #
# Leveling curve: level = max(1, floor(sqrt(xp / 50)))
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "xp,level",
    [
        (0, 1),          # fresh user / empty row -> level 1, not 0
        (-100, 1),       # never negative
        (1, 1),
        (49, 1),
        (50, 1),         # floor(sqrt(1)) = 1
        (199, 1),        # floor(sqrt(3.98)) = 1
        (200, 2),        # floor(sqrt(4)) = 2  -> 50 * 2^2
        (449, 2),
        (450, 3),        # 50 * 3^2
        (800, 4),        # 50 * 4^2
        (5000, 10),      # 50 * 10^2
        (5049, 10),
        (5100, 10),      # still 10 until 50*11^2 = 6050
        (6050, 11),
    ],
)
def test_xp_to_level_concrete_values(xp, level):
    assert xp_to_level(xp) == level


def test_xp_to_level_is_monotonic_non_decreasing():
    prev = -1
    for xp in range(0, 60_000, 7):
        lvl = xp_to_level(xp)
        assert lvl >= prev, f"level decreased at xp={xp}"
        prev = lvl


def test_xp_to_level_matches_reference_formula():
    for xp in range(0, 50_000, 13):
        expected = max(1, int(math.isqrt(xp // XP_PER_LEVEL_UNIT)))
        assert xp_to_level(xp) == expected


def test_level_to_xp_is_inverse_threshold():
    # level_to_xp(N) is the minimum xp that yields exactly level N.
    for level in range(2, 30):
        threshold = level_to_xp(level)
        assert xp_to_level(threshold) == level
        assert xp_to_level(threshold - 1) == level - 1


def test_level_to_xp_floor_levels():
    assert level_to_xp(0) == 0
    assert level_to_xp(1) == 0
    assert level_to_xp(2) == 200
    assert level_to_xp(10) == 5000


# --------------------------------------------------------------------------- #
# Cooldown logic (shared by message + reaction XP)
# --------------------------------------------------------------------------- #

def test_cooldown_first_call_allowed():
    store: dict = {}
    assert _cooldown_ok(store, 42, cooldown=15, now=1000.0) is True
    assert store[42] == 1000.0


def test_cooldown_blocks_within_window():
    store: dict = {}
    assert _cooldown_ok(store, 42, cooldown=15, now=1000.0) is True
    # 10s later, still within the 15s window
    assert _cooldown_ok(store, 42, cooldown=15, now=1010.0) is False
    # timestamp must NOT advance on a blocked call
    assert store[42] == 1000.0


def test_cooldown_allows_after_window():
    store: dict = {}
    assert _cooldown_ok(store, 42, cooldown=15, now=1000.0) is True
    assert _cooldown_ok(store, 42, cooldown=15, now=1015.0) is True
    assert store[42] == 1015.0


def test_cooldown_boundary_is_inclusive():
    store: dict = {}
    _cooldown_ok(store, 1, cooldown=15, now=100.0)
    # exactly == cooldown elapsed -> allowed
    assert _cooldown_ok(store, 1, cooldown=15, now=115.0) is True


def test_cooldown_independent_per_key():
    store: dict = {}
    assert _cooldown_ok(store, 1, cooldown=15, now=100.0) is True
    assert _cooldown_ok(store, 2, cooldown=15, now=100.0) is True  # different user
    assert _cooldown_ok(store, 1, cooldown=15, now=101.0) is False


def test_reaction_cooldown_keyed_per_pair():
    """A reaction cooldown keyed on (reactor, author) must let user A react to
    both B and C, but block A spamming B within the window — and crucially the
    reverse pair (B reacting to A) is independent (mutual farming is per pair)."""
    store: dict = {}
    t = 1_000_000.0  # realistic epoch base (avoid colliding with the 0.0 default)
    # A -> B allowed, then blocked
    assert _cooldown_ok(store, (1, 2), cooldown=60, now=t) is True
    assert _cooldown_ok(store, (1, 2), cooldown=60, now=t + 30) is False
    # A -> C still allowed (different author)
    assert _cooldown_ok(store, (1, 3), cooldown=60, now=t + 30) is True
    # B -> A is a different pair, independent of A -> B
    assert _cooldown_ok(store, (2, 1), cooldown=60, now=t + 30) is True
    # after the window, A -> B allowed again
    assert _cooldown_ok(store, (1, 2), cooldown=60, now=t + 61) is True


# --------------------------------------------------------------------------- #
# _processing double-click / double-spend guard behaviour
# --------------------------------------------------------------------------- #

class _GuardedView:
    """Minimal stand-in mirroring the guard pattern used by the casino/gambling
    views: a re-entrant call while ``_processing`` (or after ``_done``) is a
    no-op, so a double-click cannot place a second bet."""

    def __init__(self):
        self._processing = False
        self._done = False
        self.resolutions = 0

    async def resolve(self):
        if self._processing or self._done:
            return False
        self._processing = True
        try:
            await asyncio.sleep(0)  # simulate awaiting DB / animation
            self.resolutions += 1
            self._done = True
            return True
        finally:
            self._processing = False


def test_processing_guard_blocks_concurrent_double_click():
    async def scenario():
        v = _GuardedView()
        # fire two clicks "at once"
        results = await asyncio.gather(v.resolve(), v.resolve())
        return v, results

    v, results = asyncio.run(scenario())
    # exactly one resolution should have happened
    assert v.resolutions == 1
    assert sorted(results, key=lambda r: r is True) == [False, True]


def test_processing_guard_blocks_second_click_after_done():
    async def scenario():
        v = _GuardedView()
        first = await v.resolve()
        second = await v.resolve()  # user clicks again after it finished
        return v, first, second

    v, first, second = asyncio.run(scenario())
    assert first is True
    assert second is False
    assert v.resolutions == 1


# --------------------------------------------------------------------------- #
# In-memory fake asyncpg pool to exercise the leveling SQL path & the
# never-negative-points invariant without a real database.
# --------------------------------------------------------------------------- #

class _FakeConn:
    """Tiny fake implementing just enough of asyncpg.Connection for the
    EconomyQueries write paths. State is a single xp_stats row dict."""

    def __init__(self, state: dict):
        self.state = state

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                return False

        return _Tx()

    async def execute(self, sql: str, *args):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO xp_stats"):
            # _ensure_row: only set defaults if missing
            uid = args[0]
            self.state.setdefault(
                "user_id", uid
            )
            self.state.setdefault("xp", 0)
            self.state.setdefault("points", 0)
            self.state.setdefault("level", 1)
            self.state.setdefault("messages", 0)
            self.state.setdefault("reactions_received", 0)
        elif s.startswith("UPDATE xp_stats SET xp = xp + $2, points = points + $3, messages"):
            # add_message_xp
            xp, points = args[1], args[2]
            self.state["xp"] += xp
            self.state["points"] += points
            self.state["messages"] += 1
            self.state["level"] = max(1, int(math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT)))
        elif s.startswith(
            "UPDATE xp_stats SET xp = xp + $2, points = points + $3, reactions_received"
        ):
            xp, points = args[1], args[2]
            self.state["xp"] += xp
            self.state["points"] += points
            self.state["reactions_received"] += 1
            self.state["level"] = max(1, int(math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT)))
        elif s.startswith("UPDATE xp_stats SET points = points + $2, xp = xp + $3"):
            # adjust_points
            delta_points, delta_xp = args[1], args[2]
            self.state["points"] += delta_points
            self.state["xp"] += delta_xp
            self.state["level"] = max(1, int(math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT)))
        elif s.startswith("INSERT INTO xp_events"):
            pass
        else:
            pass

    async def fetchrow(self, sql: str, *args):
        return dict(self.state) if self.state.get("user_id") is not None else None


class _FakePool:
    def __init__(self):
        self.state: dict = {}

    def acquire(self):
        conn = _FakeConn(self.state)

        class _Acq:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                return False

        return _Acq()


def test_add_message_xp_updates_level():
    pool = _FakePool()

    async def run():
        # award enough message xp to reach level 2 (need >=200 xp)
        for _ in range(40):
            await EconomyQueries.add_message_xp(pool, user_id=7, xp=5, points=1)
        return await EconomyQueries.get_stats(pool, 7)

    st = asyncio.run(run())
    assert st["xp"] == 200
    assert st["points"] == 40
    assert st["messages"] == 40
    assert st["level"] == xp_to_level(200) == 2


def test_reaction_xp_updates_level_consistently():
    pool = _FakePool()

    async def run():
        for _ in range(100):
            await EconomyQueries.add_reaction_received(pool, 9, xp=2, points=1, meta="x")
        return await EconomyQueries.get_stats(pool, 9)

    st = asyncio.run(run())
    assert st["xp"] == 200
    assert st["reactions_received"] == 100
    assert st["level"] == xp_to_level(st["xp"])


def test_adjust_points_never_goes_negative():
    pool = _FakePool()

    async def run():
        await EconomyQueries.award_points(pool, 5, 100, meta="seed")
        # spending more than balance must raise, not produce negative points
        with pytest.raises(ValueError):
            await EconomyQueries.spend_points(pool, 5, 250, meta="overspend")
        return await EconomyQueries.get_stats(pool, 5)

    st = asyncio.run(run())
    assert st["points"] == 100  # unchanged after the rejected overspend
    assert st["points"] >= 0


def test_spend_points_rejects_non_positive_amount():
    pool = _FakePool()

    async def run():
        with pytest.raises(ValueError):
            await EconomyQueries.spend_points(pool, 1, 0, meta="zero")
        with pytest.raises(ValueError):
            await EconomyQueries.spend_points(pool, 1, -5, meta="neg")

    asyncio.run(run())
