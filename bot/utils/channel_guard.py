# bot/utils/channel_guard.py
#
# Kanály, do kterých bot nikdy nesmí napsat.
#
# Jde o **honeypot** — nástražnou místnost, kde platí jediné pravidlo: kdo sem
# napíše, dostane trest. Zpráva od bota tam nemá co dělat ze dvou důvodů. Za
# prvé kalí signál: kanál má být prázdný až na jedno varování, aby bylo na první
# pohled zřejmé, že se sem nepíše. Za druhé jde bota použít jako nástroj — kdo
# ho přiměje tam něco poslat, vyrobí v pasti šum, ve kterém se skutečné zásahy
# ztratí.
#
# Proč globální stráž, a ne kontrola u každého odeslání
# -----------------------------------------------------
# Kontrola u volajícího chrání jen místa, která někdo našel. Hrozba přitom
# nepřichází z příkazů, ale z **konfigurace**: uvítací zprávy, reakce na klíčová
# slova, plánované zprávy i publikace panelů berou ID kanálu z `bot_config`,
# který se edituje z webu. Kdo tam nastaví honeypot — omylem nebo schválně —
# začne tam bot psát a žádná kontrola u příkazu to nezachytí.
#
# V discord.py mají všechny typy kanálů (TextChannel, Thread, DMChannel…)
# společného předka `discord.abc.Messageable` a `send()` po něm dědí. Obalením
# téhle jediné metody vzniká hrdlo, kterým **musí** projít každé odeslání
# v procesu, včetně kódu, který teprve vznikne.
#
# Vlákna se počítají taky: vlákno založené v pasti má vlastní ID, ale
# `parent_id` ukazuje na past a jde o stejné místo.
#
# Jediná výjimka je stojící varovný panel. Průchod je vázaný na `contextvars`,
# takže platí přesně pro jeden blok kódu a nepropíše se do souběžných úloh —
# kdo ho chce, musí napsat `async with allow_honeypot_panel():`, což nejde
# udělat omylem.
from __future__ import annotations

import contextlib
import contextvars
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Důvod, který smí projít stráží. Používá ho výhradně honeypot_cog při
#: publikaci a aktualizaci svého jediného varovného panelu.
HONEYPOT_PANEL_REASON = "honeypot-warning-panel"

#: Povolení platné pro aktuální úlohu: dvojice (důvod, identita úlohy).
#:
#: ContextVar, a ne globální proměnná, protože bot běží na asyncio — globální
#: příznak nastavený v jedné korutině by platil i pro souběžné odesílání odjinud
#: a stráž by šla obejít náhodou.
#:
#: Identita úlohy je tam navíc kvůli tomu, že `asyncio.create_task()` aktuální
#: context **kopíruje**. Bez ní by si každá úloha spuštěná uvnitř povoleného
#: bloku povolení odnesla s sebou a držela ho, jak dlouho by běžela. S ní platí
#: povolení přesně pro ten jeden blok kódu, který si o něj řekl.
_allowed_reason: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "channel_guard_allowed_reason", default=None
)


def _task_identity() -> int:
    """Identita běžící úlohy; 0 mimo asyncio (v praxi jen v testech)."""
    try:
        import asyncio

        task = asyncio.current_task()
    except RuntimeError:
        return 0
    return id(task) if task is not None else 0


def _panel_allowed_here() -> bool:
    """Platí povolení pro varovný panel *v téhle* úloze?"""
    current = _allowed_reason.get()
    if current is None:
        return False
    reason, owner = current
    return reason == HONEYPOT_PANEL_REASON and owner == _task_identity()


#: Kolikrát stráž něco zastavila, podle kanálu. Čte to `/honeypot status`;
#: nenulová hodnota znamená, že se někdo — nebo něco v konfiguraci — pokusil do
#: pasti psát, a stojí za to zjistit co.
_blocked: dict[int, int] = {}

#: Interakce v pasti, jejíž odpověď se má držet soukromá. Nese identitu úlohy ze
#: stejného důvodu jako `_allowed_reason` — příznak platí pro obsluhu jednoho
#: příkazu, ne pro cokoli, co se v mezičase spustí vedle.
_force_ephemeral: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "channel_guard_force_ephemeral", default=None
)

#: Aby šlo instalovat opakovaně (reload cogů, testy) bez vrstvení obalů.
_installed = False
_original_send: Any = None
_original_response_send: Any = None
_original_defer: Any = None
_original_webhook_send: Any = None


# --------------------------------------------------------------------------- #
# Čisté rozhodování (bez Discordu — testováno v tests/test_channel_guard.py)
# --------------------------------------------------------------------------- #


def forbidden_channel_ids(config) -> set[int]:
    """ID kanálů, kam bot nesmí posílat. Čistá funkce.

    Dnes jen honeypot; návratový typ je množina, aby šlo přidat další (archiv,
    read-only oznámení) bez zásahu do volajících.
    """
    out: set[int] = set()
    try:
        hp = int(getattr(config, "honeypot_channel_id", 0) or 0)
        if hp > 0:
            out.add(hp)
    except (TypeError, ValueError):
        pass
    return out


def may_send_to(channel_id: int | None, config, *, reason: str | None = None) -> bool:
    """Smí bot poslat zprávu do tohohle kanálu?

    ``reason=HONEYPOT_PANEL_REASON`` je jediná cesta, jak stráž obejít, a je
    vyhrazená pro stojící varovný panel.
    """
    if channel_id is None:
        return True
    if reason == HONEYPOT_PANEL_REASON:
        return True
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return True
    return cid not in forbidden_channel_ids(config)


def refuse_and_log(channel_id: int | None, config, *, kdo: str) -> bool:
    """Vrátí ``True`` a zaloguje, když se do zakázaného kanálu psát nemá.

    Volající pak jen udělá ``return``. Používá se tam, kde jde uživateli říct
    srozumitelné „tohle nejde“ — globální stráž níž zprávu zastaví tak jako tak,
    ale bez vysvětlení.

    Logujeme na WARNING: pokus napsat do pasti znamená buď špatnou konfiguraci
    z webu, nebo někoho, kdo to zkouší. Obojí chce vidět člověk.
    """
    if may_send_to(channel_id, config):
        return False
    _note_blocked(channel_id)
    logger.warning(
        "[ChannelGuard] %s se pokusil poslat zprávu do zakázaného kanálu %s — zablokováno",
        kdo,
        channel_id,
    )
    return True


def _note_blocked(channel_id: int | None) -> None:
    if channel_id is None:
        return
    with contextlib.suppress(TypeError, ValueError):
        cid = int(channel_id)
        _blocked[cid] = _blocked.get(cid, 0) + 1


def blocked_counts() -> dict[int, int]:
    """Kopie čítače zastavených odeslání, podle kanálu."""
    return dict(_blocked)


# --------------------------------------------------------------------------- #
# Povolená výjimka
# --------------------------------------------------------------------------- #


@contextlib.asynccontextmanager
async def allow_honeypot_panel():
    """Uvnitř tohohle bloku smí bot do pasti poslat varovný panel.

    Použití je záměrně upovídané, aby bylo v kódu vidět. Token se vrací zpět,
    takže vnořené použití ani výjimka povolení nenechají viset.

    Povolení platí jen pro úlohu, která si o něj řekla. Úloha spuštěná uvnitř
    bloku ho **nezdědí** — viz komentář u `_allowed_reason`.
    """
    token = _allowed_reason.set((HONEYPOT_PANEL_REASON, _task_identity()))
    try:
        yield
    finally:
        _allowed_reason.reset(token)


# --------------------------------------------------------------------------- #
# Globální stráž nad discord.abc.Messageable.send
# --------------------------------------------------------------------------- #


def _channel_ids_of(messageable: Any) -> tuple[int | None, int | None]:
    """(vlastní ID, ID rodiče) pro cokoli, na co lze zavolat ``send``.

    ``Messageable`` samo o sobě ID nemá — u DM je až na navázaném kanálu, který
    se vytvoří líně. Nemá smysl kvůli tomu čekat: DM nikdy není past, takže
    ``(None, None)`` správně znamená „pusť dál“.
    """
    cid = getattr(messageable, "id", None)
    parent = getattr(messageable, "parent_id", None)
    return (cid if isinstance(cid, int) else None, parent if isinstance(parent, int) else None)


def interaction_channel_ids(interaction: Any) -> tuple[int | None, int | None]:
    """(ID kanálu, ID rodiče) pro interakci — kam by odpověď dopadla."""
    cid = getattr(interaction, "channel_id", None)
    channel = getattr(interaction, "channel", None)
    parent = getattr(channel, "parent_id", None)
    return (cid if isinstance(cid, int) else None, parent if isinstance(parent, int) else None)


def is_forbidden_interaction(interaction: Any, config) -> bool:
    """Dopadla by veřejná odpověď na tuhle interakci do pasti?"""
    cid, parent = interaction_channel_ids(interaction)
    forbidden = forbidden_channel_ids(config)
    if not forbidden:
        return False
    return cid in forbidden or (parent is not None and parent in forbidden)


def install_global_guard(bot) -> bool:
    """Zavře všechny cesty, kterými se dá do pasti něco napsat. Idempotentní.

    Config se čte až při odeslání, ne teď: hodnota `honeypot_channel_id` se dá
    změnit za běhu z webu a stráž musí sledovat aktuální stav, ne ten při startu.

    Hlídají se dvě různé cesty, protože Discord má dvě různá API:

    * ``Messageable.send`` — obyčejné zprávy. Zakázané kanály **odmítne**.
    * odpovědi na interakce (slash příkazy, tlačítka) — ty ``Messageable.send``
      neprocházejí, jdou přímo na endpoint interakce. Tady odmítnutí nedává
      smysl: uživateli by zůstalo viset „aplikace neodpověděla“ a nikdo by se
      nedozvěděl proč. Místo toho se odpověď **vynutí jako ephemeral** — bot
      odpoví jen tomu, kdo se ptal, a do kanálu nepadne nic.
    """
    global _installed, _original_send, _original_response_send, _original_defer
    global _original_webhook_send

    import discord

    if _installed:
        return False

    def _forbidden_here(cid: int | None, parent: int | None) -> bool:
        cfg = getattr(bot, "config", None)
        forbidden = forbidden_channel_ids(cfg)
        if not forbidden:
            return False
        return cid in forbidden or (parent is not None and parent in forbidden)

    # ---- 1) obyčejné zprávy ----

    original = discord.abc.Messageable.send
    _original_send = original

    async def guarded_send(self, *args, **kwargs):
        cid, parent = _channel_ids_of(self)
        if cid is not None and _forbidden_here(cid, parent) and not _panel_allowed_here():
            _note_blocked(cid)
            logger.warning(
                "[ChannelGuard] ZASTAVENO odeslání do nástražné místnosti "
                "(kanál %s, rodič %s). Někdo nebo něco se pokusilo bota "
                "donutit psát do pasti.",
                cid,
                parent,
            )
            raise ForbiddenChannelError(cid)
        return await original(self, *args, **kwargs)

    discord.abc.Messageable.send = guarded_send  # type: ignore[method-assign]

    # ---- 2) odpovědi na interakce ----

    _original_response_send = discord.InteractionResponse.send_message
    _original_defer = discord.InteractionResponse.defer
    _original_webhook_send = discord.Webhook.send

    def _mark_and_log(cid: int | None, co: str) -> None:
        _note_blocked(cid)
        _force_ephemeral.set(_task_identity())
        logger.warning(
            "[ChannelGuard] %s v nástražné místnosti (kanál %s) — vynuceno "
            "ephemeral, do kanálu nic nepadne.",
            co,
            cid,
        )

    async def guarded_response_send(self, *args, **kwargs):
        cid, parent = interaction_channel_ids(getattr(self, "_parent", None))
        if _forbidden_here(cid, parent) and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
            _mark_and_log(cid, "odpověď na interakci")
        return await _original_response_send(self, *args, **kwargs)

    async def guarded_defer(self, *args, **kwargs):
        # Defer rozhoduje o viditelnosti *všeho*, co přijde po něm. Když se tady
        # nevynutí ephemeral, followup skončí veřejně v pasti a už s tím nikdo
        # nic neudělá.
        #
        # U tlačítek a modalů bez ``thinking=True`` discord.py ``ephemeral``
        # zahodí (viz InteractionResponse.defer) — nic se tím nerozbije, jen to
        # samo o sobě nestačí. Proto se nastavuje i příznak níž: ten se donese
        # do followupu, který na takové defer navazuje, a zafunguje tam.
        cid, parent = interaction_channel_ids(getattr(self, "_parent", None))
        if _forbidden_here(cid, parent) and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
            _mark_and_log(cid, "defer interakce")
        return await _original_defer(self, *args, **kwargs)

    async def guarded_webhook_send(self, *args, **kwargs):
        # Followup webhook interakce nenese ID kanálu (discord.py ho staví jen
        # z application_id a tokenu), takže se nedá zeptat „kam to půjde“.
        # Rozhodnutí ale padlo dřív v téže úloze — v send_message nebo v defer —
        # a příznak se sem donese s ní.
        if _force_ephemeral.get() == _task_identity() and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
        return await _original_webhook_send(self, *args, **kwargs)

    discord.InteractionResponse.send_message = guarded_response_send  # type: ignore[method-assign]
    discord.InteractionResponse.defer = guarded_defer  # type: ignore[method-assign]
    discord.Webhook.send = guarded_webhook_send  # type: ignore[method-assign]

    _installed = True
    logger.info(
        "[ChannelGuard] globální stráž nainstalována (Messageable.send, "
        "InteractionResponse.send_message/defer, Webhook.send)"
    )
    return True


def uninstall_global_guard() -> None:
    """Vrátí původní metody. Existuje kvůli testům, ne kvůli provozu."""
    global _installed, _original_send, _original_response_send, _original_defer
    global _original_webhook_send

    import discord

    if not _installed:
        return
    if _original_send is not None:
        discord.abc.Messageable.send = _original_send  # type: ignore[method-assign]
    if _original_response_send is not None:
        discord.InteractionResponse.send_message = (  # type: ignore[method-assign]
            _original_response_send
        )
    if _original_defer is not None:
        discord.InteractionResponse.defer = _original_defer  # type: ignore[method-assign]
    if _original_webhook_send is not None:
        discord.Webhook.send = _original_webhook_send  # type: ignore[method-assign]
    _installed = False
    _original_send = None
    _original_response_send = None
    _original_defer = None
    _original_webhook_send = None


class ForbiddenChannelError(RuntimeError):
    """Odeslání do zakázaného kanálu.

    Dědí z ``RuntimeError``, ne z ``discord.HTTPException``: volající, kteří
    odchytávají ``HTTPException``, řeší výpadky Discordu a tuhle situaci by
    spolkli jako přechodnou chybu. Tohle přechodné není a má být vidět.
    """

    def __init__(self, channel_id: int):
        self.channel_id = channel_id
        super().__init__(f"Kanál {channel_id} je nástražná místnost — bot do něj nesmí psát.")
