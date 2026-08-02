"""Regresní testy na dva exploity v kasinu.

1. **Ruleta — sázky během animace.** `RouletteView._spin` strhne body, počká
   `asyncio.sleep(1.2)` kvůli animaci a teprve pak vyhodnotí sázky. Router
   tlačítek neměl žádný zámek, takže během té 1,2 s šlo přisázet zadarmo.
2. **Higher/Lower — pevný násobitel a cashout zdarma.** Násobil se pevných
   1,2× bez ohledu na ležící kartu (EV kroku +11 % u esa) a cashout bez tipu
   vracel celou sázku, takže „koukni na kartu a rozmysli se" bylo zdarma.

Oba testy jsou psané tak, aby na původním kódu SELHALY.

Spuštění z kořene repa:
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

from bot.cogs import casino_cog as cc  # noqa: E402
from bot.cogs.casino_cog import (  # noqa: E402
    CRASH_HOUSE_EDGE,
    RANKS,
    CasinoCog,
    HigherLowerView,
    RouletteView,
)

# --------------------------------------------------------------------------- #
# Falešný Discord Interaction + falešná ekonomika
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
    """Minimum, které `_SafeView._safe_edit` / `_safe_send` potřebují."""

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
    """Náhrada za `EconomyQueries` — jen sčítá, kolik se strhlo a vyplatilo."""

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
# 1) Ruleta: sázka přidaná po roztočení se nesmí vyplatit
# --------------------------------------------------------------------------- #


def _roulette_view(unit: int = 10) -> RouletteView:
    cog = CasinoCog.__new__(CasinoCog)
    cog.max_bet = 10_000
    return RouletteView(cog, user_id=42, balance=1_000_000, unit_bet=unit)


def test_roulette_bet_during_spin_animation_is_not_paid(economy, monkeypatch):
    """Klik na vítěznou sázku během animace se nesmí vyplatit.

    Scénář exploitu: sázka Straight na 7 se přidá až v okamžiku, kdy už jsou
    body strženy a kolo „se točí". Padne 7 → starý kód vyplatil 10×36 = 360
    bodů za sázku, kterou nikdy nestrhl.
    """
    view = _roulette_view(unit=10)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 7)  # 7 = červená, lichá

    itx = FakeInteraction(42)
    asyncio.run(view.interaction_check_and_route(itx, "ru_red"))  # legitimní sázka 10

    injected = FakeInteraction(42)

    async def _click_during_animation(_delay):
        # Tohle je přesně ten exploit: klik v okně mezi stržením a vyhodnocením.
        await view.interaction_check_and_route(injected, "ru_red")
        view_select = next(c for c in view.children if hasattr(c, "options"))
        view_select._values = ["7"]  # co by dorazilo z Discordu
        await view_select.callback(injected)

    monkeypatch.setattr(cc.asyncio, "sleep", _click_during_animation)

    asyncio.run(view._spin(itx))

    # Strhla se jen legitimní desítka.
    assert economy.spent == 10
    # Padla 7 (červená) → vyplácí se jen Red 2×10. Straight 7 přidaný během
    # animace se vyplatit NESMÍ (starý kód by přidal 360).
    assert economy.awarded == 20, f"vyplaceno {economy.awarded}, čekáno 20"

    # Vyhodnocená množina sázek musí sedět na to, co se strhlo.
    staked = sum(int(b["amt"]) for b in view.locked_bets)
    assert staked == economy.spent

    # A hráč dostal jasnou hlášku, že je zavřeno.
    assert any("uzavřen" in m for m in injected.ephemeral_messages)


def test_roulette_router_rejects_bets_after_spin(economy, monkeypatch):
    """Po dotočení už nesmí projít žádná nová sázka."""
    view = _roulette_view(unit=10)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 0)  # nula = vše prohrává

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
    """Kontrola, že zámek nerozbil běžnou hru."""
    view = _roulette_view(unit=25)
    monkeypatch.setattr(cc.secrets, "randbelow", lambda _n: 17)  # 17 = černá, lichá

    itx = FakeInteraction(42)
    for cid in ("ru_black", "ru_odd", "ru_dz2"):  # 17 je v 2. tuctu (13–24)
        asyncio.run(view.interaction_check_and_route(itx, cid))
    asyncio.run(view._spin(itx))

    assert economy.spent == 75
    assert economy.awarded == 25 * 2 + 25 * 2 + 25 * 3  # black + odd + dozen2


# --------------------------------------------------------------------------- #
# 2) Higher/Lower: EV jednoho kroku nesmí být kladné pro žádnou kartu
# --------------------------------------------------------------------------- #


def _hol_view(bet: int = 100) -> HigherLowerView:
    cog = CasinoCog.__new__(CasinoCog)
    return HigherLowerView(cog, user_id=42, bet=bet)


def _step_multiplier(view: HigherLowerView, higher: bool) -> float:
    """Násobitel za správný tip — s fallbackem na chování původního kódu.

    Starý `_resolve` násobil natvrdo 1,2× bez ohledu na kartu. Fallback tu je
    proto, aby test na starém kódu selhal na skutečném tvrzení o EV, ne na
    AttributeError.
    """
    fn = getattr(view, "_step_mult", None)
    if fn is None:
        return 1.2
    return fn(higher)


@pytest.mark.parametrize("rank", RANKS)
def test_hol_step_ev_never_positive(rank):
    """EV jednoho tipu = P(výhra) × násobitel musí být ≤ 1 pro každou kartu.

    Starý kód: eso má P(higher) ≈ 0,92, krát pevných 1,2 → EV 1,10. Kdo tipoval
    jen na esech a králích, měl proti kasinu +10 % na krok.
    """
    view = _hol_view()
    view.current = f"{rank}♠"

    for higher in (True, False):
        p = view._win_prob(higher) if hasattr(view, "_win_prob") else _legacy_prob(view, higher)
        ev = p * _step_multiplier(view, higher)
        assert ev <= 1.0 + 1e-9, f"karta {rank}, higher={higher}: EV {ev:.4f} > 1"
        if p > 0:
            # Marže kasina má být přesně ta deklarovaná, ne náhodná.
            assert abs(ev - (1.0 - CRASH_HOUSE_EDGE)) < 1e-9, (rank, higher, ev)


def _legacy_prob(view: HigherLowerView, higher: bool) -> float:
    """Referenční výpočet šance — nezávislý na implementaci ve view."""
    cur = view._rank_val(view.current)
    good = sum(
        1 for c in view.deck if (view._rank_val(c) > cur if higher else view._rank_val(c) < cur)
    )
    return good / len(view.deck)


@pytest.mark.parametrize("rank", RANKS)
def test_hol_win_prob_matches_actual_remaining_deck(rank):
    """Šance se počítá ze skutečně zbývajících karet, ne z jednoho balíčku."""
    view = _hol_view()
    view.current = f"{rank}♠"
    assert len(view.deck) == 52 * HigherLowerView.DECKS
    for higher in (True, False):
        assert abs(view._win_prob(higher) - _legacy_prob(view, higher)) < 1e-12


def test_hol_best_strategy_has_no_positive_ev():
    """Ani „hraj jen tam, kde je to výhodné" nesmí být kladné EV."""
    for rank in RANKS:
        view = _hol_view()
        view.current = f"{rank}♠"
        best = max(
            view._win_prob(True) * _step_multiplier(view, True),
            view._win_prob(False) * _step_multiplier(view, False),
        )
        assert best <= 1.0 + 1e-9, f"karta {rank}: nejlepší tip má EV {best:.4f}"


# --------------------------------------------------------------------------- #
# 3) Higher/Lower: cashout bez jediného tipu
# --------------------------------------------------------------------------- #


def test_hol_cashout_without_guess_pays_no_more_than_bet(economy):
    """Prohlídka první karty nesmí být zadarmo vratná."""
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
    """Po skutečném tipu cashout normálně funguje a platí férový násobitel."""
    view = _hol_view(bet=1000)
    # Deterministicky: leží dvojka, další karta je král → „higher" vyjde.
    view.deck = [f"{r}♠" for r in RANKS]  # A..K, pop() bere K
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
