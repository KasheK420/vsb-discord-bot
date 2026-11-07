# tests/test_log_panels.py
#
# Persistent panels in the admin channel.
#
# They replaced ~1,670 messages a day, 93 % of which were two categories nobody
# read, because they could not be read. A panel shows state, not history; the
# history stays on the web, where it can be searched.
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from bot.utils.log_panels import PANEL_BEH, PANEL_PREHLED, formatuj_dobu, postav_beh, postav_prehled

# --------------------------------------------------------------------------- #
# Uptime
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
    """Clocks can drift apart; the panel must not show negative time because of it."""
    assert formatuj_dobu(-500) == "0 min"


# --------------------------------------------------------------------------- #
# Overview panel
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
    """1 847 reads at a glance, 1847 does not."""
    emb = postav_prehled(_data(overenych=1847))
    assert "1 847" in " ".join(f.value for f in emb.fields)


def test_chybejici_hodnota_je_pomlcka_ne_nula():
    """
    The most important panel test. "Unknown" and "zero" are different things: if
    a database outage showed zero, the panel would claim nobody verified today
    and nobody took action. That is worse than admitting it does not know.
    """
    emb = postav_prehled(_data(overenych=None, zasahu_dnes=None, uptime_s=None))
    text = " ".join(f"{f.name} {f.value}" for f in emb.fields)

    assert "—" in text
    assert "0 ověřených" not in text


def test_prehled_odkazuje_na_web():
    """The panel shows state; whoever wants history must know where to go."""
    assert "administrace/logy" in postav_prehled(_data()).footer.text


def test_prehled_rika_kdy_byl_aktualizovan():
    kdy = datetime.now(UTC) - timedelta(minutes=3)
    emb = postav_prehled(_data(), ted=kdy)
    assert "<t:" in (emb.description or "")


# --------------------------------------------------------------------------- #
# Runtime panel
# --------------------------------------------------------------------------- #


def test_beh_je_zeleny_kdyz_dobehl():
    import discord

    emb = postav_beh({"Phase": "Onboarding ready", "rozsireni": "23 načteno"})
    assert emb.color == discord.Color.green()


def test_beh_zoranzovi_kdyz_neco_selhalo():
    """Color is the first thing people notice; it must match reality."""
    import discord

    emb = postav_beh({"Phase": "Onboarding ready", "posledni chyba": "MessagesCog: boom"})
    assert emb.color == discord.Color.orange()


def test_beh_ukazuje_jen_podstatna_pole():
    """
    The core of the rework. The startup phase dumps twenty keys into the dict:
    Bot ID, Cached Users, Global Scope, Commands Synced. The panel should say
    whether the bot came up and what is off; the rest is needed once a year
    when debugging and is in the log.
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
    """Nobody cares about ten channels that are fine; the one missing one matters."""
    emb = postav_beh({"konfigurace": "10 kanálů · 9 rolí\n⚠️ chybí: vsb_news_channel_id"})
    assert "vsb_news_channel_id" in " ".join(f.value for f in emb.fields)


def test_beh_bez_dat_nespadne():
    """The panel is drawn even mid-startup, when most values are not known yet."""
    emb = postav_beh({})
    assert emb.title
    assert emb.description


def test_klice_panelu_se_nepletou():
    assert PANEL_PREHLED != PANEL_BEH


# --------------------------------------------------------------------------- #
# Public status panel
#
# A different audience than the admin panel, hence different content. Someone
# who comes to look at the info channel cares about one thing only: whether
# verification works when it fails for them, and whether the problem is on
# their side.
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
    Color alone is not enough: someone who comes because verification fails
    for them needs a sentence, not a shade.
    """
    from bot.utils.log_panels import postav_verejny_stav

    emb = postav_verejny_stav({"sluzby": {"overovani": False}})
    assert "ověřit" in (emb.description or "")


def test_verejny_panel_ma_co_cist():
    """
    Nobody comes back a second time to read four green dots. The panel should
    carry numbers about the server; service status rides along with them.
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
    The most important test of this panel. Error counts, missing configuration
    and internal IDs mean nothing to a member and look worse than things are.
    That content belongs in the admin channel, not the info channel.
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
