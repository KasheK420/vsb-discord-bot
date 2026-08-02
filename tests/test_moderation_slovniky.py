"""
Moderační slovníky musí chytat to, co chytat mají — a nic navíc.

Nalezeno 2026-08-02: cenzurní hvězdičky ve slovnících byly psané, jako by `*`
znamenala „libovolný znak" (jako v shellu). V regexu ale `k*` znamená „nula
a víc k", takže `\bk*rva\b`:

  * NECHYTALO `kurva` — tedy přesně to slovo, kvůli kterému pravidlo vzniklo,
  * CHYTALO `rva`, a `\bbur*k\b` chytalo **`buk`**, což je strom.

Obojí je špatně a každé jinak: první znamená, že moderace nefunguje, druhé že
nevinná česká věta spálí jedno z 500 denních AI volání (kandidát jde vždy na
AI posouzení).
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
    """Nezkompilovatelný vzor by shodil start moderace."""
    for v in _vzory():
        re.compile(v)


@pytest.mark.parametrize("slovo", ["kurva", "chuj"])
def test_zamyslene_slovo_se_chyti(slovo):
    """Regrese: tohle je přesně to, co cenzurní hvězdička rozbila."""
    assert _matchuje(slovo), f"{slovo!r} neprojde žádným vzorem — moderace ho nevidí"


@pytest.mark.parametrize(
    "text",
    [
        "buk",  # strom, chytal \bbur*k\b
        "Byl to buk nebo dub?",
        "rva",  # zbytek po \bk*rva\b
        "cj",  # zbytek po \bch*j\b
        "Zítra máme zkoušku z matematiky",
        "Kde najdu rozvrh na FEI?",
    ],
)
def test_nevinny_text_neni_kandidat(text):
    """Falešný poplach není jen kosmetika — každý spálí jedno AI volání z 500."""
    assert not _matchuje(text), f"{text!r} chytá {_matchuje(text)}"


def test_zadna_cenzurni_hvezdicka_nezustala():
    """Hlídá, aby se stejný vzorec nevrátil při přidávání dalších slov.

    Hvězdička hned po písmenu je skoro jistě míněná jako cenzura, ne jako
    regexový kvantifikátor — v tom druhém významu by znamenala „předchozí
    písmeno nula a vícekrát", což u nadávky nedává smysl.
    """
    podezrele = [v for v in _vzory() if re.search(r"(?<![\]\)\W])[^\W\d_]\*", v)]
    assert not podezrele, (
        "vzory s cenzurní hvězdičkou po písmenu: "
        f"{podezrele} — mysli na to, že v regexu `k*` je „nula a víc k“, "
        "ne „libovolný znak“. Použij `.` nebo konkrétní třídu."
    )
