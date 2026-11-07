"""
Model choice by spent budget, and the message shown at the personal limit.

Prices for a typical chat (1,800 input + 350 output tokens), measured from
`MODEL_PRICING_USD_PER_MTOK`:

    gpt-oss-120b    0.048 ct/call  ->  25,000 calls for $12
    gpt-oss-20b     0.024 ct/call  ->  50,000 calls for $12

At ~120 chats a month nobody gets near the threshold; it is a safeguard in case
the bot catches on, not a saving for today.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import pick_chat_model

PREMIUM = "premium-model"
ECONOMY = "levny-model"


@pytest.mark.parametrize(
    "fraction,expected_key",
    [(0.0, "gpt-oss-120b"), (0.7, "gpt-oss-20b"), (1.0, "gpt-oss-20b")],
)
def test_legacy_chat_defaults_use_live_premium_and_economy_models(fraction, expected_key):
    assert pick_chat_model(fraction) == expected_key


def _pick(frac):
    return pick_chat_model(frac, premium=PREMIUM, economy=ECONOMY, threshold=0.7)


@pytest.mark.parametrize("frac", [0.0, 0.1, 0.5, 0.699])
def test_pod_prahem_jede_lepsi_model(frac):
    assert _pick(frac) == PREMIUM


@pytest.mark.parametrize("frac", [0.7, 0.71, 0.95, 1.0, 3.0])
def test_nad_prahem_se_prepne_na_levnejsi(frac):
    assert _pick(frac) == ECONOMY


@pytest.mark.parametrize("frac", [-1, float("nan"), None, "nesmysl"])
def test_nesmyslna_hodnota_voli_opatrne(frac):
    """For a budget, the safer mistake is the cautious one, i.e. the cheaper model."""
    assert _pick(frac) == ECONOMY


# --------------------------------------------------------------------------- #
# Message when the personal limit is exhausted
# --------------------------------------------------------------------------- #


class _FakeService:
    user_limits = {"per_hour": 10, "per_day": 50, "per_week": 200}

    def __init__(self, sekundy):
        self._s = sekundy

    def seconds_until_slot_free(self, _uid):
        return self._s


@pytest.mark.parametrize(
    "sekundy,ocekavano",
    [(45, "za chvilku"), (600, "za 10 min"), (7200, "za 2 h"), (0, "za chvíli")],
)
def test_hlaska_rika_konkretni_cas(sekundy, ocekavano):
    """A bare "Try again later" is useless: people cannot tell if it means a minute or a day."""
    from bot.cogs.ai import _limit_message

    text = _limit_message(_FakeService(sekundy), "1")
    assert ocekavano in text


def test_hlaska_je_dvojjazycna():
    from bot.cogs.ai import _limit_message

    text = _limit_message(_FakeService(600), "1")
    assert "Vyčerpal jsi" in text
    assert "quota" in text


def test_hlaska_nespadne_kdyz_sluzba_zlobi():
    """The limit message itself must not raise; otherwise the user would get nothing."""
    from bot.cogs.ai import _limit_message

    class Rozbita:
        def seconds_until_slot_free(self, _):
            raise RuntimeError("nope")

    assert "Vyčerpal jsi" in _limit_message(Rozbita(), "1")
