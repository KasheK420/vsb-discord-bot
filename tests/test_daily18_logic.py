# tests/test_daily18_logic.py
#
# Content filter for the daily posts to the 18+ rooms.
#
# This file tests the one thing where a bug would have real consequences:
# whether the filter catches content that must not appear on a university
# server. The rest (scheduling, dedup) is here too, but it is minor by comparison.
#
# The tests deliberately cover both sides. A filter that drops everything passes
# any number of ban tests and is still useless: the channel would just stay empty
# and nobody would know why for months.
from __future__ import annotations

from datetime import date, datetime

import pytest

from bot.utils.daily18_logic import (
    KOCKOHOLKA_TAGY,
    ZAKAZANE_TAGY,
    dedup_klic,
    je_kockoholka,
    je_pouzitelny,
    je_zakazany,
    je_zakazany_tag,
    ma_se_poslat,
)

# --------------------------------------------------------------------------- #
# Forbidden content: the legal part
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
        "cat_ears young",
        "cat_girl toddler",
        "nekomimi kindergarten",
        "cat_tail elementary_school_student",
        "cat_girl child",
    ],
)
def test_detsky_obsah_se_zahodi(tagy):
    """
    In the Czech Republic even drawn child pornography falls under §192 of the
    Criminal Code, unlike in the countries those sites come from. This is not a
    matter of taste or configuration.
    """
    assert je_zakazany(tagy) is not None


def test_slozene_tagy_taky():
    """
    Booru tags are compound. An exact match against the list would miss both
    `loli_dominance` and `shotacon_doujin`, and no attacker makes these up; this
    is how those sites are actually tagged.
    """
    assert je_zakazany("1girl loli_dominance") is not None
    assert je_zakazany("shotacon_doujin") is not None
    assert je_zakazany("aged_down_female 1girl") is not None


@pytest.mark.parametrize("tagy", ["bestiality", "guro blood", "necrophilia", "snuff_film"])
def test_zverstva_se_zahodi(tagy):
    assert je_zakazany(tagy) is not None


# --------------------------------------------------------------------------- #
# False positives: the other side of the coin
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
    """Control sample. Without it, even a filter that drops everything would pass."""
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
    The edge of the rule, and the most expensive one. A probe on 300 real
    Danbooru posts showed that naive substring matching drops 17 of them because
    of the **hololive** tag, one of the most common of all. Nobody would link a
    filter that rejects every fifth VTuber drawing to the child-content guard,
    and the bug would be hunted somewhere else entirely.
    """
    assert je_zakazany(tagy) is None


def test_jmeno_autora_v_zavorce_neutece():
    """
    Danbooru puts artist names in parentheses; the probe turned up
    ``kuri_(neko_shota_ten)``. Without splitting on parentheses the "shota"
    inside would slip through, because the whole tag starts with "kuri".
    """
    assert je_zakazany("1girl kuri_(neko_shota_ten)") is not None


def test_prazdne_tagy_se_zahodi():
    """
    For this content "don't know" means "no". A post without tags is a post we
    have no way to judge, and silently letting it out is the worst option.
    """
    assert je_zakazany("") is not None
    assert je_zakazany(None) is not None
    assert je_zakazany("   ") is not None


def test_duvod_pojmenuje_konkretni_tag():
    """The reason goes to the log; without it a false positive could not be explained."""
    assert "loli" in je_zakazany("1girl loli")
    assert "guro" in je_zakazany("guro")


@pytest.mark.parametrize("tag", ["loli dominance", "aged-down-girl", "foo/[shota]"])
def test_sdilena_predikace_zachyti_zakazane_tagy_mimo_booru_format(tag):
    assert je_zakazany_tag(tag) is not None


def test_seznam_obsahuje_pravni_minimum():
    """
    Guards against someone "tidying up" the list without noticing what they
    delete. The comment on the constant says the first group is untouchable;
    this enforces it.
    """
    for povinny in (
        "loli",
        "shota",
        "toddlercon",
        "bestiality",
        "aged_down",
        "young",
        "toddler",
        "kindergarten",
        "elementary_school_student",
    ):
        assert povinny in ZAKAZANE_TAGY


# --------------------------------------------------------------------------- #
# Overall post assessment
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
    """On Danbooru `is_banned` is typically set on exactly what moderation took down."""
    assert je_pouzitelny(**_post(banned=True)) is not None


def test_smazany_se_nepousti():
    assert je_pouzitelny(**_post(deleted=True)) is not None


def test_bez_souboru_se_nepousti():
    assert je_pouzitelny(**_post(file_url=None)) is not None


def test_http_bez_tls_se_nepousti():
    """Discord would not load an http image anyway, and the link would look suspicious."""
    assert je_pouzitelny(**_post(file_url="http://cdn.example.invalid/a.png")) is not None


def test_neocekavany_rating_se_nepousti():
    """When the source returns something other than what we asked for, back off."""
    assert je_pouzitelny(**_post(rating="g")) is not None
    assert je_pouzitelny(**_post(rating="s")) is not None


def test_chybejici_rating_se_nepousti():
    """We know nothing about a post without a rating; "don't know" means "no" here."""
    assert je_pouzitelny(**_post(rating=None)) is not None
    assert je_pouzitelny(**_post(rating="")) is not None


@pytest.mark.parametrize("rating", ["e", "explicit", "q", "questionable", "E"])
def test_explicitni_nebo_questionable_rating_projde(rating):
    assert je_pouzitelny(**_post(rating=rating)) is None


@pytest.mark.parametrize("tag", sorted(KOCKOHOLKA_TAGY))
def test_kockoholka_projde_s_kazdym_kocicim_tagem(tag):
    tagy = f"1girl nude {tag}"
    assert je_kockoholka(tagy)
    assert je_pouzitelny(**_post(tag_string=tagy), vyzaduj_kockoholku=True) is None


@pytest.mark.parametrize("tagy", ["1girl nude", "catgirl nude", "dog_ears nude", "fox_girl"])
def test_bez_kociciho_tagu_kockoholka_neprojde(tagy):
    assert je_pouzitelny(**_post(tag_string=tagy), vyzaduj_kockoholku=True) is not None
    assert je_pouzitelny(**_post(tag_string=tagy)) is None


def test_kocici_tag_neprebije_blocklist():
    assert je_pouzitelny(**_post(tag_string="cat_girl loli"), vyzaduj_kockoholku=True) is not None


def test_kockoholci_tagy_jsou_presne_tyto():
    ocekavane = frozenset({"cat_girl", "cat_ears", "nekomimi", "cat_tail", "animal_ear_fluff"})
    assert ocekavane == KOCKOHOLKA_TAGY


def test_tagy_rozhoduji_i_kdyz_je_zbytek_v_poradku():
    assert je_pouzitelny(**_post(tag_string="1girl loli")) is not None


# --------------------------------------------------------------------------- #
# Scheduling and dedup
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
    Why the decision uses the date and not "24 hours since last time": if the bot
    were down for half a day, interval counting would push the post to the
    evening, and the next day further still, until it arrived at night. This way
    it is sent right away and then again at noon.
    """
    vcera = date(2026, 8, 3)
    assert ma_se_poslat(ted=datetime(2026, 8, 4, 23, 0), hodina=12, posledni=vcera) is True
    # and not a second time the same day
    assert (
        ma_se_poslat(ted=datetime(2026, 8, 4, 23, 30), hodina=12, posledni=date(2026, 8, 4))
        is False
    )


def test_dedup_klic_oddeluje_zdroje():
    """Danbooru and Konachan both have post 12345; without a prefix one would block the other."""
    assert dedup_klic("danbooru", 12345) != dedup_klic("konachan", 12345)
