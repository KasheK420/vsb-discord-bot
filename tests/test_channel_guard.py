# tests/test_channel_guard.py
#
# The honeypot channel stands or falls on the bot never writing anything in it.
# This file tests the **global guard** — the one that wraps
# `discord.abc.Messageable.send`.
#
# The tests are written to fail for the right reason: each one tries one way the
# rule could be bypassed (a plain send, a thread inside the trap, a concurrent
# task, a different channel type), not the implementation. If the guard
# disappeared, most of them would fail.
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.utils import channel_guard
from bot.utils.channel_guard import (
    ForbiddenChannelError,
    allow_honeypot_panel,
    forbidden_channel_ids,
    install_global_guard,
    may_send_to,
    refuse_and_log,
    uninstall_global_guard,
)

HONEYPOT = 555000111
JINY_KANAL = 999888777


class _FakeMessageable:
    """The smallest possible channel stand-in: ID, optionally a parent, and a send log."""

    def __init__(self, channel_id, parent_id=None):
        self.id = channel_id
        if parent_id is not None:
            self.parent_id = parent_id
        self.sent = []

    async def send(self, *args, **kwargs):  # replaced by the guard
        self.sent.append((args, kwargs))
        return SimpleNamespace(id=1)


@pytest.fixture
def guarded():
    """
    An installed guard and a config on which the trap ID can be changed.

    The guard replaces `discord.abc.Messageable.send` with a wrapper that finally
    calls whatever method was there before it. The fixture therefore first slips
    in our recording `send` and only then installs the guard — the tests then call
    the wrapped function directly with a fake channel and need nothing from Discord.
    """
    import discord

    original = discord.abc.Messageable.send
    bot = SimpleNamespace(config=SimpleNamespace(honeypot_channel_id=HONEYPOT))

    async def _dispatch(self, *args, **kwargs):
        return await _FakeMessageable.send(self, *args, **kwargs)

    discord.abc.Messageable.send = _dispatch  # type: ignore[method-assign]
    channel_guard._installed = False
    channel_guard._blocked.clear()
    install_global_guard(bot)
    try:
        yield SimpleNamespace(send=discord.abc.Messageable.send, cfg=bot.config)
    finally:
        uninstall_global_guard()
        discord.abc.Messageable.send = original  # type: ignore[method-assign]
        channel_guard._blocked.clear()


async def _send(guarded, channel, text="ahoj"):
    return await guarded.send(channel, text)


# --------------------------------------------------------------------------- #
# Pure decisions
# --------------------------------------------------------------------------- #


def test_honeypot_je_v_zakazanych_kanalech():
    cfg = SimpleNamespace(honeypot_channel_id=HONEYPOT)
    assert forbidden_channel_ids(cfg) == {HONEYPOT}


def test_nenastaveny_honeypot_nezakazuje_nic():
    """Zero means "we have no trap", not "channel number zero is the trap"."""
    assert forbidden_channel_ids(SimpleNamespace(honeypot_channel_id=0)) == set()
    assert forbidden_channel_ids(SimpleNamespace()) == set()
    assert forbidden_channel_ids(None) == set()


def test_may_send_to_pousti_vse_krome_pasti():
    cfg = SimpleNamespace(honeypot_channel_id=HONEYPOT)
    assert may_send_to(JINY_KANAL, cfg) is True
    assert may_send_to(HONEYPOT, cfg) is False
    assert may_send_to(None, cfg) is True


def test_refuse_and_log_hlasi_jen_zakazany_kanal():
    cfg = SimpleNamespace(honeypot_channel_id=HONEYPOT)
    assert refuse_and_log(JINY_KANAL, cfg, kdo="test") is False
    assert refuse_and_log(HONEYPOT, cfg, kdo="test") is True


def test_refuse_and_log_prezije_chybejici_config():
    """A cog without `bot.config` must not crash in the middle of sending a message."""
    assert refuse_and_log(JINY_KANAL, None, kdo="test") is False


# --------------------------------------------------------------------------- #
# Global guard
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_bezny_kanal_projde(guarded):
    ch = _FakeMessageable(JINY_KANAL)
    await _send(guarded, ch)
    assert len(ch.sent) == 1


@pytest.mark.asyncio
async def test_odeslani_do_pasti_je_zastaveno(guarded):
    ch = _FakeMessageable(HONEYPOT)
    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, ch)
    assert ch.sent == []


@pytest.mark.asyncio
async def test_vlakno_v_pasti_je_taky_past(guarded):
    """A thread has its own ID, but it is still the trap — `parent_id` decides."""
    vlakno = _FakeMessageable(123456789, parent_id=HONEYPOT)
    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, vlakno)
    assert vlakno.sent == []


@pytest.mark.asyncio
async def test_chyba_neni_httpexception(guarded):
    """
    Half of the bot catches `discord.HTTPException` as "Discord is having an
    outage". If ForbiddenChannelError inherited from it, the silence would swallow
    exactly the case the guard exists for.
    """
    import discord

    ch = _FakeMessageable(HONEYPOT)
    with pytest.raises(ForbiddenChannelError) as exc:
        await _send(guarded, ch)
    assert not isinstance(exc.value, discord.HTTPException)


@pytest.mark.asyncio
async def test_varovny_panel_smi_projit(guarded):
    ch = _FakeMessageable(HONEYPOT)
    async with allow_honeypot_panel():
        await _send(guarded, ch, "varování")
    assert len(ch.sent) == 1


@pytest.mark.asyncio
async def test_povoleni_konci_s_blokem(guarded):
    ch = _FakeMessageable(HONEYPOT)
    async with allow_honeypot_panel():
        await _send(guarded, ch, "varování")
    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, ch, "cokoli dalšího")
    assert len(ch.sent) == 1


@pytest.mark.asyncio
async def test_povoleni_neprosakuje_do_soubezne_ulohy(guarded):
    """
    This is why the permission is held in a ContextVar and not a plain flag.

    The bot runs on asyncio: if the permission were global, it would be enough for
    the honeypot cog to be redrawing its panel, and any other coroutine would get
    into the trap at that moment too.
    """
    ch = _FakeMessageable(HONEYPOT)
    vysledek: dict[str, object] = {}

    async def soubezne():
        await asyncio.sleep(0)
        try:
            await _send(guarded, ch, "z jiné úlohy")
            vysledek["proslo"] = True
        except ForbiddenChannelError:
            vysledek["proslo"] = False

    async with allow_honeypot_panel():
        task = asyncio.create_task(soubezne())
        await task

    assert vysledek["proslo"] is False


@pytest.mark.asyncio
async def test_zmena_configu_za_behu_plati_hned(guarded):
    """
    The trap ID is edited from the web. The guard therefore must not memorize it at
    startup — otherwise, after the channel is reconfigured, it would protect the old
    one and leave the new one open.
    """
    novy = 424242
    ch = _FakeMessageable(novy)
    await _send(guarded, ch)  # not a trap yet
    assert len(ch.sent) == 1

    guarded.cfg.honeypot_channel_id = novy

    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, _FakeMessageable(novy))
    # and the old honeypot is no longer protected
    stary = _FakeMessageable(HONEYPOT)
    await _send(guarded, stary)
    assert len(stary.sent) == 1


@pytest.mark.asyncio
async def test_pocitadlo_zastavenych_pokusu(guarded):
    ch = _FakeMessageable(HONEYPOT)
    for _ in range(3):
        with pytest.raises(ForbiddenChannelError):
            await _send(guarded, ch)
    assert channel_guard.blocked_counts().get(HONEYPOT) == 3


# --------------------------------------------------------------------------- #
# Interactions (slash commands, buttons)
# --------------------------------------------------------------------------- #


class _FakeInteraction:
    def __init__(self, channel_id, parent_id=None):
        self.channel_id = channel_id
        self.channel = SimpleNamespace(id=channel_id, parent_id=parent_id)


@pytest.fixture
def interakce():
    """
    The guard over interaction responses, with stubbed originals.

    Slash command responses do not go through `Messageable.send` — they go
    straight to the interaction endpoint. Without this, typing `/help` in the trap
    would be enough for the bot to reply there publicly.
    """
    import discord

    orig_resp = discord.InteractionResponse.send_message
    orig_defer = discord.InteractionResponse.defer
    orig_wh = discord.Webhook.send
    zaznam: list[dict] = []

    async def _resp(self, *args, **kwargs):
        zaznam.append({"kde": "response", **kwargs})

    async def _defer(self, *args, **kwargs):
        zaznam.append({"kde": "defer", **kwargs})

    async def _wh(self, *args, **kwargs):
        zaznam.append({"kde": "followup", **kwargs})

    discord.InteractionResponse.send_message = _resp  # type: ignore[method-assign]
    discord.InteractionResponse.defer = _defer  # type: ignore[method-assign]
    discord.Webhook.send = _wh  # type: ignore[method-assign]

    channel_guard._installed = False
    channel_guard._blocked.clear()
    bot = SimpleNamespace(config=SimpleNamespace(honeypot_channel_id=HONEYPOT))
    install_global_guard(bot)
    try:
        yield SimpleNamespace(
            response=discord.InteractionResponse.send_message,
            defer=discord.InteractionResponse.defer,
            followup=discord.Webhook.send,
            zaznam=zaznam,
        )
    finally:
        uninstall_global_guard()
        discord.InteractionResponse.send_message = orig_resp  # type: ignore[method-assign]
        discord.InteractionResponse.defer = orig_defer  # type: ignore[method-assign]
        discord.Webhook.send = orig_wh  # type: ignore[method-assign]
        channel_guard._blocked.clear()
        channel_guard._force_ephemeral.set(None)


@pytest.mark.asyncio
async def test_odpoved_v_pasti_je_vynucene_soukroma(interakce):
    resp = SimpleNamespace(_parent=_FakeInteraction(HONEYPOT))
    await interakce.response(resp, "ahoj")
    assert interakce.zaznam[-1]["ephemeral"] is True


@pytest.mark.asyncio
async def test_odpoved_jinde_zustava_verejna(interakce):
    """The enforcement must not spread to the rest of the server."""
    resp = SimpleNamespace(_parent=_FakeInteraction(JINY_KANAL))
    await interakce.response(resp, "ahoj")
    assert "ephemeral" not in interakce.zaznam[-1]


@pytest.mark.asyncio
async def test_vlakno_v_pasti_taky_vynuti_soukromi(interakce):
    resp = SimpleNamespace(_parent=_FakeInteraction(123, parent_id=HONEYPOT))
    await interakce.response(resp, "ahoj")
    assert interakce.zaznam[-1]["ephemeral"] is True


@pytest.mark.asyncio
async def test_defer_v_pasti_zesoukromi_i_followup(interakce):
    """
    The most treacherous case. The defer decides the visibility of everything that
    follows it; if it is missed, the followup ends up public in the trap and cannot
    be taken back.
    """
    resp = SimpleNamespace(_parent=_FakeInteraction(HONEYPOT))
    await interakce.defer(resp)
    assert interakce.zaznam[-1]["ephemeral"] is True

    # The followup webhook carries no channel ID — the decision has to be carried
    # over from the defer.
    await interakce.followup(SimpleNamespace(), "výsledek")
    assert interakce.zaznam[-1] == {"kde": "followup", "ephemeral": True}


@pytest.mark.asyncio
async def test_followup_mimo_past_zustava_verejny(interakce):
    resp = SimpleNamespace(_parent=_FakeInteraction(JINY_KANAL))
    await interakce.defer(resp)
    await interakce.followup(SimpleNamespace(), "výsledek")
    assert "ephemeral" not in interakce.zaznam[-1]


@pytest.mark.asyncio
async def test_explicitni_ephemeral_se_neprepisuje(interakce):
    """The guard must not override a decision the caller made themselves."""
    resp = SimpleNamespace(_parent=_FakeInteraction(JINY_KANAL))
    await interakce.response(resp, "ahoj", ephemeral=True)
    assert interakce.zaznam[-1]["ephemeral"] is True


def test_instalace_je_idempotentni():
    """A double install would stack the guard on itself and log every attempt twice."""
    import discord

    original = discord.abc.Messageable.send
    channel_guard._installed = False
    bot = SimpleNamespace(config=SimpleNamespace(honeypot_channel_id=HONEYPOT))
    try:
        assert install_global_guard(bot) is True
        prvni = discord.abc.Messageable.send
        assert install_global_guard(bot) is False
        assert discord.abc.Messageable.send is prvni
    finally:
        uninstall_global_guard()
        discord.abc.Messageable.send = original  # type: ignore[method-assign]
