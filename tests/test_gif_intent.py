"""
Gate for intent recognition: when it is worth spending an AI call.

Context: users reported that the bot cannot do GIFs. The failure, however,
started at the gate: the KLIPY API itself and the sending worked the whole time
(verified with a live query and "GIF Reply Posted" entries in the log).

The problem was that the gate only let through messages containing **literally
the word "gif"**. Sentences like "pošli něco vtipnýho", "meme prosím" or "hoď sem
nějakou reakci" never reached intent recognition, so the bot replied with text
and the person thought it did not work.

The gate is deliberately broader than a list of exact phrases: letting an extra
message through costs a fraction of a cent (classification runs on the cheapest
model); not letting it through costs the user's impression that the bot is
broken.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.ai import _has_intent_trigger


@pytest.mark.parametrize(
    "veta",
    [
        "pošli gif kočka",
        "hoď gif",
        "gif na pátek",
        "najdi gif s pandou",
        # these did not pass before 2026-08-03, and that was the whole problem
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
    """The gate must not let everything through, or every message would cost an AI call."""
    assert _has_intent_trigger(veta) is False, f"zbytečně projde: {veta!r}"


def test_prazdny_vstup():
    assert _has_intent_trigger("") is False
    assert _has_intent_trigger(None) is False
