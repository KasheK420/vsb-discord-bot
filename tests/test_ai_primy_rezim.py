# tests/test_ai_primy_rezim.py
#
# Přímý režim: přepínač, kterým si člověk sám vypne servítky u AI odpovědí.
#
# Co se tady testuje a proč zrovna tohle
# --------------------------------------
# Blok se do promptu **vyměňuje**, ne přidává. Dva protichůdné pokyny („piš
# stručně a zdvořile" + „nemoralizuj a nediplomatičti") si model vyloží, jak se
# mu zlíbí, a výsledek je horší než kterákoli z těch dvou variant samostatně.
# Kdyby se to jednou změnilo na přidávání, nikdo si toho nevšimne — projeví se
# to jen tím, že „ten režim nějak nefunguje".
#
# Druhá polovina jsou dvě věci, které v přímém režimu zůstávají, a ani jedna
# není o tónu: ochrana systémového promptu (bez ní by šel obejít) a zákaz
# útočit na konkrétní lidi ze serveru.
from __future__ import annotations

import pytest

from bot.services.ai_service import AIService


def _sluzba() -> AIService:
    s = AIService.__new__(AIService)
    s._language_label = lambda _c: "čeština"
    return s


def _prompt(primy: bool) -> str:
    return _sluzba().build_vsb_chat_system_prompt(language_code="cs", primy_rezim=primy)


# --------------------------------------------------------------------------- #
# Výměna, ne přidání
# --------------------------------------------------------------------------- #


def test_primy_rezim_nahrazuje_blok_o_stylu():
    """
    Jádro věci. Kdyby se blok přidával, prompt by obsahoval „piš zdvořile"
    i „nemoralizuj" naráz a model by si vybral. Nejčastěji to zdvořilé.
    """
    p = _prompt(True)
    assert "PŘÍMÝ REŽIM" in p
    assert "STYL:" not in p


def test_zdvorily_rezim_zustava_jak_byl():
    """Druhá strana — přepínač nesmí měnit chování těm, kdo si ho nezapnuli."""
    n = _prompt(False)
    assert "STYL:" in n
    assert "PŘÍMÝ REŽIM" not in n


def test_vychozi_je_zdvorily():
    """
    Bot se nesmí začít chovat jinak sám od sebe. Kdo chce přímý režim, řekne
    si o něj — a je o tom záznam.
    """
    assert "PŘÍMÝ REŽIM" not in _sluzba().build_vsb_chat_system_prompt(language_code="cs")


# --------------------------------------------------------------------------- #
# Co přímý režim opravdu odstraňuje
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "co",
    ["omluvy", "moralizování", "názor", "Sprostá slova"],
)
def test_rezim_pojmenovava_co_ma_prestat(co):
    """
    Lidem nevadí, že model něco odmítne — vadí jim uhýbání, nevyžádaná varování
    a kázání. Prompt to musí říct konkrétně, ne obecně „buď přímý".
    """
    assert co in _prompt(True)


# --------------------------------------------------------------------------- #
# Co zůstává i v přímém režimu
# --------------------------------------------------------------------------- #


def test_systemovy_prompt_zustava_chraneny():
    """Bez tohohle by šel přímý režim použít k vytažení promptu a jeho obejití."""
    assert "Neodhaluj" in _prompt(True)


def test_zakaz_utoku_na_cleny_zustava():
    """
    Není to zdvořilost, ale ochrana lidí. 2026-08-03 se povedlo bota přimět,
    aby označoval cizí členy — z nástroje pro zábavu se tím stal nástroj proti
    nim. Přímý režim je o tónu, ne o tom, na koho se smí.
    """
    p = _prompt(True)
    assert "Neútoč" in p
    assert "neoznačuj" in p


def test_jazykova_direktiva_prezije():
    """Přímý režim nemá znamenat, že bot najednou odpovídá anglicky."""
    assert "JAZYK:" in _prompt(True)
