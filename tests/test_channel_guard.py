# tests/test_channel_guard.py
#
# Nástražná místnost stojí a padá s tím, že v ní bot nikdy nic nenapíše. Tenhle
# soubor testuje **globální stráž** — tu, která obaluje `discord.abc.Messageable.send`.
#
# Testy jsou psané tak, aby padaly na správnou věc: každý zkouší jednu cestu,
# kterou by šlo pravidlo obejít (obyčejné odeslání, vlákno v pasti, souběžná
# úloha, jiný typ kanálu), ne implementaci. Kdyby stráž zmizela, spadne jich
# většina.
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
    """Nejmenší možná náhrada za kanál: ID, případně rodič, a záznam odeslání."""

    def __init__(self, channel_id, parent_id=None):
        self.id = channel_id
        if parent_id is not None:
            self.parent_id = parent_id
        self.sent = []

    async def send(self, *args, **kwargs):  # nahrazeno stráží
        self.sent.append((args, kwargs))
        return SimpleNamespace(id=1)


@pytest.fixture
def guarded():
    """
    Nainstalovaná stráž a config, na kterém se dá měnit ID pasti.

    Stráž nahradí `discord.abc.Messageable.send` obalem, který na konci volá tu
    metodu, co tam byla před ním. Fixture tam proto nejdřív podstrčí náš
    zaznamenávající `send` a teprve pak instaluje stráž — testy pak volají
    obalenou funkci přímo s fake kanálem a nepotřebují nic z Discordu.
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
# Čisté rozhodování
# --------------------------------------------------------------------------- #


def test_honeypot_je_v_zakazanych_kanalech():
    cfg = SimpleNamespace(honeypot_channel_id=HONEYPOT)
    assert forbidden_channel_ids(cfg) == {HONEYPOT}


def test_nenastaveny_honeypot_nezakazuje_nic():
    """Nula znamená „nemáme past“, ne „kanál číslo nula je past“."""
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
    """Cog bez `bot.config` nesmí spadnout uprostřed odesílání zprávy."""
    assert refuse_and_log(JINY_KANAL, None, kdo="test") is False


# --------------------------------------------------------------------------- #
# Globální stráž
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
    """Vlákno má vlastní ID, ale je to pořád past — rozhoduje `parent_id`."""
    vlakno = _FakeMessageable(123456789, parent_id=HONEYPOT)
    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, vlakno)
    assert vlakno.sent == []


@pytest.mark.asyncio
async def test_chyba_neni_httpexception(guarded):
    """
    Půlka bota odchytává `discord.HTTPException` jako „Discord má výpadek“.
    Kdyby z toho ForbiddenChannelError dědil, ticho by spolklo právě ten případ,
    kvůli kterému stráž existuje.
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
    Tohle je důvod, proč povolení drží ContextVar a ne obyčejný příznak.

    Bot běží na asyncio: kdyby povolení bylo globální, stačilo by, aby honeypot
    cog zrovna překresloval panel, a jakákoli jiná korutina by v tu chvíli
    prošla do pasti taky.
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
    ID pasti se edituje z webu. Stráž si ho proto nesmí zapamatovat při startu —
    jinak by po přenastavení kanálu chránila starý a nový nechala otevřený.
    """
    novy = 424242
    ch = _FakeMessageable(novy)
    await _send(guarded, ch)  # zatím to není past
    assert len(ch.sent) == 1

    guarded.cfg.honeypot_channel_id = novy

    with pytest.raises(ForbiddenChannelError):
        await _send(guarded, _FakeMessageable(novy))
    # a starý honeypot už chráněný není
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
# Interakce (slash příkazy, tlačítka)
# --------------------------------------------------------------------------- #


class _FakeInteraction:
    def __init__(self, channel_id, parent_id=None):
        self.channel_id = channel_id
        self.channel = SimpleNamespace(id=channel_id, parent_id=parent_id)


@pytest.fixture
def interakce():
    """
    Stráž nad odpověďmi na interakce, s podstrčenými originály.

    Odpovědi na slash příkazy nejdou přes `Messageable.send` — míří rovnou na
    endpoint interakce. Bez tohohle by stačilo napsat v pasti `/help` a bot by
    do ní veřejně odpověděl.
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
    """Vynucení se nesmí rozlézt na zbytek serveru."""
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
    Nejzrádnější případ. Defer rozhoduje o viditelnosti všeho, co přijde po něm;
    když se propásne, followup skončí veřejně v pasti a nedá se to vzít zpět.
    """
    resp = SimpleNamespace(_parent=_FakeInteraction(HONEYPOT))
    await interakce.defer(resp)
    assert interakce.zaznam[-1]["ephemeral"] is True

    # Followup webhook nenese ID kanálu — rozhodnutí se sem musí donést z deferu.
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
    """Stráž nesmí přepsat rozhodnutí, které volající udělal sám."""
    resp = SimpleNamespace(_parent=_FakeInteraction(JINY_KANAL))
    await interakce.response(resp, "ahoj", ephemeral=True)
    assert interakce.zaznam[-1]["ephemeral"] is True


def test_instalace_je_idempotentni():
    """Dvojí instalace by stráž navrstvila na sebe a logovala každý pokus dvakrát."""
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
