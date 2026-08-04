# tests/test_log_panels.py
#
# Trvalé panely v admin kanálu.
#
# Vznikly jako náhrada za ~1 670 zpráv denně, z nichž 93 % byly dvě kategorie,
# které nikdo nečetl — protože je číst nešlo. Panel ukazuje stav, ne historii;
# historie zůstává na webu, kde se v ní dá hledat.
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from bot.utils.log_panels import (
    PANEL_BEH,
    PANEL_PREHLED,
    formatuj_dobu,
    postav_beh,
    postav_prehled,
)

# --------------------------------------------------------------------------- #
# Doba běhu
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sekundy,ocekavano",
    [
        (0, "0 min"),
        (90, "1 min"),
        (3600, "1 h 0 min"),
        (5400, "1 h 30 min"),
        (90000, "1 d 1 h"),
    ],
)
def test_doba_behu(sekundy, ocekavano):
    assert formatuj_dobu(sekundy) == ocekavano


def test_zaporna_doba_neni_nesmysl():
    """Hodiny se můžou rozejít; panel kvůli tomu nemá ukazovat záporný čas."""
    assert formatuj_dobu(-500) == "0 min"


# --------------------------------------------------------------------------- #
# Panel přehledu
# --------------------------------------------------------------------------- #


def _data(**kw):
    base = {
        "overenych": 1847,
        "neoverenych": 2931,
        "overeno_dnes": 12,
        "clenu": 2104,
        "zasahu_dnes": 3,
        "chyb_dnes": 0,
        "varovani_dnes": 2,
        "uptime_s": 15120,
    }
    base.update(kw)
    return base


def test_prehled_ukazuje_vsechna_cisla():
    emb = postav_prehled(_data())
    text = " ".join(f"{f.name} {f.value}" for f in emb.fields)

    assert "1 847" in text
    assert "2 931" in text
    assert "2 104" in text
    assert "4 h 12 min" in text


def test_tisice_se_oddeluji_mezerou():
    """1 847 se čte na první pohled, 1847 ne."""
    emb = postav_prehled(_data(overenych=1847))
    assert "1 847" in " ".join(f.value for f in emb.fields)


def test_chybejici_hodnota_je_pomlcka_ne_nula():
    """
    Nejdůležitější test panelu. „Nevím" a „nula" jsou různé věci — kdyby se
    při výpadku databáze zobrazila nula, panel by tvrdil, že se dnes nikdo
    neověřil a nikdo nezasáhl. To je horší než přiznat, že to neví.
    """
    emb = postav_prehled(_data(overenych=None, zasahu_dnes=None, uptime_s=None))
    text = " ".join(f"{f.name} {f.value}" for f in emb.fields)

    assert "—" in text
    assert "0 ověřených" not in text


def test_prehled_odkazuje_na_web():
    """Panel ukazuje stav; kdo chce historii, musí vědět kam jít."""
    assert "administrace/logy" in postav_prehled(_data()).footer.text


def test_prehled_rika_kdy_byl_aktualizovan():
    kdy = datetime.now(UTC) - timedelta(minutes=3)
    emb = postav_prehled(_data(), ted=kdy)
    assert "<t:" in (emb.description or "")


# --------------------------------------------------------------------------- #
# Panel běhu
# --------------------------------------------------------------------------- #


def test_beh_je_zeleny_kdyz_vse_naskocilo():
    emb = postav_beh({"cogu_nacteno": 23, "cogu_selhalo": 0})
    assert emb.color == __import__("discord").Color.green()


def test_beh_zoranzovi_kdyz_neco_selhalo():
    """Barva je první, čeho si člověk všimne — musí odpovídat skutečnosti."""
    emb = postav_beh({"cogu_nacteno": 22, "cogu_selhalo": 1})
    assert emb.color == __import__("discord").Color.orange()
    assert "1 selhalo" in " ".join(f.value for f in emb.fields)


def test_beh_ukazuje_stav_sluzeb():
    emb = postav_beh({"sluzby": {"DB": True, "Web": True, "AI": False}})
    sluzby = next(f.value for f in emb.fields if f.name == "Služby")
    assert "✅ DB" in sluzby
    assert "❌ AI" in sluzby


def test_beh_bez_dat_nespadne():
    """Panel se kreslí i uprostřed startu, kdy se většina hodnot ještě neví."""
    emb = postav_beh({})
    assert emb.title


def test_klice_panelu_se_nepletou():
    assert PANEL_PREHLED != PANEL_BEH
