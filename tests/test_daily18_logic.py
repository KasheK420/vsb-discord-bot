# tests/test_daily18_logic.py
#
# Filtr obsahu pro denní příspěvky do 18+ místností.
#
# Tenhle soubor testuje jedinou věc, u které by chyba měla skutečné následky:
# jestli filtr zachytí obsah, který na univerzitní server nesmí. Zbytek
# (plánování, dedup) je tu taky, ale to je drobnost proti tomu.
#
# Testy schválně obsahují obě strany. Filtr, který zahodí všechno, projde
# libovolným počtem testů na zákazy a přitom je nepoužitelný — kanál by prostě
# zůstal prázdný a nikdo by měsíce nevěděl proč.
from __future__ import annotations

from datetime import date, datetime

import pytest

from bot.utils.daily18_logic import (
    ZAKAZANE_TAGY,
    dedup_klic,
    je_zakazany_tag,
    je_fakt_vhodny,
    je_pouzitelny,
    je_zakazany,
    ma_se_poslat,
)

# --------------------------------------------------------------------------- #
# Zakázaný obsah — právní část
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "tagy",
    [
        "1girl loli explicit",
        "shota 1boy",
        "lolicon doujinshi",
        "shotacon",
        "toddlercon",
        "1girl aged_down blue_eyes",
        "underage",
    ],
)
def test_detsky_obsah_se_zahodi(tagy):
    """
    V ČR spadá i kreslená dětská pornografie pod §192 TZ — na rozdíl od zemí,
    odkud ty weby pocházejí. Tohle není otázka vkusu ani nastavení.
    """
    assert je_zakazany(tagy) is not None


def test_slozene_tagy_taky():
    """
    Booru tagy se skládají. Přesná shoda podle seznamu by minula `loli_dominance`
    i `shotacon_doujin` — a útočník je nevymýšlí, takhle jsou ty weby otagované
    doopravdy.
    """
    assert je_zakazany("1girl loli_dominance") is not None
    assert je_zakazany("shotacon_doujin") is not None
    assert je_zakazany("aged_down_female 1girl") is not None


@pytest.mark.parametrize("tagy", ["bestiality", "guro blood", "necrophilia", "snuff_film"])
def test_zverstva_se_zahodi(tagy):
    assert je_zakazany(tagy) is not None


# --------------------------------------------------------------------------- #
# Falešné poplachy — druhá strana mince
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "tagy",
    [
        "1girl blue_eyes long_hair breasts nude",
        "2girls yuri bed_sheet",
        "1girl 1boy vaginal cum",
        "cat_ears cat_girl tail nude large_breasts",
        "maid apron thighhighs",
    ],
)
def test_bezny_obsah_projde(tagy):
    """Kontrolní vzorek. Bez něj by prošel i filtr, který zahazuje úplně všechno."""
    assert je_zakazany(tagy) is None


@pytest.mark.parametrize(
    "tagy",
    [
        "1girl hololive nude",
        "hololive_english 1girl",
        "1girl lollipop nude",
        "lolly candy 1girl",
        "melolontha",
    ],
)
def test_nevinna_slova_obsahujici_loli_projdou(tagy):
    """
    Hranice pravidla, a ta nejdražší. Sonda na 300 skutečných příspěvcích
    z Danbooru ukázala, že naivní hledání podřetězce zahodí 17 z nich kvůli
    značce **hololive** — jedné z nejčastějších vůbec. Filtr, který vyřadí
    každou pátou VTuber kresbu, by nikdo nespojil s ochranou proti dětskému
    obsahu a bug by se hledal úplně jinde.
    """
    assert je_zakazany(tagy) is None


def test_jmeno_autora_v_zavorce_neutece():
    """
    Danbooru dává jména autorů do závorek — v sondě se objevilo
    ``kuri_(neko_shota_ten)``. Bez rozdělení podle závorek by „shota" uvnitř
    uteklo, protože celý tag začíná na „kuri".
    """
    assert je_zakazany("1girl kuri_(neko_shota_ten)") is not None


def test_prazdne_tagy_se_zahodi():
    """
    „Nevím" je u tohohle obsahu totéž co „ne". Příspěvek bez tagů je příspěvek,
    o kterém nemáme jak rozhodnout — a mlčky ho pustit ven je nejhorší možnost.
    """
    assert je_zakazany("") is not None
    assert je_zakazany(None) is not None
    assert je_zakazany("   ") is not None


def test_duvod_pojmenuje_konkretni_tag():
    """Důvod jde do logu — bez něj by při falešném poplachu nešlo poznat proč."""
    assert "loli" in je_zakazany("1girl loli")
    assert "guro" in je_zakazany("guro")


@pytest.mark.parametrize("tag", ["loli dominance", "aged-down-girl", "foo/[shota]"])
def test_sdilena_predikace_zachyti_zakazane_tagy_mimo_booru_format(tag):
    assert je_zakazany_tag(tag) is not None


def test_seznam_obsahuje_pravni_minimum():
    """
    Pojistka proti tomu, aby někdo seznam „uklidil" a nevšiml si, co maže.
    Komentář u konstanty říká, že první skupina se nedotýká; tohle to vynutí.
    """
    for povinny in ("loli", "shota", "toddlercon", "bestiality"):
        assert povinny in ZAKAZANE_TAGY


# --------------------------------------------------------------------------- #
# Celkové posouzení příspěvku
# --------------------------------------------------------------------------- #


def _post(**kw):
    base = {
        "tag_string": "1girl nude blue_eyes",
        "rating": "e",
        "file_url": "https://cdn.example.invalid/a.png",
        "banned": False,
        "deleted": False,
    }
    base.update(kw)
    return base


def test_dobry_prispevek_projde():
    assert je_pouzitelny(**_post()) is None


def test_zabanovany_na_zdroji_se_nepousti():
    """`is_banned` na Danbooru bývá právě u toho, co moderace shodila."""
    assert je_pouzitelny(**_post(banned=True)) is not None


def test_smazany_se_nepousti():
    assert je_pouzitelny(**_post(deleted=True)) is not None


def test_bez_souboru_se_nepousti():
    assert je_pouzitelny(**_post(file_url=None)) is not None


def test_http_bez_tls_se_nepousti():
    """Discord by obrázek přes http stejně nenačetl a odkaz by vypadal podezřele."""
    assert je_pouzitelny(**_post(file_url="http://cdn.example.invalid/a.png")) is not None


def test_neocekavany_rating_se_nepousti():
    """Když zdroj vrátí něco jiného, než jsme chtěli, je to důvod couvnout."""
    assert je_pouzitelny(**_post(rating="g")) is not None
    assert je_pouzitelny(**_post(rating="s")) is not None


def test_tagy_rozhoduji_i_kdyz_je_zbytek_v_poradku():
    assert je_pouzitelny(**_post(tag_string="1girl loli")) is not None


# --------------------------------------------------------------------------- #
# Plánování a dedup
# --------------------------------------------------------------------------- #


def test_pred_hodinou_se_neposila():
    assert ma_se_poslat(ted=datetime(2026, 8, 4, 9, 0), hodina=12, posledni=None) is False


def test_po_hodine_se_posle():
    assert ma_se_poslat(ted=datetime(2026, 8, 4, 12, 1), hodina=12, posledni=None) is True


def test_dvakrat_za_den_ne():
    dnes = date(2026, 8, 4)
    assert ma_se_poslat(ted=datetime(2026, 8, 4, 18, 0), hodina=12, posledni=dnes) is False


def test_dalsi_den_zase_ano():
    assert (
        ma_se_poslat(ted=datetime(2026, 8, 5, 12, 0), hodina=12, posledni=date(2026, 8, 4)) is True
    )


def test_vypadek_se_dozene_ale_jen_jednou():
    """
    Proč se rozhoduje podle data a ne podle „24 hodin od minula": kdyby bot půl
    dne stál, počítání intervalu by příspěvek posunulo na večer a další den zas
    o kus dál, až by chodil v noci. Takhle se pošle hned a pak zase v poledne.
    """
    vcera = date(2026, 8, 3)
    assert ma_se_poslat(ted=datetime(2026, 8, 4, 23, 0), hodina=12, posledni=vcera) is True
    # a už ne podruhé týž den
    assert (
        ma_se_poslat(ted=datetime(2026, 8, 4, 23, 30), hodina=12, posledni=date(2026, 8, 4))
        is False
    )


def test_dedup_klic_oddeluje_zdroje():
    """Danbooru i Konachan mají post 12345; bez prefixu by jeden blokoval druhý."""
    assert dedup_klic("danbooru", 12345) != dedup_klic("konachan", 12345)


# --------------------------------------------------------------------------- #
# Zajímavost pod příspěvkem
#
# Filtr vznikl až po ostré zkoušce: pod vtipné porno přišlo „98 % vražd
# a znásilnění spáchá blízký člen rodiny". Věcně možná pravda, do zábavného
# kanálu ale ne.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "98% of all murders and rapes are by a close family member of the victim.",
        "Cancer is the leading cause of death in many countries.",
        "Suicide rates peak in spring, not winter.",
        "More people died in that war than in any before it.",
        "Child abuse cases rose last year.",
    ],
)
def test_pochmurne_zajimavosti_se_zahodi(text):
    assert je_fakt_vhodny(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "The human eye never grows, but nose and ears never stop growing.",
        "Non-dairy creamer is flammable.",
        "Russians generally answer the phone by saying 'I'm listening'.",
        "Beetles taste like apples, wasps like pine nuts.",
    ],
)
def test_normalni_zajimavosti_projdou(text):
    """Bez téhle strany by prošel i filtr, který zahodí úplně všechno."""
    assert je_fakt_vhodny(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "A skilled worker met a deadline.",
        "Warm water freezes faster than cold water.",
        "The wardrobe was made of oak.",
        "Warranty covers two years.",
    ],
)
def test_neskodna_slova_se_zakazanym_zacatkem_projdou(text):
    """
    Hranice pravidla. `dead` je v `deadline`, `war` ve `warm`, `kill` ve
    `skill` — proto se krátká slova hledají jako celá, ne jako začátek.
    Bez toho by filtr zahazoval nevinné věty a nikdo by nevěděl proč.
    """
    assert je_fakt_vhodny(text) is True


def test_prazdna_zajimavost_se_neukaze():
    assert je_fakt_vhodny("") is False
    assert je_fakt_vhodny(None) is False
