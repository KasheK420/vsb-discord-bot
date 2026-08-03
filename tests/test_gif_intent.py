"""
Brána pro rozpoznání záměru — kdy má smysl utratit AI volání.

Kontext: uživatelé hlásili, že bot GIFy neumí. Neumí je ale hledat až od
brány — samotné KLIPY API i odesílání fungovaly celou dobu (ověřeno živým
dotazem a záznamy „GIF Reply Posted" v logu).

Problém byl, že brána propouštěla jen zprávy obsahující **doslova slovo
„gif"**. Věty jako „pošli něco vtipnýho", „meme prosím" nebo „hoď sem nějakou
reakci" se k rozpoznání záměru vůbec nedostaly, takže bot odpověděl textem
a člověk si myslel, že to nefunguje.

Brána je schválně širší než seznam přesných frází: propustit zprávu navíc
stojí zlomek centu (klasifikace jede na nejlevnějším modelu), nepropustit ji
stojí uživatelský dojem, že je bot rozbitý.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.ai import _has_intent_trigger  # noqa: E402


@pytest.mark.parametrize(
    "veta",
    [
        "pošli gif kočka",
        "hoď gif",
        "gif na pátek",
        "najdi gif s pandou",
        # tyhle před 2026-08-03 neprošly a byl to celý ten problém
        "dej sem nějakou animaci",
        "máš nějaký vtipný obrázek?",
        "pošli mi něco vtipnýho",
        "meme prosím",
        "nějaký meme na zkoušky",
        "reakce prosím",
        "obrázek kočky",
        "hoď sem nějakou srandovní reakci",
        "send me a funny gif",
        "any reaction image?",
    ],
)
def test_zadost_o_gif_projde(veta):
    assert _has_intent_trigger(veta) is True, f"neprojde branou: {veta!r}"


@pytest.mark.parametrize(
    "veta",
    [
        "kdy máme zkoušku z matiky?",
        "dík moc",
        "ahoj jak se máš",
        "ten deadline je zítra ne?",
        "kdo přijde na pivo",
        "mám hotovo",
    ],
)
def test_bezna_konverzace_neprojde(veta):
    """Brána nesmí propustit všechno — pak by každá zpráva stála AI volání."""
    assert _has_intent_trigger(veta) is False, f"zbytečně projde: {veta!r}"


def test_prazdny_vstup():
    assert _has_intent_trigger("") is False
    assert _has_intent_trigger(None) is False
