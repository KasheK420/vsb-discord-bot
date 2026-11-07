# bot/cogs/events_cog.py
#
# Eventy / deadliny pro VŠB komunitu (zkoušky, termíny, akce).
#
# Tým vytvoří event příkazem ``/event-admin create`` s absolutním datem ve formátu
# ``YYYY-MM-DD HH:MM`` (chápáno jako lokální čas Europe/Prague). Bot pošle embed
# s RSVP tlačítky (Půjdu / Nepůjdu / Možná) a živě zobrazuje počty účastníků.
#
# Automatické připomínky (defaultně 24h a 1h předem) řeší background tasks loop,
# který každých 60 s kontroluje "due" připomínky a pinguje účastníky v kanálu
# eventu. Po proběhnutí se event označí jako proběhlý (past) a embed zešedne.
#
# Persistence: tabulky events + event_rsvps (viz events_queries). RSVP tlačítka
# mají statické custom_id ("event_rsvp:<status>"), takže jediný persistent view
# se po restartu znovu naváže na všechny aktivní event zprávy.
from __future__ import annotations

import logging
from datetime import datetime

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.events_queries import EventQueries
from bot.utils.channel_guard import refuse_and_log
from bot.utils.events_logic import (
    DEFAULT_REMINDER_OFFSETS_HOURS,
    RSVP_GOING,
    RSVP_LABELS,
    RSVP_MAYBE,
    RSVP_NOT_GOING,
    RSVP_STATES,
    EventTimeError,
    count_rsvps,
    is_event_past,
    is_reminder_due,
    parse_event_datetime,
    parse_reminder_offsets,
    prague_tz,
    reminder_times,
)

logger = logging.getLogger(__name__)

RSVP_CUSTOM_ID_PREFIX = "event_rsvp"

# Které RSVP stavy se pingují u připomínky.
_PING_STATES = (RSVP_GOING, RSVP_MAYBE)

# Připomínka pinguje účastníky — nikdy ne @everyone/@here/role.
_PING_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)

_EMOJI = {RSVP_GOING: "✅", RSVP_NOT_GOING: "❌", RSVP_MAYBE: "❔"}

# Jednotná paleta embedů (sdílená konvence napříč cogy).
CLR_INFO = 0x3498DB
CLR_NEUTRAL = 0x95A5A6


def _now() -> datetime:
    """Aktuální tz-aware čas v Europe/Prague."""
    return datetime.now(prague_tz())


def _humanize_lead(offset_hours: int) -> str:
    """České 'za …' znění pro libovolný offset připomínky (hodiny → dny)."""
    if offset_hours == 1:
        return "už za hodinu"
    if offset_hours % 24 == 0:
        days = offset_hours // 24
        if days == 1:
            return "za 1 den"
        if 2 <= days <= 4:
            return f"za {days} dny"
        return f"za {days} dní"
    if 2 <= offset_hours <= 4:
        return f"za {offset_hours} hodiny"
    return f"za {offset_hours} hodin"


def _build_event_embed(event: dict, counts: dict[str, int]) -> discord.Embed:
    """Sestaví embed pro event z DB řádku + spočítaných RSVP."""
    start_at: datetime = event["start_at"]
    cancelled = event.get("cancelled")
    past = event.get("past")

    if cancelled:
        color = CLR_NEUTRAL
        title = f"🗓️ {event['title']} (zrušeno)"
    elif past:
        color = CLR_NEUTRAL
        title = f"🗓️ {event['title']} (proběhlo)"
    else:
        color = CLR_INFO
        title = f"🗓️ {event['title']}"

    desc = event.get("description") or "_Bez popisu._"
    emb = discord.Embed(title=title, description=desc, color=color, timestamp=start_at)
    ts = int(start_at.timestamp())
    emb.add_field(name="📅 Kdy", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)
    emb.add_field(
        name=f"{_EMOJI[RSVP_GOING]} {RSVP_LABELS[RSVP_GOING]}",
        value=str(counts.get(RSVP_GOING, 0)),
        inline=True,
    )
    emb.add_field(
        name=f"{_EMOJI[RSVP_NOT_GOING]} {RSVP_LABELS[RSVP_NOT_GOING]}",
        value=str(counts.get(RSVP_NOT_GOING, 0)),
        inline=True,
    )
    emb.add_field(
        name=f"{_EMOJI[RSVP_MAYBE]} {RSVP_LABELS[RSVP_MAYBE]}",
        value=str(counts.get(RSVP_MAYBE, 0)),
        inline=True,
    )
    # Pozn.: footer je čistý text — mention by se nevykreslila, proto jde do pole.
    emb.add_field(name="🙋 Pořádá", value=f"<@{event['author_id']}>", inline=False)
    emb.set_footer(text=f"VŠB Discord • Event #{event['id']}")
    return emb


class EventRSVPView(discord.ui.View):
    """Persistent view se třemi RSVP tlačítky.

    Tlačítka jsou bezstavová vůči konkrétnímu eventu — event se dohledá z
    message_id v okamžiku kliknutí, takže jedna instance obsluhuje všechny
    aktivní event zprávy i po restartu bota.
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _handle(self, itx: Interaction, status: str) -> None:
        pool = database_service.pool
        message_id = itx.message.id if itx.message else None
        if message_id is None:
            return await itx.response.send_message("Nelze určit event.", ephemeral=True)

        event = await EventQueries.get_by_message(pool, message_id)
        if not event or event.get("cancelled") or event.get("past"):
            return await itx.response.send_message("Tento event už není aktivní.", ephemeral=True)

        result = await EventQueries.set_rsvp(pool, int(event["id"]), itx.user.id, status)
        counts = count_rsvps(await EventQueries.rsvps(pool, int(event["id"])))

        # Obnov počty v embedu.
        try:
            if itx.message:
                emb = _build_event_embed(event, counts)
                await itx.message.edit(embed=emb, view=self)
        except Exception as e:
            logger.debug(f"[Events] embed refresh failed: {e}")

        if result == "cleared":
            msg = "➖ RSVP zrušeno."
        else:
            msg = f"{_EMOJI[status]} Zapsáno: **{RSVP_LABELS[status]}**."
        await itx.response.send_message(msg, ephemeral=True)

    @discord.ui.button(
        label=RSVP_LABELS[RSVP_GOING],
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id=f"{RSVP_CUSTOM_ID_PREFIX}:{RSVP_GOING}",
    )
    async def going(self, itx: Interaction, button: discord.ui.Button) -> None:
        await self._handle(itx, RSVP_GOING)

    @discord.ui.button(
        label=RSVP_LABELS[RSVP_NOT_GOING],
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id=f"{RSVP_CUSTOM_ID_PREFIX}:{RSVP_NOT_GOING}",
    )
    async def not_going(self, itx: Interaction, button: discord.ui.Button) -> None:
        await self._handle(itx, RSVP_NOT_GOING)

    @discord.ui.button(
        label=RSVP_LABELS[RSVP_MAYBE],
        emoji="❔",
        style=discord.ButtonStyle.secondary,
        custom_id=f"{RSVP_CUSTOM_ID_PREFIX}:{RSVP_MAYBE}",
    )
    async def maybe(self, itx: Interaction, button: discord.ui.Button) -> None:
        await self._handle(itx, RSVP_MAYBE)


class EventsCog(commands.Cog):
    """Eventy / deadliny: /event list|info|cancel, /event-admin create + připomínky."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)
        self._view = EventRSVPView()

    async def cog_load(self) -> None:
        await EventQueries.ensure_schema(database_service.pool)
        # Re-registrace persistent view, ať tlačítka fungují i po restartu.
        self.bot.add_view(self._view)
        if not self.check_events.is_running():
            self.check_events.start()
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            self.bot.tree.add_command(self.admin_group, guild=guild_obj)
            # centrální sync řeší main._sync_app_commands (žádný sync zde)
        except Exception as e:
            logger.warning(f"[Events] group register: {e}")

    async def cog_unload(self) -> None:
        if self.check_events.is_running():
            self.check_events.cancel()

    group = app_commands.Group(name="event", description="Events, deadlines and dates")
    # Discord honours default_permissions only on top-level groups, so the
    # staff-only create lives in a sibling group (still re-checked in-handler).
    admin_group = app_commands.Group(
        name="event-admin",
        description="Event management (staff)",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    def _is_admin(self, member: discord.Member) -> bool:
        if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
            return True
        return any(r.id == self.admin_role_id for r in getattr(member, "roles", []))

    # ---- /event-admin create -------------------------------------------- #

    @admin_group.command(name="create", description="Create an event/deadline with RSVP buttons")
    @app_commands.rename(
        nazev="name", kdy="when", popis="description", kanal="channel", pripominky="reminders"
    )
    @app_commands.describe(
        nazev="Event name",
        kdy="Date and time as YYYY-MM-DD HH:MM (Europe/Prague time)",
        popis="Optional description",
        kanal="Optional channel to post the event in (default: current)",
        pripominky="Reminders in hours before the event, e.g. '24, 1' (default 24 and 1)",
    )
    async def create(
        self,
        itx: Interaction,
        nazev: str,
        kdy: str,
        popis: str | None = None,
        kanal: discord.TextChannel | None = None,
        pripominky: str | None = None,
    ) -> None:
        # default_permissions can be overridden per server, so keep the
        # in-handler gate as well.
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        try:
            start_at = parse_event_datetime(kdy)
        except EventTimeError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        try:
            reminder_offsets = parse_reminder_offsets(pripominky)
        except EventTimeError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        if is_event_past(start_at, _now()):
            return await itx.response.send_message(
                "⛔ Datum eventu už je v minulosti.", ephemeral=True
            )

        channel = kanal or itx.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return await itx.response.send_message("Nelze určit textový kanál.", ephemeral=True)

        pool = database_service.pool
        event_id = await EventQueries.create(
            pool,
            guild_id=itx.guild_id or 0,
            channel_id=channel.id,
            author_id=itx.user.id,
            title=nazev,
            description=popis,
            start_at=start_at,
            reminder_offsets=reminder_offsets,
        )

        event_row = {
            "id": event_id if event_id is not None else 0,
            "title": nazev,
            "description": popis,
            "start_at": start_at,
            "author_id": itx.user.id,
            "cancelled": False,
            "past": False,
        }
        emb = _build_event_embed(event_row, dict.fromkeys(RSVP_STATES, 0))

        # Kontrola PŘED potvrzením, ať se neohlásí úspěch, který nenastal.
        if refuse_and_log(
            getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Události"
        ):
            return await itx.response.send_message(
                "🚫 Do nástražné místnosti bot nepíše — vyber jiný kanál.", ephemeral=True
            )

        await itx.response.send_message(f"✅ Event vytvořen v {channel.mention}.", ephemeral=True)
        msg = await channel.send(embed=emb, view=self._view)

        if event_id is not None:
            await EventQueries.set_message_id(pool, event_id, msg.id)
        logger.info(f"[Events] created id={event_id} title={nazev!r} start={start_at.isoformat()}")

    # ---- /event list ---------------------------------------------------- #

    @group.command(name="list", description="List upcoming events")
    async def list_events(self, itx: Interaction) -> None:
        pool = database_service.pool
        events = await EventQueries.upcoming(pool, itx.guild_id or 0, limit=20)
        if not events:
            return await itx.response.send_message("Žádné nadcházející eventy. 🙌", ephemeral=True)
        emb = discord.Embed(
            title="🗓️ Nadcházející eventy",
            color=CLR_INFO,
            timestamp=discord.utils.utcnow(),
        )
        for ev in events:
            ts = int(ev["start_at"].timestamp())
            emb.add_field(
                name=f"#{ev['id']} — {ev['title']}",
                value=f"<t:{ts}:F> (<t:{ts}:R>)",
                inline=False,
            )
        emb.set_footer(text="VŠB Discord • Eventy")
        await itx.response.send_message(embed=emb, ephemeral=True)

    # ---- /event info ---------------------------------------------------- #

    @group.command(name="info", description="Show event details by ID")
    @app_commands.describe(id="Event ID (see /event list)")
    async def info(self, itx: Interaction, id: int) -> None:
        pool = database_service.pool
        event = await EventQueries.get(pool, id)
        if not event:
            return await itx.response.send_message("Event nenalezen.", ephemeral=True)
        counts = count_rsvps(await EventQueries.rsvps(pool, id))
        emb = _build_event_embed(event, counts)
        await itx.response.send_message(embed=emb, ephemeral=True)

    # ---- /event cancel -------------------------------------------------- #

    @group.command(name="cancel", description="Cancel an event (author or admin)")
    @app_commands.describe(id="Event ID (see /event list)")
    async def cancel(self, itx: Interaction, id: int) -> None:
        pool = database_service.pool
        is_admin = isinstance(itx.user, discord.Member) and self._is_admin(itx.user)
        result = await EventQueries.cancel(pool, id, requester_id=itx.user.id, is_admin=is_admin)
        if result == "not_found":
            return await itx.response.send_message("Event nenalezen.", ephemeral=True)
        if result == "already":
            return await itx.response.send_message("Event už je zrušený.", ephemeral=True)
        if result == "forbidden":
            return await itx.response.send_message(
                "⛔ Zrušit event může jen jeho autor nebo admin.", ephemeral=True
            )

        # Odpověz hned (network refresh embedu může trvat > 3 s a zabil by interakci).
        await itx.response.send_message("✅ Event zrušen.", ephemeral=True)
        # Aktualizuj embed na "zrušeno".
        event = await EventQueries.get(pool, id)
        if event:
            await self._refresh_message(event)

    # ---- helpers -------------------------------------------------------- #

    async def _refresh_message(self, event: dict) -> None:
        """Přerenderuje embed event zprávy podle aktuálního stavu DB."""
        message_id = event.get("message_id")
        if not message_id:
            return
        channel = self.bot.get_channel(int(event["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(event["channel_id"]))
            except Exception:
                return
        try:
            msg = await channel.fetch_message(int(message_id))
            counts = count_rsvps(await EventQueries.rsvps(database_service.pool, int(event["id"])))
            emb = _build_event_embed(event, counts)
            view = None if (event.get("cancelled") or event.get("past")) else self._view
            await msg.edit(embed=emb, view=view)
        except Exception as e:
            logger.debug(f"[Events] refresh message failed: {e}")

    async def _send_reminder(self, event: dict, offset_hours: int) -> None:
        """Pošle připomínku do kanálu eventu a pingne přihlášené účastníky."""
        pool = database_service.pool
        channel = self.bot.get_channel(int(event["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(event["channel_id"]))
            except Exception:
                logger.warning(f"[Events] channel {event['channel_id']} unavailable")
                return

        user_ids = await EventQueries.rsvp_user_ids(pool, int(event["id"]), _PING_STATES)
        mentions = " ".join(f"<@{uid}>" for uid in user_ids)
        ts = int(event["start_at"].timestamp())
        when = _humanize_lead(offset_hours)
        text = (
            f"⏰ **Připomínka:** event **{event['title']}** začíná {when} "
            f"(<t:{ts}:F>, <t:{ts}:R>)."
        )
        if mentions:
            text += f"\n{mentions}"
        try:
            await channel.send(text, allowed_mentions=_PING_MENTIONS)
        except Exception as e:
            logger.warning(f"[Events] reminder send failed: {e}")

    # ---- background loop ------------------------------------------------ #

    @tasks.loop(seconds=60)
    async def check_events(self) -> None:
        pool = database_service.pool
        try:
            events = await EventQueries.all_active(pool)
        except Exception as e:
            logger.debug(f"[Events] active query failed: {e}")
            return

        now = _now()
        for event in events:
            try:
                start_at: datetime = event["start_at"]
                fired = set(int(x) for x in (event.get("fired_offsets") or []))
                offsets = (
                    tuple(int(x) for x in (event.get("reminder_offsets") or []))
                    or DEFAULT_REMINDER_OFFSETS_HOURS
                )

                # Due připomínky, které ještě neproběhly a event je v budoucnu.
                if not is_event_past(start_at, now):
                    for off, fire_at in reminder_times(start_at, offsets_hours=offsets).items():
                        if off in fired:
                            continue
                        if is_reminder_due(fire_at, now):
                            await self._send_reminder(event, off)
                            await EventQueries.mark_fired(pool, int(event["id"]), off)
                else:
                    # Event proběhl → označ jako past a zešedni embed.
                    await EventQueries.mark_past(pool, int(event["id"]))
                    fresh = await EventQueries.get(pool, int(event["id"]))
                    if fresh:
                        await self._refresh_message(fresh)
            except Exception as e:
                logger.warning(f"[Events] processing failed for {event.get('id')}: {e}")

    @check_events.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventsCog(bot))
