# bot/cogs/ticket_cog.py
#
# SUPPORT TICKET system for the VŠB Discord (Czech community).
#
#   * /ticket panel  (staff) — posts an embed with an "Otevřít ticket" button into
#     the current channel. The button is a PERSISTENT view (custom_id "ticket:open")
#     so it survives bot restarts.
#   * Clicking the button opens a PRIVATE thread visible only to the opener + staff,
#     stores the ticket in the DB (state=open), and posts an in-ticket control panel
#     with staff buttons "Převzít" (claim) and "Zavřít" (close).
#   * "Zavřít" / `/ticket close` archives the thread, sets state=closed and (if a log
#     channel is configured) writes a short transcript/audit line there.
#   * /ticket list (staff) — lists currently open/claimed tickets.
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

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.ticket_queries import (
    MAX_OPEN_TICKETS_PER_USER,
    TicketQueries,
    can_open_new_ticket,
    is_staff,
)

logger = logging.getLogger(__name__)

# Jednotná paleta embedů (sdílená konvence napříč cogy).
CLR_INFO = 0x3498DB
CLR_BRAND = 0x1ABC9C
CLR_NEUTRAL = 0x95A5A6

OPEN_BUTTON_ID = "ticket:open"
CLAIM_BUTTON_ID = "ticket:claim"
CLOSE_BUTTON_ID = "ticket:close"
REOPEN_BUTTON_ID = "ticket:reopen"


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
# Persistent views
# --------------------------------------------------------------------------- #


class OpenTicketView(discord.ui.View):
    """Persistent panel view with a single 'Otevřít ticket' button."""

    def __init__(self, cog: TicketCog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Otevřít ticket",
        style=discord.ButtonStyle.primary,
        emoji="🎫",
        custom_id=OPEN_BUTTON_ID,
    )
    async def open_ticket(self, interaction: Interaction, button: discord.ui.Button):
        await self.cog.handle_open(interaction)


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

    group = app_commands.Group(name="ticket", description="Support tickety")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)

    async def cog_load(self):
        """Ensure schema, re-register persistent views, register the slash group."""
        if database_service.pool is not None:
            try:
                await TicketQueries.ensure_schema(database_service.pool)
            except Exception as e:
                logger.warning(f"Ticket schema init failed: {e}")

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
            # central sync handled once in main._sync_app_commands
        except Exception as e:
            logger.warning(f"Ticket group registration: {e}")

    # ----------------------------------------------------------------- #
    # Listeners
    # ----------------------------------------------------------------- #

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        """If a ticket thread is deleted manually (or by Discord), close its DB
        row so the opener is no longer blocked by the one-open-ticket limit."""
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

    async def handle_open(self, interaction: Interaction):
        """Open button: create a private thread + DB row, enforce the 1-ticket limit."""
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tickety lze otevřít jen na serveru.", ephemeral=True
            )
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

        # Limit: one open ticket per user.
        open_count = await TicketQueries.count_open_for_user(
            pool, guild_id=guild.id, opener_id=interaction.user.id
        )
        if not can_open_new_ticket(open_count, MAX_OPEN_TICKETS_PER_USER):
            return await interaction.response.send_message(
                "Už máš otevřený ticket. Nejdřív ho prosím zavři, než otevřeš nový.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        # Create a private thread (visible to opener + staff; not in the public list).
        try:
            thread = await channel.create_thread(
                name=f"ticket-{interaction.user.name}"[:90],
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
        )
        if row is None:
            # Lost a race against the partial-unique index -> user already has one.
            try:
                await thread.delete()
            except discord.HTTPException:
                pass
            return await interaction.followup.send(
                "Už máš otevřený ticket. Nejdřív ho prosím zavři.", ephemeral=True
            )

        # Add the opener to the private thread and post the control panel.
        try:
            await thread.add_user(interaction.user)
        except discord.HTTPException:
            pass

        staff_mentions = self._staff_mentions(guild)
        embed = discord.Embed(
            title="🎫 Nový support ticket",
            description=(
                f"Ahoj {interaction.user.mention}! Popiš prosím svůj problém a člen "
                f"týmu se ti co nejdřív ozve.\n\n"
                f"Ticket můžeš kdykoliv zavřít tlačítkem **Zavřít** nebo příkazem "
                f"`/ticket close`."
            ),
            color=CLR_INFO,
            timestamp=discord.utils.utcnow(),
        )
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.set_footer(text=f"VŠB Discord • Ticket #{row['id']}")
        try:
            await thread.send(
                content=staff_mentions or None,
                embed=embed,
                view=TicketControlView(self),
            )
        except discord.HTTPException as e:
            logger.warning(f"Ticket control panel send failed: {e}")

        await TicketQueries.add_message(
            pool,
            ticket_id=int(row["id"]),
            author_id=interaction.user.id,
            content="ticket opened",
            kind="open",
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

    @group.command(name="panel", description="Pošle do kanálu panel pro otevírání ticketů (tým)")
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
        embed = discord.Embed(
            title="🎫 Potřebuješ pomoc?",
            description=(
                "Klikni na tlačítko níže a otevře se ti **soukromý ticket**, který "
                "vidíš jen ty a tým. Popiš svůj problém a my se ti ozveme.\n\n"
                "Naráz můžeš mít otevřený jen jeden ticket."
            ),
            color=CLR_BRAND,
        )
        if interaction.guild and interaction.guild.icon:
            embed.set_thumbnail(url=interaction.guild.icon.url)
        embed.set_footer(text="VŠB Discord • Tickety")
        await channel.send(embed=embed, view=OpenTicketView(self))
        await interaction.response.send_message(
            f"Panel pro tickety byl odeslán do {channel.mention}. ✅", ephemeral=True
        )

    @group.command(name="close", description="Zavře aktuální ticket")
    async def close_cmd(self, interaction: Interaction):
        await self.handle_close(interaction)

    @group.command(name="reopen", description="Znovu otevře zavřený ticket (tým)")
    async def reopen_cmd(self, interaction: Interaction):
        await self.handle_reopen(interaction)

    @group.command(name="list", description="Vypíše otevřené tickety (tým)")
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
