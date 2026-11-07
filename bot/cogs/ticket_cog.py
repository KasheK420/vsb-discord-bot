# bot/cogs/ticket_cog.py
#
# SUPPORT TICKET system for the VŠB Discord (Czech community).
#
#   * /ticket-admin panel  (staff) — posts an embed with an "Otevřít ticket" button into
#     the current channel. The button is a PERSISTENT view (custom_id "ticket:open")
#     so it survives bot restarts.
#   * Clicking the button opens a PRIVATE thread visible only to the opener + staff,
#     stores the ticket in the DB (state=open), and posts an in-ticket control panel
#     with staff buttons "Převzít" (claim) and "Zavřít" (close).
#   * "Zavřít" / `/ticket close` archives the thread, sets state=closed and (if a log
#     channel is configured) writes a short transcript/audit line there.
#   * /ticket-admin list (staff) — lists currently open/claimed tickets.
#
# Limit: a user may hold only ONE open ticket at a time (enforced both by a DB
# partial-unique index and by an explicit count check for a friendly message).
#
# Persistence model: the panel button and the in-ticket control buttons use stable
# custom_ids, so on cog_load we re-register a single persistent OpenTicketView and a
# TicketControlView via bot.add_view — old messages keep working after a reboot.
#
# This cog only adds NEW files. Central app-command sync stays in main.py; here we
# only tree.add_command(group, guild=...).
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass
from typing import Any

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.ticket_queries import (
    MAX_OPEN_TICKETS_PER_USER,
    TicketQueries,
    can_open_new_ticket,
    is_staff,
)
from bot.utils.ticket_transcript import (
    KIND_MESSAGE,
    KIND_NOTICE,
    PANEL_NOTICE_LINE,
    TICKETS_DEFAULTS,
    archive_notice,
    build_message_content,
    normalize_tickets_config,
    purge_tombstone,
    should_archive_message,
    truncate_content,
)

logger = logging.getLogger(__name__)

# Unified embed palette (a shared convention across cogs).
CLR_INFO = 0x3498DB
CLR_BRAND = 0x1ABC9C
CLR_NEUTRAL = 0x95A5A6

OPEN_BUTTON_ID = "ticket:open"
CLAIM_BUTTON_ID = "ticket:claim"
CLOSE_BUTTON_ID = "ticket:close"
REOPEN_BUTTON_ID = "ticket:reopen"
CATEGORY_SELECT_ID = "ticket:category"

# Footer marker so the panel can be republished in place instead of piling up
# duplicates — same trick as the standing VSB panels.
PANEL_MARKER = "vsb-ticket-panel-v2"

# The channel the panel lives in. The old Prefect bot's panel sat here until it
# died in October 2025; ours replaces it.
TICKET_CHANNEL_ID = int(os.getenv("TICKET_CHANNEL_ID", "1427381550458343475"))


@dataclass(frozen=True)
class TicketCategory:
    """
    One reason a member might open a ticket.

    Asking for the category up front is what turns a thread that opens with
    "ahoj" into one staff can triage without a round trip.
    """

    key: str
    label: str
    emoji: str
    description: str
    prompt: str  # placeholder text in the form, tailored per category


TICKET_CATEGORIES: tuple[TicketCategory, ...] = (
    TicketCategory(
        key="studium",
        label="Studium a předměty",
        emoji="🎓",
        description="Dotazy ke studiu, zkouškám, předmětům",
        prompt="Který předmět/ročník se toho týká a co potřebuješ vyřešit?",
    ),
    TicketCategory(
        key="technicky",
        label="Technický problém",
        emoji="🔧",
        description="Verifikace, role, bot, Discord",
        prompt="Co nefunguje? Napiš prosím i co jsi už zkusil(a).",
    ),
    TicketCategory(
        key="nahlaseni",
        label="Nahlásit uživatele",
        emoji="🚨",
        description="Porušení pravidel, spam, obtěžování",
        prompt="Koho hlásíš, v jaké místnosti a co se stalo? Přilož odkazy na zprávy.",
    ),
    TicketCategory(
        key="navrh",
        label="Návrh nebo dotaz na tým",
        emoji="💡",
        description="Nápady na zlepšení serveru",
        prompt="Popiš svůj návrh a čemu by pomohl.",
    ),
    TicketCategory(
        key="jine",
        label="Něco jiného",
        emoji="📋",
        description="Cokoli, co se nevešlo výše",
        prompt="Popiš prosím, s čím potřebuješ pomoct.",
    ),
)

CATEGORIES_BY_KEY = {c.key: c for c in TICKET_CATEGORIES}


# --------------------------------------------------------------------------- #
# Helpers (depend on bot.config, used by both the cog and the views)
# --------------------------------------------------------------------------- #


def _staff_role_ids(config) -> list[int]:
    """Configured staff roles allowed to manage tickets (admin / moderator /
    admin-help). Missing attrs default to 0 (ignored by is_staff)."""
    return [
        getattr(config, "admin_role_id", 0),
        getattr(config, "moderator_role_id", 0),
        getattr(config, "admin_help_role_id", 0),
    ]


def _member_is_staff(member: discord.Member, config) -> bool:
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    return is_staff([r.id for r in member.roles], _staff_role_ids(config))


def _log_channel_id(config) -> int:
    return getattr(config, "admin_log_channel_id", 0) or getattr(config, "mod_log_channel_id", 0)


# --------------------------------------------------------------------------- #
# Permission preflight
#
# A ticket is a thread inside the panel's channel, so it inherits that channel's
# overwrites. That makes one mistake invisible and fatal: denying
# SEND_MESSAGES_IN_THREADS leaves the person who opened the ticket unable to say
# anything in it, while the bot reports success and the thread looks fine.
#
# It happened in production — members opened tickets and sat mute in them, and
# staff could not even see the channel. Nothing in the logs said so, because
# nothing had failed. These checks turn that into a loud startup warning.
# --------------------------------------------------------------------------- #


def diagnose_permissions(
    *,
    bot_can_create_private_threads: bool,
    bot_can_send_in_threads: bool,
    bot_can_manage_threads: bool,
    opener_can_view: bool,
    opener_can_send_in_threads: bool,
    opener_can_attach: bool,
    staff_can_view: bool,
    staff_can_send_in_threads: bool,
) -> list[str]:
    """
    Pure: list what is wrong with the ticket channel's permissions.

    Returns human-readable Czech problems, most severe first. Empty list means
    the channel is usable.
    """
    problems: list[str] = []

    if not bot_can_create_private_threads:
        problems.append("Bot nemůže vytvářet privátní vlákna — tickety nepůjdou otevřít vůbec.")
    if not bot_can_send_in_threads:
        problems.append("Bot nemůže psát ve vláknech — ticket vznikne, ale bude prázdný.")

    if not opener_can_view:
        problems.append("Zakladatel ticketu kanál nevidí — tlačítko panelu se mu nezobrazí.")
    if not opener_can_send_in_threads:
        problems.append(
            "Zakladatel ticketu nemůže psát ve vlákně (SEND_MESSAGES_IN_THREADS) — "
            "otevře ticket a bude v něm němý."
        )
    if not opener_can_attach:
        problems.append(
            "Zakladatel ticketu nemůže přikládat soubory — u podpory je snímek "
            "obrazovky často to hlavní."
        )

    if not staff_can_view:
        problems.append("Tým kanál nevidí — o ticketech se nedozví, ani když ho bot označí.")
    if not staff_can_send_in_threads:
        problems.append("Tým nemůže psát ve vláknech — na ticket nedokáže odpovědět.")

    if not bot_can_manage_threads:
        problems.append("Bot nemůže spravovat vlákna — zavírání ticketů selže.")

    return problems


# --------------------------------------------------------------------------- #
# Persistent views
# --------------------------------------------------------------------------- #


class TicketFormModal(discord.ui.Modal):
    """
    The form a member fills in before the thread exists.

    Collecting the subject and description up front is the whole point: without
    it a ticket opens as "ahoj" and staff spend a round trip asking what it is
    about. The category tailors the placeholder so the question is specific.
    """

    def __init__(self, cog: TicketCog, category: TicketCategory):
        super().__init__(title=f"{category.emoji} {category.label}"[:45])
        self.cog = cog
        self.category = category

        self.subject = discord.ui.TextInput(
            label="Předmět",
            placeholder="Stručně — jednou větou",
            max_length=100,
            required=True,
        )
        self.detail = discord.ui.TextInput(
            label="Popis",
            style=discord.TextStyle.paragraph,
            placeholder=category.prompt[:100],
            max_length=1500,
            required=True,
        )
        self.add_item(self.subject)
        self.add_item(self.detail)

    async def on_submit(self, interaction: Interaction):
        await self.cog.handle_open(
            interaction,
            category=self.category,
            subject=str(self.subject.value),
            detail=str(self.detail.value),
        )


class TicketCategorySelect(discord.ui.Select):
    """Category picker on the panel. Choosing one opens the form."""

    def __init__(self, cog: TicketCog):
        self.cog = cog
        super().__init__(
            placeholder="S čím potřebuješ pomoct?",
            min_values=1,
            max_values=1,
            custom_id=CATEGORY_SELECT_ID,
            options=[
                discord.SelectOption(
                    label=c.label, value=c.key, emoji=c.emoji, description=c.description
                )
                for c in TICKET_CATEGORIES
            ],
        )

    async def callback(self, interaction: Interaction):
        category = CATEGORIES_BY_KEY.get(self.values[0])
        if category is None:
            return await interaction.response.send_message(
                "Neznámá kategorie, zkus to prosím znovu.", ephemeral=True
            )
        # Cheap pre-check before showing the form — nothing is more annoying
        # than filling one in and being told you already have a ticket open.
        blocked = await self.cog.blocked_reason(interaction)
        if blocked:
            return await interaction.response.send_message(blocked, ephemeral=True)
        await interaction.response.send_modal(TicketFormModal(self.cog, category))


class OpenTicketView(discord.ui.View):
    """Persistent panel view: category dropdown (+ legacy button)."""

    def __init__(self, cog: TicketCog):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(TicketCategorySelect(cog))

    @discord.ui.button(
        label="Nevím, kam to patří",
        style=discord.ButtonStyle.secondary,
        emoji="🎫",
        custom_id=OPEN_BUTTON_ID,
        row=1,
    )
    async def open_ticket(self, interaction: Interaction, button: discord.ui.Button):
        """Escape hatch, and it keeps any previously published panel working."""
        blocked = await self.cog.blocked_reason(interaction)
        if blocked:
            return await interaction.response.send_message(blocked, ephemeral=True)
        await interaction.response.send_modal(TicketFormModal(self.cog, CATEGORIES_BY_KEY["jine"]))


class TicketControlView(discord.ui.View):
    """Persistent in-ticket control panel: claim + close (staff only)."""

    def __init__(self, cog: TicketCog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Převzít",
        style=discord.ButtonStyle.success,
        emoji="🙋",
        custom_id=CLAIM_BUTTON_ID,
    )
    async def claim(self, interaction: Interaction, button: discord.ui.Button):
        await self.cog.handle_claim(interaction)

    @discord.ui.button(
        label="Zavřít",
        style=discord.ButtonStyle.danger,
        emoji="🔒",
        custom_id=CLOSE_BUTTON_ID,
    )
    async def close(self, interaction: Interaction, button: discord.ui.Button):
        await self.cog.handle_close(interaction)


class TicketReopenView(discord.ui.View):
    """Persistent control shown after a ticket is closed: lets staff reopen it."""

    def __init__(self, cog: TicketCog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Znovu otevřít",
        style=discord.ButtonStyle.secondary,
        emoji="🔓",
        custom_id=REOPEN_BUTTON_ID,
    )
    async def reopen(self, interaction: Interaction, button: discord.ui.Button):
        await self.cog.handle_reopen(interaction)


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class TicketCog(commands.Cog):
    """Support ticket system with persistent buttons and private threads."""

    group = app_commands.Group(name="ticket", description="Support tickets")
    # Discord honours default_permissions only on top-level groups, so staff
    # subcommands live in a sibling group (each still checks _member_is_staff).
    admin_group = app_commands.Group(
        name="ticket-admin",
        description="Support ticket management (staff)",
        default_permissions=discord.Permissions(manage_messages=True),
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        # on_ready fires again after every gateway RESUME; publish once.
        self._panel_published = False

        # ``thread_id -> ticket_id`` for every non-closed ticket. This is the
        # whole reason on_message can afford to exist: see _refresh_thread_cache.
        self._ticket_threads: dict[int, int] = {}
        self._threads_loaded = False

        # Effective `tickets` section of bot_config (archiving + retention).
        self._cfg: dict[str, Any] = normalize_tickets_config({})
        self._cfg_reloads = -1

        self._notice_swept = False

    async def cog_load(self):
        """Ensure schema, re-register persistent views, register the slash group."""
        if database_service.pool is not None:
            try:
                await TicketQueries.ensure_schema(database_service.pool)
            except Exception as e:
                logger.warning(f"Ticket schema init failed: {e}")

        # Archiving + retention are web-editable (contract §9). Registering the
        # section whitelists it for the overlay and mirrors it into effective.*.
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is not None:
                service.register_defaults("tickets", TICKETS_DEFAULTS)
                await service.reload(force=True)
                self._refresh_config()
        except Exception as e:
            logger.warning(f"[Tickets] registrace konfigurace selhala (jedu na výchozím): {e}")

        await self._refresh_thread_cache()

        if not self.purge_loop.is_running():
            self.purge_loop.start()

        # Persistent views (stable custom_ids) — survive restarts.
        try:
            self.bot.add_view(OpenTicketView(self))
            self.bot.add_view(TicketControlView(self))
            self.bot.add_view(TicketReopenView(self))
        except Exception as e:
            logger.warning(f"Ticket view re-registration failed: {e}")

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            self.bot.tree.add_command(self.admin_group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands
        except Exception as e:
            logger.warning(f"Ticket group registration: {e}")

    async def cog_unload(self):
        if self.purge_loop.is_running():
            self.purge_loop.cancel()

    # ----------------------------------------------------------------- #
    # Configuration + the ticket-thread cache
    # ----------------------------------------------------------------- #

    def _refresh_config(self) -> None:
        """Pick up a new `tickets` section if bot_config reloaded. Cheap: an int
        comparison on the hot path, a normalize only when something changed."""
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is None or service.reloads == self._cfg_reloads:
                return
            self._cfg_reloads = service.reloads
            self._cfg = normalize_tickets_config(service.section("tickets"))
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("[Tickets] přenačtení konfigurace selhalo (držím starou): %s", e)

    async def _refresh_thread_cache(self) -> None:
        """
        Load ``thread_id -> ticket_id`` for all non-closed tickets.

        ``on_message`` fires for every message on the server. Asking the
        database "is this channel a ticket?" each time would mean a query per
        message — a few hundred thousand pointless round trips a day for the
        handful that are actually tickets. So the answer lives in memory: this
        fills it at startup, and open/close/reopen/delete keep it honest.
        """
        pool = database_service.pool
        if pool is None:
            return
        try:
            guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0) or None
            self._ticket_threads = await TicketQueries.open_thread_map(pool, guild_id=guild_id)
            self._threads_loaded = True
            logger.info("[Tickets] v paměti %d otevřených ticketů", len(self._ticket_threads))
        except Exception as e:
            # Not fatal, but it does mean nothing gets archived until it works —
            # on_ready retries, which covers the "DB was still booting" case.
            logger.warning("[Tickets] načtení seznamu ticketových vláken selhalo: %s", e)

    # ----------------------------------------------------------------- #
    # Listeners
    # ----------------------------------------------------------------- #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """
        Archive what is actually said in a ticket.

        Until this listener existed, `support_ticket_messages` held four
        lifecycle rows and nothing else, so "read the ticket on the web" meant
        "open Discord". Stored: text, author, time, and for attachments the
        filename plus link. Not stored: file contents, edits, reactions.

        Everything before the INSERT is in-memory, and it must stay that way —
        this runs on every message the bot sees.
        """
        channel = message.channel
        if not should_archive_message(
            in_guild=message.guild is not None,
            is_thread=isinstance(channel, discord.Thread),
            thread_id=getattr(channel, "id", None),
            known_threads=self._ticket_threads,
            author_is_bot=message.author.bot,
            is_system_message=getattr(message, "type", None)
            not in (None, discord.MessageType.default, discord.MessageType.reply),
        ):
            return

        # Deliberately after the cheap filter: refreshing config is an import
        # plus a call, and 99.9 % of messages never get this far.
        self._refresh_config()
        if not self._cfg["archive_messages"]:
            return

        content = build_message_content(
            message.content,
            [(a.filename, a.url) for a in message.attachments],
            sticker_names=[getattr(s, "name", "") for s in getattr(message, "stickers", ())],
            embed_count=len(message.embeds),
        )
        if content is None:
            # Nothing survived: no text, no attachment, no sticker. Writing an
            # empty row would show up on the web as a lost message.
            return

        pool = database_service.pool
        if pool is None:
            return
        ticket_id = self._ticket_threads.get(channel.id)
        if ticket_id is None:  # pragma: no cover - raced with a close
            return
        try:
            await TicketQueries.add_message(
                pool,
                ticket_id=ticket_id,
                author_id=message.author.id,
                content=content,
                kind=KIND_MESSAGE,
            )
        except Exception as e:
            # A failed transcript write must never break the message pipeline —
            # every other cog's on_message runs independently, but an exception
            # escaping here would still be logged as a bot error on every line
            # somebody types in a ticket.
            logger.debug("[Tickets] zápis zprávy do přepisu selhal: %s", e)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        """If a ticket thread is deleted manually (or by Discord), close its DB
        row so the opener is no longer blocked by the one-open-ticket limit."""
        self._ticket_threads.pop(thread.id, None)
        pool = database_service.pool
        if pool is None:
            return
        try:
            ticket = await TicketQueries.get_by_thread(pool, thread.id)
            if ticket is None or ticket["state"] == "closed":
                return
            row = await TicketQueries.close_by_thread_silent(
                pool, thread_id=thread.id, closed_by=int(ticket["opener_id"])
            )
            if row is not None:
                await TicketQueries.add_message(
                    pool,
                    ticket_id=int(row["id"]),
                    author_id=int(ticket["opener_id"]),
                    content="thread deleted -> auto-closed",
                    kind="close",
                )
        except Exception as e:
            logger.debug(f"on_thread_delete ticket cleanup failed: {e}")

    # ----------------------------------------------------------------- #
    # Button handlers
    # ----------------------------------------------------------------- #

    async def blocked_reason(self, interaction: Interaction) -> str | None:
        """
        Why this user cannot open a ticket right now, or None if they can.

        Checked before the form is shown so nobody types out a description only
        to be told afterwards that they already have one open.
        """
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return "Tickety lze otevřít jen na serveru."
        pool = database_service.pool
        if pool is None:
            return "Databáze je momentálně nedostupná, zkus to prosím později."
        open_count = await TicketQueries.count_open_for_user(
            pool, guild_id=interaction.guild.id, opener_id=interaction.user.id
        )
        if not can_open_new_ticket(open_count, MAX_OPEN_TICKETS_PER_USER):
            return "Už máš otevřený ticket. Nejdřív ho prosím zavři, než otevřeš nový."
        return None

    async def handle_open(
        self,
        interaction: Interaction,
        *,
        category: TicketCategory | None = None,
        subject: str = "",
        detail: str = "",
    ):
        """Form submitted: create the private thread + DB row."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tickety lze otevřít jen na serveru.", ephemeral=True
            )
        # The panel lives in a text channel; the modal interaction carries it.
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message(
                "Ticket nelze otevřít z tohoto kanálu.", ephemeral=True
            )

        pool = database_service.pool
        if pool is None:
            return await interaction.response.send_message(
                "Databáze je momentálně nedostupná, zkus to prosím později.",
                ephemeral=True,
            )

        # Re-check: the pre-form check can go stale while the form is open.
        open_count = await TicketQueries.count_open_for_user(
            pool, guild_id=guild.id, opener_id=interaction.user.id
        )
        if not can_open_new_ticket(open_count, MAX_OPEN_TICKETS_PER_USER):
            return await interaction.response.send_message(
                "Už máš otevřený ticket. Nejdřív ho prosím zavři, než otevřeš nový.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)
        category = category or CATEGORIES_BY_KEY["jine"]

        # Thread name carries the category so staff can triage the list itself.
        try:
            thread = await channel.create_thread(
                name=f"{category.emoji} {interaction.user.name} · {subject or category.label}"[:90],
                type=discord.ChannelType.private_thread,
                invitable=False,
                reason=f"Support ticket pro {interaction.user} ({interaction.user.id})",
            )
        except discord.Forbidden:
            return await interaction.followup.send(
                "Nemám oprávnění vytvořit privátní vlákno v tomto kanálu.",
                ephemeral=True,
            )
        except discord.HTTPException as e:
            logger.warning(f"Ticket thread create failed: {e}")
            return await interaction.followup.send(
                "Vlákno se nepodařilo vytvořit, zkus to prosím znovu.", ephemeral=True
            )

        row = await TicketQueries.create_ticket(
            pool,
            guild_id=guild.id,
            channel_id=channel.id,
            thread_id=thread.id,
            opener_id=interaction.user.id,
            # The column existed but nothing ever wrote to it, so /ticket-admin list
            # showed a wall of indistinguishable rows.
            subject=f"[{category.key}] {subject}"[:250] if subject else f"[{category.key}]",
        )
        if row is None:
            # Lost a race against the partial-unique index -> user already has one.
            with contextlib.suppress(discord.HTTPException):
                await thread.delete()
            return await interaction.followup.send(
                "Už máš otevřený ticket. Nejdřív ho prosím zavři.", ephemeral=True
            )

        # From this moment the thread is a ticket as far as on_message cares.
        # Set BEFORE the first send: the opener can start typing the second the
        # thread appears, and a message lost to a slow embed would be the one
        # message that mattered.
        self._ticket_threads[thread.id] = int(row["id"])

        # Add the opener to the private thread and post the control panel.
        with contextlib.suppress(discord.HTTPException):
            await thread.add_user(interaction.user)

        staff_mentions = self._staff_mentions(guild)
        embed = discord.Embed(
            title=f"{category.emoji} {subject or category.label}"[:250],
            description=(
                f"Ticket od {interaction.user.mention} — člen týmu se ti co nejdřív ozve.\n\n"
                f"Zavřít můžeš tlačítkem **Zavřít** nebo příkazem `/ticket close`."
            ),
            color=CLR_INFO,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Kategorie", value=f"{category.emoji} {category.label}", inline=True)
        if detail:
            embed.add_field(name="Popis", value=detail[:1024], inline=False)
        # This is NOT decoration. Storing someone's private conversation with a
        # moderator without telling them crosses the line, even if it is "just" support.
        # The sentence sits in the thread's first post, so the member sees it before typing.
        self._refresh_config()
        embed.add_field(
            name="🔒 Než začneš psát",
            value=archive_notice(self._cfg["retention_days"])[:1024],
            inline=False,
        )
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.set_footer(text=f"VŠB Discord • Ticket #{row['id']}")
        try:
            # The staff ping must be allowed explicitly: role mentions have been
            # disabled by default since 2026-08-03 (bot/utils/mention_guard.py).
            # Without this a new ticket would be created and the panel would arrive,
            # but nobody would be notified, and the person waiting for help would never know.
            await thread.send(
                content=staff_mentions or None,
                embed=embed,
                view=TicketControlView(self),
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
        except discord.HTTPException as e:
            logger.warning(f"Ticket control panel send failed: {e}")

        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=interaction.user.id,
            content=truncate_content(f"[{category.key}] {subject}\n{detail}"),
            kind="open",
        )
        # Record that the archiving notice was given, so the one-time sweep for older
        # threads skips this ticket and does not send it a second time.
        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=(self.bot.user.id if self.bot.user else 0),
            content=archive_notice(self._cfg["retention_days"]),
            kind=KIND_NOTICE,
        )
        await interaction.followup.send(
            f"Tvůj ticket byl vytvořen: {thread.mention} ✅", ephemeral=True
        )

    async def handle_claim(self, interaction: Interaction):
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tohle jde použít jen na serveru.", ephemeral=True
            )
        if not _member_is_staff(interaction.user, self.bot.config):
            return await interaction.response.send_message(
                "Na převzetí ticketu potřebuješ roli týmu.", ephemeral=True
            )
        pool = database_service.pool
        thread = interaction.channel
        if not isinstance(thread, discord.Thread):
            return await interaction.response.send_message(
                "Tohle jde použít jen uvnitř ticketu.", ephemeral=True
            )
        if pool is None:
            return await interaction.response.send_message(
                "Databáze je nedostupná.", ephemeral=True
            )
        row = await TicketQueries.claim(pool, thread_id=thread.id, staff_id=interaction.user.id)
        if row is None:
            return await interaction.response.send_message(
                "Tento ticket už je převzatý nebo zavřený.", ephemeral=True
            )
        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=interaction.user.id,
            content="ticket claimed",
            kind="claim",
        )
        await interaction.response.send_message(
            f"{interaction.user.mention} převzal/a tento ticket. 🙋"
        )

    async def handle_close(self, interaction: Interaction):
        guild = interaction.guild
        thread = interaction.channel
        if guild is None or not isinstance(thread, discord.Thread):
            return await interaction.response.send_message(
                "Tento příkaz funguje jen uvnitř ticketu.", ephemeral=True
            )
        pool = database_service.pool
        if pool is None:
            return await interaction.response.send_message(
                "Databáze je nedostupná.", ephemeral=True
            )
        ticket = await TicketQueries.get_by_thread(pool, thread.id)
        if ticket is None:
            return await interaction.response.send_message(
                "Tohle vlákno není ticket.", ephemeral=True
            )

        member = interaction.user
        is_opener = member.id == int(ticket["opener_id"])
        is_staff_member = isinstance(member, discord.Member) and _member_is_staff(
            member, self.bot.config
        )
        if not (is_opener or is_staff_member):
            return await interaction.response.send_message(
                "Zavřít ticket může jen jeho zakladatel nebo člen týmu.",
                ephemeral=True,
            )

        row = await TicketQueries.close(pool, thread_id=thread.id, closed_by=member.id)
        if row is None:
            return await interaction.response.send_message(
                "Tento ticket už je zavřený.", ephemeral=True
            )

        # A closed thread is archived and locked, so nobody will post in it again;
        # drop it from memory so the cache does not grow over the server's whole history.
        self._ticket_threads.pop(thread.id, None)

        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=member.id,
            content="ticket closed",
            kind="close",
        )
        await interaction.response.send_message(
            "Ticket byl zavřen. Tým ho může v případě potřeby znovu otevřít. 🔒",
            view=TicketReopenView(self),
        )
        await self._write_transcript(guild, row, closed_by=member)

        # Archive + lock the thread. We post the reopen control BEFORE locking so
        # the message lands; staff can unlock by reopening.
        try:
            await thread.edit(archived=True, locked=True, reason="Ticket uzavřen")
        except discord.HTTPException as e:
            logger.warning(f"Ticket archive failed: {e}")

    async def handle_reopen(self, interaction: Interaction):
        """Reopen a closed ticket (staff only). Unarchives + unlocks the thread."""
        guild = interaction.guild
        thread = interaction.channel
        if guild is None or not isinstance(thread, discord.Thread):
            return await interaction.response.send_message(
                "Tento příkaz funguje jen uvnitř ticketu.", ephemeral=True
            )
        member = interaction.user
        if not (isinstance(member, discord.Member) and _member_is_staff(member, self.bot.config)):
            return await interaction.response.send_message(
                "Znovu otevřít ticket může jen člen týmu.", ephemeral=True
            )
        pool = database_service.pool
        if pool is None:
            return await interaction.response.send_message(
                "Databáze je nedostupná.", ephemeral=True
            )
        ticket = await TicketQueries.get_by_thread(pool, thread.id)
        if ticket is None:
            return await interaction.response.send_message(
                "Tohle vlákno není ticket.", ephemeral=True
            )
        if ticket["state"] != "closed":
            return await interaction.response.send_message(
                "Tento ticket není zavřený.", ephemeral=True
            )

        row = await TicketQueries.reopen(pool, thread_id=thread.id)
        if row is None:
            return await interaction.response.send_message(
                "Ticket se nepodařilo znovu otevřít – zakladatel už má jiný otevřený ticket.",
                ephemeral=True,
            )

        self._ticket_threads[thread.id] = int(row["id"])

        # Unarchive + unlock so people can write again.
        try:
            await thread.edit(archived=False, locked=False, reason="Ticket znovu otevřen")
        except discord.HTTPException as e:
            logger.warning(f"Ticket unarchive failed: {e}")

        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=member.id,
            content="ticket reopened",
            kind="reopen",
        )
        await interaction.response.send_message(
            f"{member.mention} znovu otevřel/a tento ticket. 🔓",
            view=TicketControlView(self),
        )

    # ----------------------------------------------------------------- #
    # Slash commands
    # ----------------------------------------------------------------- #

    @admin_group.command(name="panel", description="Post the ticket-opening panel to this channel")
    async def panel(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member) or not _member_is_staff(
            interaction.user, self.bot.config
        ):
            return await interaction.response.send_message(
                "Na vytvoření panelu potřebuješ roli týmu.", ephemeral=True
            )
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message(
                "Panel lze poslat jen do textového kanálu.", ephemeral=True
            )
        result = await self.publish_panel(channel)
        await interaction.response.send_message(
            f"Panel pro tickety v {channel.mention}: {result}", ephemeral=True
        )

    def build_panel_embed(self, guild: discord.Guild | None) -> discord.Embed:
        embed = discord.Embed(
            title="🎫 Potřebuješ pomoc?",
            description=(
                "Vyber níže, čeho se to týká, a vyplň krátký formulář. "
                "Otevře se ti **soukromé vlákno**, které vidíš jen ty a tým.\n\n"
                "*Pick a category below and fill in the short form — a private "
                "thread will open, visible only to you and the staff.*"
            ),
            color=CLR_BRAND,
        )
        embed.add_field(
            name="S čím pomůžeme",
            value="\n".join(
                f"{c.emoji} **{c.label}** — {c.description}" for c in TICKET_CATEGORIES
            ),
            inline=False,
        )
        embed.add_field(
            name="Dobré vědět",
            value=(
                "• Naráz můžeš mít otevřený **jeden** ticket\n"
                "• Čím konkrétnější popis, tím rychlejší odpověď\n"
                "• Do téhle místnosti se nepíše — použij formulář\n"
                # The notice belongs here, not only in the thread: the decision "I'll
                # write to them" is made here, not after the ticket is opened.
                + PANEL_NOTICE_LINE
            ),
            inline=False,
        )
        if guild and guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text=f"VŠB Discord • Tickety  ·  {PANEL_MARKER}")
        return embed

    async def publish_panel(self, channel: discord.TextChannel) -> str:
        """
        Post the panel, or edit ours in place if it is already there.

        Idempotent via the footer marker, so a redeploy refreshes the panel
        instead of stacking duplicates — the same approach as the standing VSB
        panels.
        """
        embed = self.build_panel_embed(channel.guild)
        try:
            async for msg in channel.history(limit=50, oldest_first=True):
                if (
                    self.bot.user
                    and msg.author.id == self.bot.user.id
                    and msg.embeds
                    and PANEL_MARKER in (msg.embeds[0].footer.text or "")
                ):
                    await msg.edit(embed=embed, view=OpenTicketView(self))
                    return f"aktualizován ({msg.id})"
            sent = await channel.send(embed=embed, view=OpenTicketView(self))
            return f"publikován ({sent.id})"
        except discord.HTTPException as e:
            return f"chyba: {e}"

    @staticmethod
    def _thread_permissions(channel: discord.TextChannel, obj) -> discord.Permissions:
        """
        Permissions as they apply INSIDE a thread of this channel.

        TextChannel.permissions_for() runs _apply_implicit_permissions(), which
        clears attach_files and embed_links whenever send_messages is denied.
        That models the channel correctly and threads incorrectly: we
        deliberately deny send_messages so nobody chats in the ticket channel
        itself, while replies happen in threads under
        send_messages_in_threads, where attachments do work.

        Calling the base implementation skips that clamp (and the voice-permission
        stripping, which is irrelevant here) and answers the question we are
        actually asking.
        """
        return discord.abc.GuildChannel.permissions_for(channel, obj)

    def check_permissions(self, channel: discord.TextChannel) -> list[str]:
        """Run the preflight against the channel's real, resolved permissions."""
        guild = channel.guild
        me = guild.me
        if me is None:
            return ["Bot není členem serveru."]

        bot_perms = self._thread_permissions(channel, me)

        # The opener is a verified student — the role the panel is actually for.
        opener_role = guild.get_role(int(getattr(self.bot.config, "student_role_id", 0) or 0))
        opener = self._thread_permissions(channel, opener_role) if opener_role else None

        # Staff: any configured staff role that exists is good enough.
        staff_perms = []
        for rid in _staff_role_ids(self.bot.config):
            role = guild.get_role(int(rid or 0))
            if role is not None:
                staff_perms.append(self._thread_permissions(channel, role))

        def staff_any(attr: str) -> bool:
            return any(getattr(p, attr) for p in staff_perms) if staff_perms else True

        return diagnose_permissions(
            bot_can_create_private_threads=bot_perms.create_private_threads,
            bot_can_send_in_threads=bot_perms.send_messages_in_threads,
            bot_can_manage_threads=bot_perms.manage_threads,
            opener_can_view=opener.view_channel if opener else True,
            opener_can_send_in_threads=opener.send_messages_in_threads if opener else True,
            opener_can_attach=opener.attach_files if opener else True,
            staff_can_view=staff_any("view_channel"),
            staff_can_send_in_threads=staff_any("send_messages_in_threads"),
        )

    @commands.Cog.listener()
    async def on_ready(self):
        """Keep the ticket panel present and in sync, like the VSB panels."""
        # Second chance for the cache: the database pool may not have been running yet
        # at cog_load. Without this, after an unlucky start not a single message would
        # be recorded, silently, and nobody would notice.
        if not self._threads_loaded:
            await self._refresh_thread_cache()
        if not self._notice_swept:
            self._notice_swept = True
            await self._sweep_archive_notice()

        if self._panel_published or not TICKET_CHANNEL_ID:
            return
        self._panel_published = True
        channel = self.bot.get_channel(TICKET_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            logger.warning("[Tickets] kanál %s není textový/nedostupný", TICKET_CHANNEL_ID)
            return

        problems = self.check_permissions(channel)
        for p in problems:
            logger.error("[Tickets] oprávnění: %s", p)
        if problems and self.embed_logger:
            try:
                from bot.services.logging_service import LogLevel

                await self.embed_logger.log_custom(
                    service="System",
                    title="⚠️ Ticket kanál má vadná oprávnění",
                    description=(
                        f"V <#{channel.id}> něco brání ticketům fungovat. "
                        "Panel se publikoval, ale nemusí být použitelný."
                    ),
                    level=LogLevel.ERROR,
                    fields={f"Problém {i + 1}": p for i, p in enumerate(problems[:6])},
                )
            except Exception as e:
                logger.debug("[Tickets] permission report failed: %s", e)

        logger.info("[Tickets] panel: %s", await self.publish_panel(channel))

    @group.command(name="close", description="Close the current ticket")
    async def close_cmd(self, interaction: Interaction):
        await self.handle_close(interaction)

    @admin_group.command(name="reopen", description="Reopen a closed ticket")
    async def reopen_cmd(self, interaction: Interaction):
        await self.handle_reopen(interaction)

    @admin_group.command(name="list", description="List open tickets")
    async def list_cmd(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member) or not _member_is_staff(
            interaction.user, self.bot.config
        ):
            return await interaction.response.send_message(
                "Na výpis ticketů potřebuješ roli týmu.", ephemeral=True
            )
        guild = interaction.guild
        pool = database_service.pool
        if guild is None or pool is None:
            return await interaction.response.send_message(
                "Databáze je nedostupná.", ephemeral=True
            )
        tickets = await TicketQueries.list_open(pool, guild_id=guild.id, limit=25)
        if not tickets:
            return await interaction.response.send_message(
                "Žádné otevřené tickety. 🎉", ephemeral=True
            )
        lines = []
        for t in tickets:
            state = "převzatý" if t["state"] == "claimed" else "otevřený"
            lines.append(f"• <#{t['thread_id']}> — <@{t['opener_id']}> ({state})")
        embed = discord.Embed(
            title=f"🎫 Otevřené tickety ({len(tickets)})",
            description="\n".join(lines),
            color=CLR_INFO,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_footer(text="VŠB Discord • Tickety")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ----------------------------------------------------------------- #
    # Archiving: the one-off notice + retention
    # ----------------------------------------------------------------- #

    async def _sweep_archive_notice(self) -> None:
        """
        Tell already-open tickets that their conversation is now archived.

        Tickets opened before this feature shipped were promised nothing and
        must not be quietly recorded. Newly-created tickets carry the notice in
        their opening embed; these older ones get a one-off message.

        Idempotent through the database, not through a flag in memory: a
        ``kind='notice'`` row is written after the send, so a restart cannot
        post the same warning twice. If the send works and the row fails, the
        notice repeats next boot — the right way round to be wrong.
        """
        pool = database_service.pool
        if pool is None:
            return
        self._refresh_config()
        try:
            guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0) or None
            pending = await TicketQueries.tickets_missing_notice(pool, guild_id=guild_id, limit=100)
        except Exception as e:
            logger.warning("[Tickets] výběr ticketů bez upozornění selhal: %s", e)
            return
        if not pending:
            return

        text = archive_notice(self._cfg["retention_days"])
        embed = discord.Embed(
            title="🔒 Změna: konverzace v ticketech se ukládá",
            description=text,
            color=CLR_NEUTRAL,
        )
        embed.set_footer(text="VŠB Discord • Tickety")

        sent = 0
        for t in pending:
            thread = self.bot.get_channel(int(t["thread_id"]))
            if not isinstance(thread, discord.Thread) or thread.archived:
                continue
            try:
                await thread.send(embed=embed)
            except discord.HTTPException as e:
                logger.debug("[Tickets] upozornění do vlákna %s neprošlo: %s", t["thread_id"], e)
                continue
            try:
                await TicketQueries.add_message(
                    pool,
                    ticket_id=int(t["id"]),
                    author_id=(self.bot.user.id if self.bot.user else 0),
                    content=text,
                    kind=KIND_NOTICE,
                )
            except Exception as e:
                logger.warning("[Tickets] zápis upozornění selhal (pošle se znovu): %s", e)
            sent += 1
            # Not everything at once: a hundred threads in a row needlessly provokes
            # the rate limit, and nobody is waiting for it.
            await asyncio.sleep(1.0)
        if sent:
            logger.info("[Tickets] upozornění o archivaci odesláno do %d vláken", sent)

    @tasks.loop(hours=24)
    async def purge_loop(self):
        """Daily retention cleanup. Must never crash; it only logs."""
        try:
            self._refresh_config()
            if not self._cfg["purge_enabled"]:
                return
            days = self._cfg["retention_days"]
            purged = await TicketQueries.purge_old_messages(
                database_service.pool,
                retention_days=days,
                tombstone=purge_tombstone(days),
            )
            if purged:
                logger.info(
                    "[Tickets] retence: smazán přepis %d ticketů zavřených před více než %d dny",
                    purged,
                    days,
                )
        except Exception as e:
            logger.error("[Tickets] retenční úklid selhal: %s", e)

    @purge_loop.before_loop
    async def _before_purge(self):
        await self.bot.wait_until_ready()

    # ----------------------------------------------------------------- #
    # Internals
    # ----------------------------------------------------------------- #

    def _staff_mentions(self, guild: discord.Guild) -> str:
        roles = []
        for rid in _staff_role_ids(self.bot.config):
            if rid and (role := guild.get_role(rid)):
                roles.append(role.mention)
        return " ".join(roles)

    async def _write_transcript(
        self, guild: discord.Guild, ticket: dict, *, closed_by: discord.abc.User
    ):
        chan_id = _log_channel_id(self.bot.config)
        if not chan_id:
            return
        channel = guild.get_channel(chan_id)
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            title=f"🔒 Ticket #{ticket['id']} zavřen",
            color=CLR_NEUTRAL,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Zakladatel", value=f"<@{ticket['opener_id']}>", inline=True)
        if ticket.get("claimed_by"):
            embed.add_field(name="Převzal", value=f"<@{ticket['claimed_by']}>", inline=True)
        embed.add_field(name="Zavřel", value=closed_by.mention, inline=True)
        embed.set_footer(text="VŠB Discord • Tickety")
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.warning(f"Ticket transcript send failed: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(TicketCog(bot))
