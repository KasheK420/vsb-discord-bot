"""Regression tests for two casino exploits.

1. **Roulette - bets during the animation.** `RouletteView._spin` deducts points,
   waits `asyncio.sleep(1.2)` for the animation and only then evaluates the bets.
   The button router had no lock, so during those 1.2 s you could add bets for free.
2. **Higher/Lower - fixed multiplier and free cashout.** It multiplied by a fixed
   1.2x regardless of the face-up card (step EV +11 % on an ace) and a cashout
   without a guess returned the whole bet, so "look at the card and change your
   mind" was free.

Both tests are written to FAIL on the original code.

Run from the repo root:
    .venv/Scripts/python.exe -m pytest tests/test_casino_fixes.py -v
"""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs import casino_cog as cc
from bot.cogs.casino_cog import (
    CRASH_HOUSE_EDGE,
    RANKS,
    CasinoCog,
    HigherLowerView,
    RouletteView,
)

# --------------------------------------------------------------------------- #
# Fake Discord Interaction + fake economy
# --------------------------------------------------------------------------- #


class _FakeResponse:
    def __init__(self):
        self._done = False
        self.messages: list[str] = []

    def is_done(self) -> bool:
        return self._done

    async def edit_message(self, **kwargs):
        self._done = True

    async def send_message(self, content=None, **kwargs):
        self._done = True
        self.messages.append(content or "")


class _FakeFollowup:
    def __init__(self, sink: list[str]):
        self._sink = sink

    async def send(self, content=None, **kwargs):
        self._sink.append(content or "")


class FakeInteraction:
    """The minimum that `_SafeView._safe_edit` / `_safe_send` need."""

    def __init__(self, user_id: int):
        self.user = SimpleNamespace(id=user_id)
        self.response = _FakeResponse()
        self.followup = _FakeFollowup(self.response.messages)

    @property
    def ephemeral_messages(self) -> list[str]:
        return self.response.messages

    async def edit_original_response(self, **kwargs):
        return None


class FakeEconomy:
    """Stand-in for `EconomyQueries` - only sums up what was deducted and paid out."""

    def __init__(self, balance: int = 1_000_000):
        self.balance = balance
        self.spent = 0
        self.awarded = 0

    async def spend_points(self, pool, user_id, amount, meta=""):
        assert amount <= self.balance, "test si nemá vymýšlet nekrytou sázku"
        self.balance -= amount
        self.spent += amount

    async def award_points(self, pool, user_id, amount, meta=""):
        self.balance += amount
        self.awarded += amount


@pytest.fixture()
def economy(monkeypatch):
    eco = FakeEconomy()
    monkeypatch.setattr(cc, "EconomyQueries", eco)

    async def _points(_user_id):
        return eco.balance

    monkeypatch.setattr(cc, "_get_points", _points)
    return eco


# --------------------------------------------------------------------------- #
# 1) Roulette: a bet added after the spin must not pay out
# --------------------------------------------------------------------------- #


def _roulette_view(unit: int = 10) -> RouletteView:
    cog = CasinoCog.__new__(CasinoCog)
    cog.max_bet = 10_000
    return RouletteView(cog, user_id=42, balance=1_000_000, unit_bet=unit)


def test_roulette_bet_during_spin_animation_is_not_paid(economy, monkeypatch):
    """Clicking a winning bet during the animation must not pay out.

    Exploit scenario: a Straight bet on 7 is added only once the points are
    already deducted and the wheel "is spinning". 7 comes up -> the old code paid
    10×36 = 360 points for a bet it never deducted.
    """
    view = _roulette_view(unit=10)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 7)  # 7 = red, odd

    itx = FakeInteraction(42)
    asyncio.run(view.interaction_check_and_route(itx, "ru_red"))  # legitimate bet of 10

    injected = FakeInteraction(42)

    async def _click_during_animation(_delay):
        # This is exactly the exploit: a click in the window between deduction and evaluation.
        await view.interaction_check_and_route(injected, "ru_red")
        view_select = next(c for c in view.children if hasattr(c, "options"))
        view_select._values = ["7"]  # what would arrive from Discord
        await view_select.callback(injected)

    monkeypatch.setattr(cc.asyncio, "sleep", _click_during_animation)

    asyncio.run(view._spin(itx))

    # Only the legitimate ten was deducted.
    assert economy.spent == 10
    # 7 (red) came up -> only Red 2×10 pays. The Straight 7 added during the
    # animation MUST NOT pay out (the old code would add 360).
    assert economy.awarded == 20, f"vyplaceno {economy.awarded}, čekáno 20"

    # The evaluated set of bets must match what was deducted.
    staked = sum(int(b["amt"]) for b in view.locked_bets)
    assert staked == economy.spent

    # And the player got a clear message that betting is closed.
    assert any("uzavřen" in m for m in injected.ephemeral_messages)


def test_roulette_router_rejects_bets_after_spin(economy, monkeypatch):
    """No new bet may get through once the spin has finished."""
    view = _roulette_view(unit=10)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 0)  # zero = everything loses

    itx = FakeInteraction(42)
    asyncio.run(view.interaction_check_and_route(itx, "ru_red"))
    asyncio.run(view._spin(itx))
    assert view.spun is True

    before = list(view.bets)
    late = FakeInteraction(42)
    asyncio.run(view.interaction_check_and_route(late, "ru_black"))
    assert view.bets == before, "sázka prošla po dotočení kola"
    assert economy.awarded == 0


def test_roulette_normal_round_still_works(economy, monkeypatch):
    """Check that the lock did not break normal play."""
    view = _roulette_view(unit=25)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 17)  # 17 = black, odd

    itx = FakeInteraction(42)
    for cid in ("ru_black", "ru_odd", "ru_dz2"):  # 17 is in the 2nd dozen (13-24)
        asyncio.run(view.interaction_check_and_route(itx, cid))
    asyncio.run(view._spin(itx))

    assert economy.spent == 75
    assert economy.awarded == 25 * 2 + 25 * 2 + 25 * 3  # black + odd + dozen2


# --------------------------------------------------------------------------- #
# 2) Higher/Lower: single-step EV must not be positive for any card
# --------------------------------------------------------------------------- #


def _hol_view(bet: int = 100) -> HigherLowerView:
    cog = CasinoCog.__new__(CasinoCog)
    return HigherLowerView(cog, user_id=42, bet=bet)


def _step_multiplier(view: HigherLowerView, higher: bool) -> float:
    """Multiplier for a correct guess - with a fallback to the original behavior.

    The old `_resolve` multiplied by a hard-coded 1.2x regardless of the card. The
    fallback exists so that on the old code the test fails on the actual EV
    assertion, not on an AttributeError.
    """
    fn = getattr(view, "_step_mult", None)
    if fn is None:
        return 1.2
    return fn(higher)


@pytest.mark.parametrize("rank", RANKS)
def test_hol_step_ev_never_positive(rank):
    """EV of one guess = P(win) × multiplier must be ≤ 1 for every card.

    Old code: an ace has P(higher) ≈ 0.92, times a fixed 1.2 -> EV 1.10. Anyone
    guessing only on aces and kings had +10 % per step against the casino.
    """
    view = _hol_view()
    view.current = f"{rank}♠"

    for higher in (True, False):
        p = view._win_prob(higher) if hasattr(view, "_win_prob") else _legacy_prob(view, higher)
        ev = p * _step_multiplier(view, higher)
        assert ev <= 1.0 + 1e-9, f"karta {rank}, higher={higher}: EV {ev:.4f} > 1"
        if p > 0:
            # The casino margin must be exactly the declared one, not accidental.
            assert abs(ev - (1.0 - CRASH_HOUSE_EDGE)) < 1e-9, (rank, higher, ev)


def _legacy_prob(view: HigherLowerView, higher: bool) -> float:
    """Reference probability calculation - independent of the view's implementation."""
    cur = view._rank_val(view.current)
    good = sum(
        1 for c in view.deck if (view._rank_val(c) > cur if higher else view._rank_val(c) < cur)
    )
    return good / len(view.deck)


@pytest.mark.parametrize("rank", RANKS)
def test_hol_win_prob_matches_actual_remaining_deck(rank):
    """Probability is computed from the cards actually remaining, not from one deck."""
    view = _hol_view()
    view.current = f"{rank}♠"
    assert len(view.deck) == 52 * HigherLowerView.DECKS
    for higher in (True, False):
        assert abs(view._win_prob(higher) - _legacy_prob(view, higher)) < 1e-12


def test_hol_best_strategy_has_no_positive_ev():
    """Not even "play only where it pays off" may have positive EV."""
    for rank in RANKS:
        view = _hol_view()
        view.current = f"{rank}♠"
        best = max(
            view._win_prob(True) * _step_multiplier(view, True),
            view._win_prob(False) * _step_multiplier(view, False),
        )
        assert best <= 1.0 + 1e-9, f"karta {rank}: nejlepší tip má EV {best:.4f}"


# --------------------------------------------------------------------------- #
# 3) Higher/Lower: cashout without a single guess
# --------------------------------------------------------------------------- #


def test_hol_cashout_without_guess_pays_no_more_than_bet(economy):
    """Looking at the first card must not be refundable for free."""
    view = _hol_view(bet=1000)
    view.new_round()
    assert view.guesses == 0

    itx = FakeInteraction(42)
    asyncio.run(view.cashout(itx))

    assert economy.awarded <= view.bet, "cashout bez tipu vrátil víc než sázku"
    assert economy.awarded == 0, "cashout bez tipu se má rovnou odmítnout"
    assert view.ended is False, "hra má pokračovat, ne skončit vratkou"
    assert any("tipni" in m for m in itx.ephemeral_messages)


def test_hol_cashout_after_guess_works(economy, monkeypatch):
    """After a real guess the cashout works normally and pays a fair multiplier."""
    view = _hol_view(bet=1000)
    # Deterministic: a two is face up, the next card is a king -> "higher" wins.
    view.deck = [f"{r}♠" for r in RANKS]  # A..K, pop() takes K
    view.current = "2♥"
    expected_step = view._step_mult(True)

    itx = FakeInteraction(42)
    asyncio.run(view._resolve(itx, higher=True))
    assert view.guesses == 1
    assert view.ended is False
    assert abs(view.mult - expected_step) < 1e-9

    asyncio.run(view.cashout(FakeInteraction(42)))
    assert economy.awarded == int(1000 * expected_step)
    assert view.ended is True


# --------------------------------------------------------------------------- #
# 3) RPS / lottery robustness
# --------------------------------------------------------------------------- #


def test_rps_failure_after_payout_cannot_be_retried_for_a_second_payout(economy, monkeypatch):
    """If something raises after the payout, a second click must not pay again."""
    view = cc.RPSView(CasinoCog.__new__(CasinoCog), user_id=42, bet=10)
    monkeypatch.setattr(cc.secrets, "choice", lambda _c: "scissors")  # rock beats scissors

    async def _no_sleep(_d):
        return None

    monkeypatch.setattr(cc.asyncio, "sleep", _no_sleep)

    calls = {"n": 0}
    original = economy.award_points

    async def _award_then_boom(pool, user_id, amount, meta=""):
        await original(pool, user_id, amount, meta)
        calls["n"] += 1
        raise RuntimeError("db hiccup after payout")

    monkeypatch.setattr(economy, "award_points", _award_then_boom)

    with pytest.raises(RuntimeError):
        asyncio.run(view._resolve(FakeInteraction(42), "rock"))
    asyncio.run(view._resolve(FakeInteraction(42), "rock"))  # the retry click

    assert calls["n"] == 1


def test_lottery_draw_survives_a_failed_payout_and_keeps_the_round(economy, monkeypatch):
    cog = CasinoCog.__new__(CasinoCog)
    cog.lottery_pool = 100
    cog.lottery_tickets = {1: 3, 2: 1}
    cog.lottery_interval_minutes = 1
    cog.lottery_announce_channel_id = 0
    cog.channel_id = 0

    attempts = {"n": 0}

    async def _boom(*a, **k):
        attempts["n"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(economy, "award_points", _boom)

    asyncio.run(CasinoCog.draw_lottery.coro(cog))

    assert attempts["n"] == 1  # the draw really ran and the payout was attempted
    assert cog.lottery_pool == 100
    assert cog.lottery_tickets == {1: 3, 2: 1}
