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

from datetime import UTC

from bot.cogs.economy_cog import _cooldown_ok
from bot.database.queries.economy_queries import (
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
        (0, 1),  # fresh user / empty row -> level 1, not 0
        (-100, 1),  # never negative
        (1, 1),
        (49, 1),
        (50, 1),  # floor(sqrt(1)) = 1
        (199, 1),  # floor(sqrt(3.98)) = 1
        (200, 2),  # floor(sqrt(4)) = 2  -> 50 * 2^2
        (449, 2),
        (450, 3),  # 50 * 3^2
        (800, 4),  # 50 * 4^2
        (5000, 10),  # 50 * 10^2
        (5049, 10),
        (5100, 10),  # still 10 until 50*11^2 = 6050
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
        expected = max(1, math.isqrt(xp // XP_PER_LEVEL_UNIT))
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
            self.state.setdefault("user_id", uid)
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
            self.state["level"] = max(1, math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT))
        elif s.startswith(
            "UPDATE xp_stats SET xp = xp + $2, points = points + $3, reactions_received"
        ):
            xp, points = args[1], args[2]
            self.state["xp"] += xp
            self.state["points"] += points
            self.state["reactions_received"] += 1
            self.state["level"] = max(1, math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT))
        elif s.startswith("UPDATE xp_stats SET points = points + $2, xp = xp + $3"):
            # adjust_points
            delta_points, delta_xp = args[1], args[2]
            self.state["points"] += delta_points
            self.state["xp"] += delta_xp
            self.state["level"] = max(1, math.isqrt(self.state["xp"] // XP_PER_LEVEL_UNIT))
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


# --------------------------------------------------------------------------- #
# pool-is-None graceful guards (read methods must not raise when DB is down)
# --------------------------------------------------------------------------- #


def test_read_methods_tolerate_none_pool():
    from bot.database.queries.shop_queries import ShopQueries

    async def run():
        assert await EconomyQueries.get_stats(None, 1) is None
        assert await EconomyQueries.leaderboard(None) == []
        assert await EconomyQueries.count_users(None) == 0
        # award with amount<=0 returns a default dict and must not crash
        out = await EconomyQueries.award_points(None, 1, 0, meta="x")
        assert out["points"] == 0
        # ensure_schema is a no-op
        await EconomyQueries.ensure_schema(None)
        await EconomyQueries.add_message_xp(None, 1, 5, 1)
        # shop read guards
        assert await ShopQueries.list_items(None) == []
        assert await ShopQueries.get_item(None, 1) is None
        await ShopQueries.ensure_schema(None)

    asyncio.run(run())


def test_spend_and_adjust_raise_on_none_pool():
    async def run():
        with pytest.raises(RuntimeError):
            await EconomyQueries.adjust_points(None, 1, 10)
        with pytest.raises(RuntimeError):
            await EconomyQueries.transfer_points(None, 1, 2, 10)
        with pytest.raises(RuntimeError):
            await EconomyQueries.claim_daily(None, 1, base_reward=100)

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# Casino / gambling pure math: house edge & correctness
# --------------------------------------------------------------------------- #


def test_baccarat_total_ace_is_one_face_is_zero():
    from bot.cogs.casino_cog import _baccarat_total

    # A counts as 1, 10/J/Q/K as 0, mod 10
    assert _baccarat_total(["A♠", "K♥"]) == 1  # 1 + 0
    assert _baccarat_total(["10♦", "Q♣"]) == 0  # 0 + 0
    assert _baccarat_total(["9♠", "7♥"]) == 6  # 16 mod 10
    assert _baccarat_total(["5♠", "5♥"]) == 0  # 10 mod 10
    assert _baccarat_total(["A♠", "2♥", "3♦"]) == 6  # 1+2+3


def test_crash_point_has_house_edge_and_bounds():
    from bot.cogs.casino_cog import CRASH_HOUSE_EDGE, _crash_point

    pts = [_crash_point() for _ in range(20000)]
    assert all(1.0 <= p <= 25.0 for p in pts)
    # A flat 1.0x always-cash-out strategy returns exactly the bet, but any real
    # target >1 yields E[payout] = (1 - edge). Empirically, the mean of
    # min(1, target) style payout for target slightly above 1 must be < 1.
    # Check the survival law: fraction reaching >=2.0x ~ (1-edge)/2.
    frac_2x = sum(1 for p in pts if p >= 2.0) / len(pts)
    expected = (1 - CRASH_HOUSE_EDGE) / 2.0
    assert abs(frac_2x - expected) < 0.02, (frac_2x, expected)


def test_mines_multiplier_monotonic_and_edged():
    from bot.cogs.casino_cog import CRASH_HOUSE_EDGE, CasinoCog, MinesView

    # Build a MinesView without touching Discord internals.
    cog = CasinoCog.__new__(CasinoCog)
    v = MinesView.__new__(MinesView)
    v.SIZE = 5
    v.bet = 100
    v.mines = 3

    # The first reveal is FREE: mines are placed only after the first click and
    # skip the clicked tile (`pick`), so there cannot be a mine there. The
    # multiplier for it must therefore stay 1.0; otherwise it is a risk-free win.
    #
    # This test used to assert the opposite: it required (1-edge) * 25/22 already
    # for the first tile, i.e. exactly that exploit. With 8 mines the multiplier
    # came out at 1.41 and a player could bet 1,000, click once and cash out
    # 1,411, repeatedly.
    for k in (0, 1):
        v.safe_count = k
        assert v._multiplier() == 1.0

    # From the second tile on, risk starts and the multiplier grows.
    prev = 1.0
    for k in range(2, 10):
        v.safe_count = k
        m = v._multiplier()
        assert m > prev
        prev = m

    # House edge: after the first risky reveal the fair multiplier is 24/21
    # (21 of the 24 unknown tiles are safe); ours must be (1-edge) times that.
    v.safe_count = 2
    fair = 24 / 21
    assert abs(v._multiplier() - (1 - CRASH_HOUSE_EDGE) * fair) < 1e-9


def test_slots_rtp_is_below_one():
    """Sanity: slots must be a net sink over many spins (house edge > 0)."""
    from bot.cogs.gambling_cog import NUM_LINES, evaluate_grid, spin_slots

    bet_per_line = 1
    spins = 40000
    total_bet = 0
    total_win = 0
    for _ in range(spins):
        grid = spin_slots()
        win, _ = evaluate_grid(grid, bet_per_line)
        total_bet += bet_per_line * NUM_LINES
        total_win += win
    rtp = total_win / total_bet
    # Expect a healthy-but-not-crazy RTP (~0.92) and always < 1 (house wins long-run).
    assert 0.8 < rtp < 1.0, rtp


# --------------------------------------------------------------------------- #
# Multi-user fake pool for transfer / daily / leaderboard paging
# --------------------------------------------------------------------------- #


class _MultiConn:
    """Fake asyncpg connection backed by a {user_id: row} dict, implementing the
    handful of SQL shapes used by transfer_points / claim_daily / leaderboard."""

    def __init__(self, store: dict):
        self.store = store

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                return False

        return _Tx()

    def _row(self, uid):
        return self.store.setdefault(
            uid,
            {
                "user_id": uid,
                "xp": 0,
                "points": 0,
                "level": 1,
                "messages": 0,
                "reactions_received": 0,
                "daily_last_claim": None,
                "daily_streak": 0,
            },
        )

    async def execute(self, sql: str, *args):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO xp_stats(user_id"):
            self._row(args[0])
        elif "points = points - $2" in s:
            self._row(args[0])["points"] -= args[1]
        elif "points = points + $2" in s and "daily_last_claim = now()" not in s:
            self._row(args[0])["points"] += args[1]
        elif "daily_last_claim = now()" in s:
            r = self._row(args[0])
            r["points"] += args[1]
            r["daily_streak"] = args[2]
            r["daily_last_claim"] = self.store["__now__"]
        elif s.startswith("INSERT INTO xp_events"):
            pass

    async def fetch(self, sql: str, *args):
        s = " ".join(sql.split())
        if "FOR UPDATE" in s and "ANY($1" in s:
            return [{"user_id": u} for u in args[0]]
        if s.startswith("SELECT user_id, xp, points"):
            by = "xp"
            for col in ("points", "messages", "reactions_received", "xp"):
                if f"ORDER BY {col}" in s:
                    by = col
                    break
            limit, offset = args[0], args[1]
            rows = sorted(
                (r for r in self.store.values() if isinstance(r, dict) and "user_id" in r),
                key=lambda r: (-r[by], r["user_id"]),
            )
            return [dict(r) for r in rows[offset : offset + limit]]
        return []

    async def fetchrow(self, sql: str, *args):
        s = " ".join(sql.split())
        if "FOR UPDATE" in s:
            return dict(self._row(args[0]))
        if s.startswith("SELECT points FROM xp_stats"):
            return {"points": self._row(args[0])["points"]}
        return dict(self._row(args[0]))

    async def fetchval(self, sql: str, *args):
        s = " ".join(sql.split())
        if "now()" in s and "SELECT now()" in s:
            return self.store["__now__"]
        if s.startswith("SELECT COUNT(*)"):
            return sum(1 for k in self.store if isinstance(k, int))
        if s.startswith("SELECT points FROM xp_stats"):
            return self._row(args[0])["points"]
        return None


class _MultiPool:
    def __init__(self):
        from datetime import datetime

        self.store: dict = {"__now__": datetime(2026, 1, 1, tzinfo=UTC)}

    def acquire(self):
        conn = _MultiConn(self.store)

        class _Acq:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                return False

        return _Acq()


def test_transfer_points_moves_balance():
    pool = _MultiPool()
    pool.store[1] = {
        "user_id": 1,
        "points": 500,
        "xp": 0,
        "level": 1,
        "messages": 0,
        "reactions_received": 0,
        "daily_last_claim": None,
        "daily_streak": 0,
    }
    pool.store[2] = {
        "user_id": 2,
        "points": 0,
        "xp": 0,
        "level": 1,
        "messages": 0,
        "reactions_received": 0,
        "daily_last_claim": None,
        "daily_streak": 0,
    }

    async def run():
        res = await EconomyQueries.transfer_points(pool, 1, 2, 200, meta="t")
        return res

    res = asyncio.run(run())
    assert res["from"] == 300
    assert res["to"] == 200


def test_transfer_points_rejects_insufficient_and_self():
    pool = _MultiPool()
    pool.store[1] = {
        "user_id": 1,
        "points": 50,
        "xp": 0,
        "level": 1,
        "messages": 0,
        "reactions_received": 0,
        "daily_last_claim": None,
        "daily_streak": 0,
    }

    async def run():
        with pytest.raises(ValueError):
            await EconomyQueries.transfer_points(pool, 1, 2, 100, meta="t")  # insufficient
        with pytest.raises(ValueError):
            await EconomyQueries.transfer_points(pool, 1, 1, 10, meta="t")  # self
        with pytest.raises(ValueError):
            await EconomyQueries.transfer_points(pool, 1, 2, 0, meta="t")  # non-positive

    asyncio.run(run())
    # balance unchanged after all the rejected transfers
    assert pool.store[1]["points"] == 50


def test_claim_daily_grants_then_blocks_until_cooldown():
    from datetime import timedelta

    pool = _MultiPool()

    async def run():
        first = await EconomyQueries.claim_daily(pool, 7, base_reward=100, streak_bonus=25)
        # immediate second attempt is blocked
        second = await EconomyQueries.claim_daily(pool, 7, base_reward=100, streak_bonus=25)
        # advance time past the 24h cooldown -> claimable again, streak grows
        pool.store["__now__"] += timedelta(hours=25)
        third = await EconomyQueries.claim_daily(pool, 7, base_reward=100, streak_bonus=25)
        return first, second, third

    first, second, third = asyncio.run(run())
    assert first["claimed"] is True
    assert first["reward"] == 100  # streak 1 -> no bonus
    assert first["streak"] == 1
    assert second["claimed"] is False
    assert second["retry_after"] > 0
    assert third["claimed"] is True
    assert third["streak"] == 2
    assert third["reward"] == 125  # streak 2 -> +1 bonus day * 25


def test_leaderboard_paging_offset():
    pool = _MultiPool()
    # seed 25 users with descending points
    for i in range(1, 26):
        pool.store[i] = {
            "user_id": i,
            "points": i * 10,
            "xp": i,
            "level": 1,
            "messages": 0,
            "reactions_received": 0,
            "daily_last_claim": None,
            "daily_streak": 0,
        }

    async def run():
        total = await EconomyQueries.count_users(pool)
        page0 = await EconomyQueries.leaderboard(pool, by="points", limit=10, offset=0)
        page1 = await EconomyQueries.leaderboard(pool, by="points", limit=10, offset=10)
        return total, page0, page1

    total, page0, page1 = asyncio.run(run())
    assert total == 25
    assert len(page0) == 10
    # highest points first (user 25 -> 250)
    assert page0[0]["user_id"] == 25
    assert page0[0]["points"] == 250
    # second page continues without overlap
    assert page1[0]["user_id"] == 15


# --------------------------------------------------------------------------- #
# Cooldown store eviction (memory leak fix): _sweep_stale + _maybe_sweep_cooldowns
# --------------------------------------------------------------------------- #


def test_sweep_stale_removes_only_expired_entries():
    from bot.cogs.economy_cog import _sweep_stale

    now = 1000.0
    store = {
        1: now - 30.0,  # expired (>= 15s cooldown) -> evicted
        2: now - 15.0,  # exactly at cooldown -> evicted (would grant anyway)
        3: now - 5.0,  # still cooling down -> kept
        4: now,  # fresh -> kept
    }
    removed = _sweep_stale(store, 15.0, now)
    assert removed == 2
    assert set(store) == {3, 4}


def test_sweep_stale_empty_store_is_noop():
    from bot.cogs.economy_cog import _sweep_stale

    store: dict = {}
    assert _sweep_stale(store, 15.0, 123.0) == 0
    assert store == {}


def test_sweep_never_changes_cooldown_semantics():
    # An entry evicted by the sweep would have passed the cooldown check anyway,
    # so eviction must never let someone bypass an *active* cooldown.
    from bot.cogs.economy_cog import _cooldown_ok, _sweep_stale

    now = 1000.0
    store = {42: now - 10.0}  # active cooldown (15s window)
    _sweep_stale(store, 15.0, now)
    assert 42 in store  # not evicted
    assert _cooldown_ok(store, 42, 15.0, now) is False  # still blocked


def _bare_economy_cog():
    """EconomyCog instance without a Discord bot (state attrs only)."""
    from bot.cogs.economy_cog import EconomyCog

    cog = EconomyCog.__new__(EconomyCog)
    cog.cooldown = 15
    cog.reaction_cooldown = 60
    cog._last_msg_ts = {}
    cog._last_rx_ts = {}
    cog._sweep_every = 5
    cog._sweep_counter = 0
    return cog


def test_maybe_sweep_cooldowns_evicts_after_n_checks(monkeypatch):
    import time as _time

    cog = _bare_economy_cog()
    base = 1_000_000.0
    # Seed entries far in the past (way beyond both cooldown windows).
    cog._last_msg_ts = dict.fromkeys(range(10), base - 1000.0)
    cog._last_rx_ts = {(i, i + 1): base - 1000.0 for i in range(10)}

    monkeypatch.setattr(_time, "time", lambda: base)

    # First N-1 checks: counter builds up, no sweep yet.
    for uid in range(4):
        cog._can_award_message(100 + uid)
    assert len(cog._last_msg_ts) == 10 + 4

    # N-th check triggers the sweep: all stale seeds evicted from both stores.
    cog._can_award_message(999)
    stale_left = [k for k, ts in cog._last_msg_ts.items() if base - ts >= cog.cooldown]
    assert stale_left == []  # nothing past its cooldown survives
    assert cog._last_rx_ts == {}  # reaction store swept too
    assert cog._sweep_counter == 0  # counter reset for the next cycle
