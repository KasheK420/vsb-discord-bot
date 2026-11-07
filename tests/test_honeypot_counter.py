# tests/test_honeypot_counter.py
#
# Two things the honeypot added that can break silently:
#
#   1. the counter in the warning panel: it must not send a new message (the channel
#      must stay empty) and must not claim "nobody yet" when the database merely went down,
#   2. the Hall of Shame record: it must not sound like an accusation of a person whose
#      account was stolen.
#
# Both are text and edge-case behaviour, exactly what nobody checks by hand
# after a few refactors.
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
# Counter: text
# --------------------------------------------------------------------------- #


def test_nedostupna_db_ceka_radsi_nic_nez_nulu():
    """
    The most important test of the whole counter.

    "Nobody yet" and "we don't know" are different states. If they got mixed up,
    the panel would claim during a Postgres outage that the trap never caught
    anything, and that is exactly when someone reads it.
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
    """Everyone reads „1 účtů“ as a bug and stops trusting the text."""
    text = format_counter_value(_stats(users=pocet, offenses=pocet))
    assert ocekavano in text


def test_citac_nikoho_neobvinuje():
    text = format_counter_value(_stats(users=7, offenses=9))
    assert "napadený účet" in text
    # No word that would turn those caught into culprits.
    for slovo in ("viník", "provinil", "porušil", "zaslouž"):
        assert slovo not in text.lower()


def test_okno_30_dni_se_ukaze_jen_kdyz_neco_obsahuje():
    assert "30 dní" not in format_counter_value(_stats(users=5, offenses=5, last_30d=0))
    assert "30 dní" in format_counter_value(_stats(users=5, offenses=5, last_30d=2))


def test_posledni_zachyceni_je_relativni_cas():
    kdy = datetime.now(UTC) - timedelta(days=3)
    text = format_counter_value(_stats(users=1, offenses=1, last_seen=kdy))
    # discord.utils.format_dt produces <t:…:R>; we do not test the exact value,
    # only that the time made it into the text as a relative timestamp.
    assert "<t:" in text and ":R>" in text


# --------------------------------------------------------------------------- #
# Counter: panel
# --------------------------------------------------------------------------- #


def test_panel_bez_statistik_je_porad_platne_varovani():
    """The counter is decoration. Without numbers the warning is published without them."""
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
    After a restart the panel is found by the marker in its footer. If the counter
    overwrote it, the bot would not recognise its own message and would post a second
    one into the trap.
    """
    assert build_warning_embed(_stats(users=99, offenses=200)).footer.text == WARNING_MARKER


# --------------------------------------------------------------------------- #
# Counter: redraw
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
    The essence of the function: the channel must stay empty apart from one warning.
    If the counter sent a new message, after a year of operation the trap would be
    full of bot lines and nobody could spot a real hit in it.
    """
    msg = _FakePanelMessage()
    cog, channel = _cog_s_panelem(msg)

    assert await cog.refresh_counter(force=True, now=1000.0) is True
    assert len(msg.edits) == 1
    assert channel.sent == []


@pytest.mark.asyncio
async def test_prekresleni_ma_prodlevu():
    """A compromised account sends ten messages a second; Discord rejects ten edits."""
    msg = _FakePanelMessage()
    cog, _ = _cog_s_panelem(msg)

    assert await cog.refresh_counter(now=1000.0) is True
    assert await cog.refresh_counter(now=1001.0) is False
    assert await cog.refresh_counter(now=1000.0 + COUNTER_REFRESH_COOLDOWN_SECONDS) is True
    assert len(msg.edits) == 2


@pytest.mark.asyncio
async def test_bez_znameho_panelu_se_nic_nedeje():
    """
    After a restart, before on_ready finishes, we do not know the panel ID. Looking it
    up via history on every hit would turn a spam wave into dozens of requests.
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
# Hall of Shame: rewording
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
    """The rewording must not spread to regular moderation."""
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
    """The record has some value for the reader, not just a name to gawk at."""
    embed = build_embed(_udalost(likely_compromised=True))
    poucka = next(f for f in embed.fields if f.name.startswith("💡"))
    assert "neklikej" in poucka.value.lower()


def test_honeypot_zaznam_stale_cituje_obsah():
    """
    The quote is the only thing that lets others recognise the same scam in their own
    inbox. Consideration for the victim must not remove it.
    """
    embed = build_embed(_udalost(likely_compromised=True))
    assert "discrod.gift" in (embed.description or "")


def test_honeypot_zaznam_je_oranzovy_i_pri_banu():
    """Red in this channel means "this one is to blame". Blame is not the point here."""
    embed = build_embed(_udalost(likely_compromised=True, severity="block"))
    assert embed.color.value == 0xF0B232
