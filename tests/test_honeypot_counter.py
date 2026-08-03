# tests/test_honeypot_counter.py
#
# Dvě věci, které honeypot přidal a které se dají pokazit potichu:
#
#   1. čítač ve varovném panelu — nesmí posílat novou zprávu (kanál musí zůstat
#      prázdný) a nesmí tvrdit „zatím nikoho“, když jen spadla databáze,
#   2. záznam v Síni hanby — nesmí znít jako obvinění člověka, jehož účet někdo
#      ukradl.
#
# Obojí je text a chování na okrajích, tedy přesně to, co po pár refaktorech
# nikdo neověří ručně.
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import discord
import pytest

from bot.cogs.honeypot_cog import (
    COUNTER_REFRESH_COOLDOWN_SECONDS,
    WARNING_MARKER,
    HoneypotCog,
    build_warning_embed,
    format_counter_value,
)
from bot.services.shame_reporter import ShameAction, build_embed

HONEYPOT = 555000111


def _stats(**kw):
    base = {"users": 0, "offenses": 0, "last_seen": None, "last_30d": 0, "ok": True}
    base.update(kw)
    return base


# --------------------------------------------------------------------------- #
# Čítač: text
# --------------------------------------------------------------------------- #


def test_nedostupna_db_ceka_radsi_nic_nez_nulu():
    """
    Nejdůležitější test celého čítače.

    „Zatím nikoho“ a „nevíme“ jsou různé stavy. Kdyby se spletly, panel by
    v okamžiku výpadku Postgresu tvrdil, že past nikdy nic nechytila — a přesně
    tehdy si ho někdo přečte.
    """
    assert format_counter_value(None) is None
    assert format_counter_value({"ok": False, "users": 0}) is None
    assert format_counter_value({}) is None


def test_prazdna_past_se_hlasi_jako_dobra_zprava():
    text = format_counter_value(_stats(users=0))
    assert text is not None
    assert "nikdo" in text.lower()


@pytest.mark.parametrize(
    "pocet,ocekavano",
    [(1, "1 účet"), (2, "2 účty"), (4, "4 účty"), (5, "5 účtů"), (12, "12 účtů")],
)
def test_ceske_sklonovani_uctu(pocet, ocekavano):
    """„1 účtů“ přečte každý jako chybu a přestane textu věřit."""
    text = format_counter_value(_stats(users=pocet, offenses=pocet))
    assert ocekavano in text


def test_citac_nikoho_neobvinuje():
    text = format_counter_value(_stats(users=7, offenses=9))
    assert "napadený účet" in text
    # Žádné slovo, které by z chycených dělalo viníky.
    for slovo in ("viník", "provinil", "porušil", "zaslouž"):
        assert slovo not in text.lower()


def test_okno_30_dni_se_ukaze_jen_kdyz_neco_obsahuje():
    assert "30 dní" not in format_counter_value(_stats(users=5, offenses=5, last_30d=0))
    assert "30 dní" in format_counter_value(_stats(users=5, offenses=5, last_30d=2))


def test_posledni_zachyceni_je_relativni_cas():
    kdy = datetime.now(UTC) - timedelta(days=3)
    text = format_counter_value(_stats(users=1, offenses=1, last_seen=kdy))
    # discord.utils.format_dt vyrábí <t:…:R>; přesnou hodnotu netestujeme,
    # jen že se čas do textu vůbec dostal jako relativní razítko.
    assert "<t:" in text and ":R>" in text


# --------------------------------------------------------------------------- #
# Čítač: panel
# --------------------------------------------------------------------------- #


def test_panel_bez_statistik_je_porad_platne_varovani():
    """Čítač je ozdoba. Když čísla nejsou, varování se publikuje bez nich."""
    embed = build_warning_embed(None)
    assert "PAST" in embed.title.upper() or "PAST" in (embed.description or "").upper()
    assert embed.footer.text == WARNING_MARKER
    assert not any("chytila" in (f.name or "") for f in embed.fields)


def test_panel_se_statistikami_ma_pole_citace():
    embed = build_warning_embed(_stats(users=3, offenses=4))
    pole = [f for f in embed.fields if "chytila" in (f.name or "")]
    assert len(pole) == 1
    assert "3 účty" in pole[0].value


def test_marker_v_pate_prezije_pridani_citace():
    """
    Panel se po restartu dohledává podle markeru v patičce. Kdyby ho čítač
    přepsal, bot by svou vlastní zprávu nepoznal a poslal do pasti druhou.
    """
    assert build_warning_embed(_stats(users=99, offenses=200)).footer.text == WARNING_MARKER


# --------------------------------------------------------------------------- #
# Čítač: překreslení
# --------------------------------------------------------------------------- #


class _FakePanelMessage:
    def __init__(self):
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class _FakeChannel(discord.abc.Messageable):
    def __init__(self, message):
        self.id = HONEYPOT
        self._message = message
        self.sent = []

    async def _get_channel(self):  # discord.abc.Messageable
        return self

    async def fetch_message(self, _mid):
        return self._message

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return SimpleNamespace(id=1)


def _cog_s_panelem(msg):
    cog = HoneypotCog.__new__(HoneypotCog)
    channel = _FakeChannel(msg)
    cog.bot = SimpleNamespace(
        config=SimpleNamespace(honeypot_channel_id=HONEYPOT, guild_id=1),
        get_channel=lambda _cid: channel,
        user=SimpleNamespace(id=42),
    )
    cog._panel_message_id = 777
    cog._counter_refreshed_at = 0.0

    async def _stats_stub():
        return _stats(users=2, offenses=2)

    cog._current_stats = _stats_stub
    return cog, channel


@pytest.mark.asyncio
async def test_prekresleni_edituje_a_nikdy_neposila():
    """
    Podstata celé funkce: kanál musí zůstat prázdný až na jedno varování.
    Kdyby čítač posílal novou zprávu, po roce provozu je past plná řádků od
    bota a nikdo v ní nepozná skutečný zásah.
    """
    msg = _FakePanelMessage()
    cog, channel = _cog_s_panelem(msg)

    assert await cog.refresh_counter(force=True, now=1000.0) is True
    assert len(msg.edits) == 1
    assert channel.sent == []


@pytest.mark.asyncio
async def test_prekresleni_ma_prodlevu():
    """Napadený účet pošle deset zpráv za vteřinu; deset editů Discord odmítne."""
    msg = _FakePanelMessage()
    cog, _ = _cog_s_panelem(msg)

    assert await cog.refresh_counter(now=1000.0) is True
    assert await cog.refresh_counter(now=1001.0) is False
    assert await cog.refresh_counter(now=1000.0 + COUNTER_REFRESH_COOLDOWN_SECONDS) is True
    assert len(msg.edits) == 2


@pytest.mark.asyncio
async def test_bez_znameho_panelu_se_nic_nedeje():
    """
    Po restartu, než doběhne on_ready, ID panelu neznáme. Dohledávat ho přes
    history při každém zásahu by ze spamové vlny udělalo desítky dotazů.
    """
    msg = _FakePanelMessage()
    cog, channel = _cog_s_panelem(msg)
    cog._panel_message_id = None

    assert await cog.refresh_counter(force=True, now=1000.0) is False
    assert msg.edits == []
    assert channel.sent == []


@pytest.mark.asyncio
async def test_smazany_panel_zapomene_id():
    msg = _FakePanelMessage()
    cog, channel = _cog_s_panelem(msg)

    async def _chybi(_mid):
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "pryč")

    channel.fetch_message = _chybi

    assert await cog.refresh_counter(force=True, now=1000.0) is False
    assert cog._panel_message_id is None


# --------------------------------------------------------------------------- #
# Síň hanby: přeformulování
# --------------------------------------------------------------------------- #


class _FakeUser:
    def __init__(self):
        self.id = 286560250578862080
        self.mention = "<@286560250578862080>"
        self.display_avatar = SimpleNamespace(url="https://example.invalid/a.png")

    def __str__(self):
        return "nekdo#0001"


def _udalost(**kw):
    base = {
        "actor": _FakeUser(),
        "action": "Umlčení na 24 h + promazání rozeslaných zpráv",
        "rule": "Zpráva v nástražné místnosti, kam nikdo dobrovolně nepíše",
        "reason": "První zpráva z tohohle účtu v pasti.",
        "channel_id": HONEYPOT,
        "content": "Free nitro https://discrod.gift/xyz",
        "severity": "warn",
    }
    base.update(kw)
    return ShameAction(**base)


def test_bezny_zasah_zustava_jak_byl():
    """Přeformulování se nesmí rozlézt na běžnou moderaci."""
    embed = build_embed(_udalost(likely_compromised=False))
    assert "zásah moderace" in embed.author.name
    assert any(f.name == "Pravidlo" for f in embed.fields)
    assert "moderace" in embed.footer.text


def test_honeypot_zaznam_mluvi_o_uctu_ne_o_cloveku():
    embed = build_embed(_udalost(likely_compromised=True))
    assert "napadený" in embed.author.name
    assert "zásah moderace" not in embed.author.name
    assert "ochrana účtů" in embed.footer.text


def test_honeypot_zaznam_neobvinuje():
    embed = build_embed(_udalost(likely_compromised=True))
    cely = " ".join(
        [embed.author.name, embed.description or "", embed.footer.text]
        + [f"{f.name} {f.value}" for f in embed.fields]
    ).lower()
    for slovo in ("provinil", "porušil pravidla", "trest", "hanby", "viník"):
        assert slovo not in cely, f"obviňující slovo v záznamu: {slovo}"


def test_honeypot_zaznam_rika_ostatnim_co_delat():
    """Záznam má pro čtenáře nějakou hodnotu, ne jen jméno k prohlédnutí."""
    embed = build_embed(_udalost(likely_compromised=True))
    poucka = next(f for f in embed.fields if f.name.startswith("💡"))
    assert "neklikej" in poucka.value.lower()


def test_honeypot_zaznam_stale_cituje_obsah():
    """
    Citace je jediná věc, podle které ostatní poznají stejný podvod u sebe ve
    schránce. Ohleduplnost k oběti ji nesmí odstranit.
    """
    embed = build_embed(_udalost(likely_compromised=True))
    assert "discrod.gift" in (embed.description or "")


def test_honeypot_zaznam_je_oranzovy_i_pri_banu():
    """Červená v tomhle kanálu znamená „tenhle to zavinil“. Tady o vinu nejde."""
    embed = build_embed(_udalost(likely_compromised=True, severity="block"))
    assert embed.color.value == 0xF0B232
