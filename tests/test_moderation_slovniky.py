"""
Moderation word lists must catch what they are meant to catch, and nothing more.

Found 2026-08-02: the censoring asterisks in the word lists were written as if `*`
meant "any character" (as in a shell). In a regex, however, `k*` means "zero
or more k", so `\bk*rva\b`:

  * did NOT match `kurva`, i.e. exactly the word the rule was created for,
  * DID match `rva`, and `\bbur*k\b` matched **`buk`**, which is a tree.

Both are wrong, each in a different way: the first means moderation does not work,
the second that an innocent Czech sentence burns one of the 500 daily AI calls (a
candidate always goes to AI review).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG = ROOT / "bot" / "config" / "moderation.json"


def _vzory() -> list[str]:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    return [w for slova in (cfg.get("bad_words") or {}).values() for w in slova]


def _matchuje(text: str) -> list[str]:
    return [v for v in _vzory() if re.search(v, text, re.IGNORECASE)]


def test_vsechny_vzory_jdou_zkompilovat():
    """A pattern that fails to compile would crash moderation startup."""
    for v in _vzory():
        re.compile(v)


@pytest.mark.parametrize("slovo", ["kurva", "chuj"])
def test_zamyslene_slovo_se_chyti(slovo):
    """Regression: this is exactly what the censoring asterisk broke."""
    assert _matchuje(slovo), f"{slovo!r} neprojde žádným vzorem — moderace ho nevidí"


@pytest.mark.parametrize(
    "text",
    [
        "buk",  # a tree, matched by \bbur*k\b
        "Byl to buk nebo dub?",
        "rva",  # leftover of \bk*rva\b
        "cj",  # leftover of \bch*j\b
        "Zítra máme zkoušku z matematiky",
        "Kde najdu rozvrh na FEI?",
    ],
)
def test_nevinny_text_neni_kandidat(text):
    """A false alarm is not just cosmetic: each one burns one AI call out of 500."""
    assert not _matchuje(text), f"{text!r} chytá {_matchuje(text)}"


def test_zadna_cenzurni_hvezdicka_nezustala():
    """Guards against the same pattern coming back when more words are added.

    An asterisk right after a letter is almost certainly meant as censoring, not as
    a regex quantifier: in the latter sense it would mean "the previous letter
    zero or more times", which makes no sense for a swear word.
    """
    podezrele = [v for v in _vzory() if re.search(r"(?<![\]\)\W])[^\W\d_]\*", v)]
    assert not podezrele, (
        "vzory s cenzurní hvězdičkou po písmenu: "
        f"{podezrele} — mysli na to, že v regexu `k*` je „nula a víc k“, "
        "ne „libovolný znak“. Použij `.` nebo konkrétní třídu."
    )
