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

from bot.utils.log_panels import PANEL_BEH, PANEL_PREHLED, formatuj_dobu, postav_beh, postav_prehled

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


def test_beh_je_zeleny_kdyz_dobehl():
    import discord

    emb = postav_beh({"Phase": "Onboarding ready", "rozsireni": "23 načteno"})
    assert emb.color == discord.Color.green()


def test_beh_zoranzovi_kdyz_neco_selhalo():
    """Barva je první, čeho si člověk všimne — musí odpovídat skutečnosti."""
    import discord

    emb = postav_beh({"Phase": "Onboarding ready", "posledni chyba": "MessagesCog: boom"})
    assert emb.color == discord.Color.orange()


def test_beh_ukazuje_jen_podstatna_pole():
    """
    Jádro předělávky. Startovní fáze nasype do slovníku dvacet klíčů — Bot ID,
    Cached Users, Global Scope, Commands Synced. Panel má říct, jestli bot
    naskočil a co nesedí; zbytek je jednou za rok při ladění a je v logu.
    """
    emb = postav_beh(
        {
            "Phase": "Onboarding ready",
            "rozsireni": "23 načteno",
            "konfigurace": "10 kanálů · 9 rolí",
            "Startup Time": "4.73s",
            "Bot ID": "1332469216720322712",
            "Cached Users": "4685",
            "Guilds": "1",
            "Commands Synced": "39",
            "Global Scope": "Cleared",
        }
    )
    jmena = [f.name for f in emb.fields]

    assert jmena == ["Rozšíření", "Konfigurace", "Náběh"]
    assert "Bot ID" not in jmena
    assert "Cached Users" not in jmena


def test_beh_ukazuje_co_v_konfiguraci_chybi():
    """Deset kanálů v pořádku nikoho nezajímá; ten jeden chybějící ano."""
    emb = postav_beh({"konfigurace": "10 kanálů · 9 rolí\n⚠️ chybí: vsb_news_channel_id"})
    assert "vsb_news_channel_id" in " ".join(f.value for f in emb.fields)


def test_beh_bez_dat_nespadne():
    """Panel se kreslí i uprostřed startu, kdy se většina hodnot ještě neví."""
    emb = postav_beh({})
    assert emb.title
    assert emb.description


def test_klice_panelu_se_nepletou():
    assert PANEL_PREHLED != PANEL_BEH


# --------------------------------------------------------------------------- #
# Veřejný panel stavu
#
# Jiné publikum než admin panel, tedy jiný obsah. Člověka, který se přijde
# podívat do informací, zajímá jediné: jestli funguje ověřování, když se mu
# nedaří, a jestli je problém na jeho straně.
# --------------------------------------------------------------------------- #


def test_verejny_panel_je_zeleny_kdyz_vse_jede():
    import discord

    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav({"sluzby": {"bot": True, "overovani": True, "web": True, "ai": True}})
    assert emb.color == discord.Color.green()
    assert "běží" in (emb.description or "")


def test_verejny_panel_zoranzovi_pri_vypadku():
    import discord

    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav({"sluzby": {"bot": True, "overovani": False, "web": True}})
    assert emb.color == discord.Color.orange()
    assert "🔴" in " ".join(f.value for f in emb.fields)


def test_pri_vypadku_rekne_lidem_co_delat():
    """
    Barva sama o sobě nestačí — kdo přijde s tím, že se mu nedaří ověřit,
    potřebuje větu, ne odstín.
    """
    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav({"sluzby": {"overovani": False}})
    assert "ověřit" in (emb.description or "")


def test_verejny_panel_ma_co_cist():
    """
    Čtyři zelené tečky si nikdo nepřijde přečíst podruhé. Panel má nést čísla
    o serveru; stav služeb se u nich sveze.
    """
    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav(
        {
            "sluzby": {"bot": True, "overovani": True, "web": True, "ai": True},
            "clenu": 4686,
            "overenych": 1851,
            "aktivnich_dnes": 213,
            "ve_voice": 12,
            "zprav_celkem": 1243890,
            "uptime_s": 15120,
        }
    )
    text = " ".join(f"{f.name} {f.value}" for f in emb.fields)

    assert "4 686" in text
    assert "1 851" in text
    assert "1 243 890" in text
    assert "40 %" in text, "podíl ověřených je zajímavější než holé číslo"


def test_verejny_panel_neukazuje_interni_veci():
    """
    Nejdůležitější test tohohle panelu. Počty chyb, chybějící konfigurace ani
    interní ID členovi nic neřeknou a vypadá to hůř, než jak se to má. Ten
    obsah patří do admin kanálu, ne do informací.
    """
    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav(
        {
            "sluzby": {"bot": True},
            "uptime_s": 3600,
            "overenych": 1849,
            "chyb_dnes": 7,
            "varovani_dnes": 32,
            "konfigurace": "chybí: vsb_news_channel_id",
        }
    )
    cely = " ".join(
        [emb.title, emb.description or ""] + [f"{f.name} {f.value}" for f in emb.fields]
    )

    assert "chyb" not in cely.lower()
    assert "vsb_news_channel_id" not in cely
    assert "1 849" in cely, "počet ověřených naopak členy zajímá"
