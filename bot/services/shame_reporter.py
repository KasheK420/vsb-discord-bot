# bot/services/shame_reporter.py
#
# Renders one of OUR moderation actions into the Hall of Shame channel, styled
# to sit naturally beside Discord's own AutoMod alerts.
#
# What this can and cannot be
# ---------------------------
# Discord's AutoMod alert is a SYSTEM message (type 24) carrying the "OFFICIAL"
# badge. No bot can produce either — not through a webhook, not with any
# permission. So this is a deliberate visual echo, not a forgery: same
# information in the same order (who, where, what they wrote, which rule, what
# happened), rendered as a normal bot embed.
#
# That gap is a feature. Anyone reading the channel can tell at a glance which
# entries came from Discord and which from us, while both stay scannable.
#
# This covers the cases AutoMod structurally cannot: the honeypot channel, our
# own spam heuristics, and manual staff actions.
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import discord

logger = logging.getLogger(__name__)

# Colours mirroring the severity ladder used elsewhere in the bot.
CLR_BLOCK = 0xF23F43  # message removed / user banned
CLR_WARN = 0xF0B232  # timeout, warning
CLR_INFO = 0x5865F2  # informational

# Discord truncates hard; keep the quoted content readable but bounded.
MAX_QUOTED_CONTENT = 900


@dataclass(frozen=True)
class ShameAction:
    """One moderation event, in the shape the Hall of Shame renders."""

    actor: discord.abc.User  # who was moderated
    action: str  # "Zpráva smazána", "Timeout 24 h", …
    rule: str  # which rule fired, mirroring AutoMod's "Pravidlo"
    reason: str = ""  # short human explanation
    channel_id: int | None = None  # where it happened
    content: str = ""  # what they wrote
    trigger: str = ""  # the specific keyword/signal, if any
    severity: str = "block"  # block | warn | info
    moderator: Any = None  # set for manual actions; anything with ``.mention``
    # An action that says something about the account, not the person; typically
    # the honeypot. It changes the whole tone of the entry from "this person broke
    # the rules" to "this account is probably compromised, beware of what it sends".
    likely_compromised: bool = False


def _colour(severity: str) -> int:
    return {"block": CLR_BLOCK, "warn": CLR_WARN}.get(severity, CLR_INFO)


def quote_content(text: str, limit: int = MAX_QUOTED_CONTENT) -> str:
    """
    Render the offending message as a blockquote, like AutoMod does.

    Every line is prefixed so a multi-line message cannot break out of the
    quote, and any existing backticks are neutralised — a crafted message must
    not be able to inject formatting into a moderation record.
    """
    text = (text or "").strip()
    if not text:
        return "> *(bez textu — příloha nebo embed)*"
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    safe = text.replace("```", "`​``")
    return "\n".join(f"> {line}" if line else ">" for line in safe.splitlines())


def build_embed(event: ShameAction) -> discord.Embed:
    """
    Build the Hall of Shame entry.

    Field order deliberately matches AutoMod's: the quoted message first, then
    the trigger, then the rule, then the action — so the two sit side by side in
    the channel without the eye having to re-learn the layout.

    ``likely_compromised`` changes the tone, not the content. The facts stay the
    same and so does the field order; only what happened is named differently.
    See ``_build_compromised_embed`` for details.
    """
    if event.likely_compromised:
        return _build_compromised_embed(event)

    # Manual and audit-log actions have no message to quote; the old
    # "(bez textu — příloha nebo embed)" placeholder would be misleading there.
    embed = discord.Embed(
        description=quote_content(event.content) if (event.content or "").strip() else None,
        color=_colour(event.severity),
    )
    embed.set_author(
        name=f"{event.actor} — zásah moderace",
        icon_url=event.actor.display_avatar.url if hasattr(event.actor, "display_avatar") else None,
    )

    where = f"<#{event.channel_id}>" if event.channel_id else "—"
    embed.add_field(name="Kanál", value=where, inline=True)
    embed.add_field(name="Uživatel", value=f"{event.actor.mention}", inline=True)
    if event.trigger:
        embed.add_field(name="Klíčové slovo", value=f"`{event.trigger[:80]}`", inline=True)

    embed.add_field(name="Pravidlo", value=event.rule, inline=False)
    embed.add_field(name="Akce", value=f"**{event.action}**", inline=True)
    if event.moderator is not None:
        embed.add_field(name="Provedl", value=event.moderator.mention, inline=True)
    if event.reason:
        embed.add_field(name="Důvod", value=event.reason[:1000], inline=False)

    # Says plainly this is us, not Discord — the one thing the layout can't.
    embed.set_footer(text=f"VŠB Bot • moderace • ID {event.actor.id}")
    return embed


def _build_compromise_note() -> str:
    """What a casual reader of the channel should take away from such an entry."""
    return (
        "Tenhle účet se choval jako **napadený** — rozeslal zprávu do místnosti, "
        "kam nikdo dobrovolně nepíše. Tak se chová malware nebo někdo cizí, kdo "
        "se do účtu dostal.\n"
        "**Neklikej na nic, co ti od něj přišlo v soukromé zprávě.** Pokud tuhle "
        "osobu znáš, dej jí vědět jinou cestou než přes Discord."
    )


def _build_compromised_embed(event: ShameAction) -> discord.Embed:
    """
    Entry for an account that behaves as if compromised.

    Why a separate layout and not just a different colour: the Hall of Shame is
    read by people who have never heard of the honeypot, and the default layout
    reads as an accusation: „zásah moderace“, „Pravidlo“, „Důvod“. For a stolen
    account it describes what happened *to its owner*, not what they did.
    Pillorying the victim is wrong in itself, and it also wastes the useful part:
    others should take away "don't touch anything it sends you in DMs".

    The message content stays quoted. It is the only thing in the whole entry by
    which others can recognise **the same scam** in their own inbox.
    """
    embed = discord.Embed(
        description=("**Co účet rozeslal:**\n" + quote_content(event.content)),
        # Always orange, even if the action was a ban: red in this channel means
        # "this person is to blame", and blame is not the point here.
        color=CLR_WARN,
    )
    embed.set_author(
        name=f"{event.actor} — účet je pravděpodobně napadený",
        icon_url=event.actor.display_avatar.url if hasattr(event.actor, "display_avatar") else None,
    )

    where = f"<#{event.channel_id}>" if event.channel_id else "—"
    embed.add_field(name="Kde", value=where, inline=True)
    embed.add_field(name="Účet", value=f"{event.actor.mention}", inline=True)

    embed.add_field(name="Co to spustilo", value=event.rule, inline=False)
    embed.add_field(name="Co s tím bot udělal", value=f"**{event.action}**", inline=True)
    if event.moderator is not None:
        embed.add_field(name="Provedl", value=event.moderator.mention, inline=True)
    if event.reason:
        embed.add_field(name="Podrobnosti", value=event.reason[:1000], inline=False)

    embed.add_field(name="💡 Co si z toho odnést", value=_build_compromise_note(), inline=False)
    embed.set_footer(text=f"VŠB Bot • ochrana účtů • ID {event.actor.id}")
    return embed


class ShameReporter:
    """Posts moderation events to the Hall of Shame channel."""

    def __init__(self, bot, channel_id: int):
        self.bot = bot
        self.channel_id = int(channel_id or 0)

    async def report(self, event: ShameAction) -> bool:
        """Post one event. Never raises — a logging failure must not undo a ban."""
        if not self.channel_id:
            return False
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException as e:
                logger.warning("[Shame] kanál %s nedostupný: %s", self.channel_id, e)
                return False
        if not isinstance(channel, discord.abc.Messageable):
            return False
        try:
            await channel.send(embed=build_embed(event))
            return True
        except discord.HTTPException as e:
            logger.warning("[Shame] odeslání selhalo: %s", e)
            return False


_reporter: ShameReporter | None = None


def get_shame_reporter() -> ShameReporter | None:
    return _reporter


def set_shame_reporter(reporter: ShameReporter) -> None:
    global _reporter
    _reporter = reporter
