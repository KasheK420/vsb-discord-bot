"""
Volba modelu podle vyčerpaného rozpočtu a hláška při osobním limitu.

Ceny na typický chat (1 800 vstupních + 350 výstupních tokenů), změřeno
z `MODEL_PRICING_USD_PER_MTOK`:

    gpt-oss-120b    0,048 ct/volání  ->  25 000 volání za $12
    gpt-oss-20b     0,024 ct/volání  ->  50 000 volání za $12

Při provozu ~120 chatů měsíčně se k prahu nikdo nepřiblíží — je to pojistka
pro případ, že se bot chytne, ne úspora pro dnešek.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import pick_chat_model  # noqa: E402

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
    """U rozpočtu je bezpečnější chyba ta opatrná — tedy levnější model."""
    assert _pick(frac) == ECONOMY


# --------------------------------------------------------------------------- #
# Hláška při vyčerpaném osobním limitu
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
    """„Try again later" je k ničemu — člověk neví, jestli za minutu nebo za den."""
    from bot.cogs.ai import _limit_message

    text = _limit_message(_FakeService(sekundy), "1")
    assert ocekavano in text


def test_hlaska_je_dvojjazycna():
    from bot.cogs.ai import _limit_message

    text = _limit_message(_FakeService(600), "1")
    assert "Vyčerpal jsi" in text
    assert "quota" in text


def test_hlaska_nespadne_kdyz_sluzba_zlobi():
    """Hláška o limitu nesmí sama vyhodit výjimku — to by uživatel nedostal nic."""
    from bot.cogs.ai import _limit_message

    class Rozbita:
        def seconds_until_slot_free(self, _):
            raise RuntimeError("nope")

    assert "Vyčerpal jsi" in _limit_message(Rozbita(), "1")
