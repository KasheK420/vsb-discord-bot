"""MEE6-style giveaways. Admin starts a giveaway with a duration and prize; users
join by clicking the 🎉 button. A background tasks loop ends due giveaways and
draws winners using a CSPRNG (secrets) for fairness.

Persistence: giveaways + giveaway_entries tables (see utility_queries). The
join button uses a static custom_id ("giveaway:join") so a single persistent
view re-attaches to all active giveaway messages after a restart.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.utility_queries import GiveawayQueries
from bot.utils.channel_guard import refuse_and_log
from bot.utils.utility_logic import DurationError, draw_winners, parse_duration

logger = logging.getLogger(__name__)

JOIN_CUSTOM_ID = "giveaway:join"

# Unified embed palette (a shared convention across cogs).
CLR_WARNING = 0xF1C40F  # active giveaway (golden)
CLR_NEUTRAL = 0x95A5A6  # finished giveaway

# Upper bound on winners so a typo (e.g. 1000000) can't ask to draw absurd counts.
MAX_WINNERS = 50

# Only ping the actual winners — never @everyone/@here/roles even if a prize
# string somehow contained them (the prize is admin-supplied but be defensive).
_WINNER_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class GiveawayJoinView(discord.ui.View):
    """Persistent view with a single 🎉 join/leave button.

    The button is stateless w.r.t. a specific giveaway — it resolves the
    giveaway from the message id at click time, so one instance handles every
    active giveaway message.
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Zúčastnit se",
        emoji="🎉",
        style=discord.ButtonStyle.success,
        custom_id=JOIN_CUSTOM_ID,
    )
    async def join(self, itx: Interaction, button: discord.ui.Button) -> None:
        pool = database_service.pool
        message_id = itx.message.id if itx.message else None
        if message_id is None:
            return await itx.response.send_message("Nelze určit giveaway.", ephemeral=True)

        gw = await GiveawayQueries.get(pool, message_id)
        end_at = gw.get("end_at") if gw else None
        if not gw or gw.get("ended") or (end_at is not None and end_at <= _utcnow()):
            return await itx.response.send_message("Tento giveaway už skončil.", ephemeral=True)

        joined = await GiveawayQueries.toggle_entry(pool, message_id, itx.user.id)
        count = await GiveawayQueries.entry_count(pool, message_id)

        # Refresh the entry count shown on the embed. The "Účastníků" field is
        # always field index 0 (see start()), but resolve it by name to be safe.
        try:
            if itx.message and itx.message.embeds:
                emb = itx.message.embeds[0]
                idx = next(
                    (i for i, f in enumerate(emb.fields) if f.name == "Účastníků"),
                    None,
                )
                if idx is not None:
                    emb.set_field_at(idx, name="Účastníků", value=str(count), inline=True)
                else:
                    emb.add_field(name="Účastníků", value=str(count), inline=True)
                await itx.message.edit(embed=emb, view=self)
        except Exception as e:
            logger.debug(f"[Giveaway] embed refresh failed: {e}")

        msg = "✅ Jsi v giveaway! Hodně štěstí 🍀" if joined else "➖ Opustil(a) jsi giveaway."
        await itx.response.send_message(msg, ephemeral=True)


class GiveawayCog(commands.Cog):
    """Giveaways: /giveaway start (admin), automatic winner draw."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)
        self._view = GiveawayJoinView()

    async def cog_load(self) -> None:
        await GiveawayQueries.ensure_schema(database_service.pool)
        # Re-register the persistent view so buttons keep working after restart.
        self.bot.add_view(self._view)
        if not self.check_giveaways.is_running():
            self.check_giveaways.start()
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"[Giveaway] group sync: {e}")

    async def cog_unload(self) -> None:
        if self.check_giveaways.is_running():
            self.check_giveaways.cancel()

    group = app_commands.Group(
        name="giveaway",
        description="Giveaways / contests",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def _is_admin(self, member: discord.Member) -> bool:
        if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
            return True
        return any(r.id == self.admin_role_id for r in getattr(member, "roles", []))

    @group.command(name="start", description="Start a giveaway (admins only)")
    @app_commands.rename(trvani="duration", vyhra="prize", pocet_vyhercu="winners")
    @app_commands.describe(
        trvani="Duration, e.g. 10m / 2h / 1d",
        vyhra="What can be won",
        pocet_vyhercu="Number of winners (default 1)",
    )
    async def start(
        self,
        itx: Interaction,
        trvani: str,
        vyhra: str,
        pocet_vyhercu: int = 1,
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if pocet_vyhercu < 1:
            return await itx.response.send_message("Počet výherců musí být ≥ 1.", ephemeral=True)
        if pocet_vyhercu > MAX_WINNERS:
            return await itx.response.send_message(
                f"Počet výherců může být nejvýše {MAX_WINNERS}.", ephemeral=True
            )
        try:
            seconds = parse_duration(trvani)
        except DurationError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        end_at = _utcnow() + timedelta(seconds=seconds)
        emb = discord.Embed(
            title="🎉 Giveaway",
            description=f"**Výhra:** {vyhra}\n\nKlikni na **🎉 Zúčastnit se** níže!",
            color=CLR_WARNING,
            timestamp=end_at,
        )
        emb.add_field(name="Účastníků", value="0", inline=True)
        emb.add_field(name="🏅 Výherců", value=str(pocet_vyhercu), inline=True)
        emb.add_field(
            name="⏰ Konec",
            value=f"<t:{int(end_at.timestamp())}:R>",
            inline=True,
        )
        emb.set_thumbnail(url=itx.user.display_avatar.url)
        emb.set_footer(text=f"VŠB Discord • Giveaway • Pořádá: {itx.user.display_name}")

        await itx.response.send_message(embed=emb, view=self._view)
        msg = await itx.original_response()

        await GiveawayQueries.create(
            database_service.pool,
            message_id=msg.id,
            channel_id=msg.channel.id,
            guild_id=itx.guild_id or 0,
            host_id=itx.user.id,
            prize=vyhra,
            winners=pocet_vyhercu,
            end_at=end_at,
        )
        logger.info(f"[Giveaway] started msg={msg.id} prize={vyhra!r} ends={end_at.isoformat()}")

    @group.command(name="end", description="End a giveaway early (admin)")
    @app_commands.describe(message_id="Giveaway message ID")
    async def end_now(self, itx: Interaction, message_id: str) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        try:
            mid = int(message_id)
        except ValueError:
            return await itx.response.send_message("Neplatné ID zprávy.", ephemeral=True)
        gw = await GiveawayQueries.get(database_service.pool, mid)
        if not gw or gw.get("ended"):
            return await itx.response.send_message(
                "Giveaway nenalezen nebo už skončil.", ephemeral=True
            )
        await itx.response.defer(ephemeral=True)
        await self._finalize(gw)
        await itx.followup.send("✅ Giveaway ukončen.", ephemeral=True)

    @group.command(name="reroll", description="Draw new winners of a finished giveaway (admin)")
    @app_commands.rename(pocet_vyhercu="winners")
    @app_commands.describe(
        message_id="Giveaway message ID",
        pocet_vyhercu="How many new winners to draw (default 1)",
    )
    async def reroll(self, itx: Interaction, message_id: str, pocet_vyhercu: int = 1) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if pocet_vyhercu < 1:
            return await itx.response.send_message("Počet výherců musí být ≥ 1.", ephemeral=True)
        if pocet_vyhercu > MAX_WINNERS:
            return await itx.response.send_message(
                f"Počet výherců může být nejvýše {MAX_WINNERS}.", ephemeral=True
            )
        try:
            mid = int(message_id)
        except ValueError:
            return await itx.response.send_message("Neplatné ID zprávy.", ephemeral=True)

        pool = database_service.pool
        gw = await GiveawayQueries.get(pool, mid)
        if not gw:
            return await itx.response.send_message("Giveaway nenalezen.", ephemeral=True)
        if not gw.get("ended"):
            return await itx.response.send_message(
                "Reroll lze až po skončení giveaway (použij nejdřív /giveaway end).",
                ephemeral=True,
            )

        entrants = await GiveawayQueries.entrants(pool, mid)
        winners = draw_winners(entrants, pocet_vyhercu)
        if not winners:
            return await itx.response.send_message(
                "Nelze rerollovat — giveaway nemá žádné účastníky.", ephemeral=True
            )

        channel = self.bot.get_channel(int(gw["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(gw["channel_id"]))
            except Exception:
                return await itx.response.send_message(
                    "Kanál giveaway je nedostupný.", ephemeral=True
                )

        mention = ", ".join(f"<@{w}>" for w in winners)
        label = "Nový výherce" if len(winners) == 1 else "Noví výherci"
        await itx.response.send_message("✅ Reroll proveden.", ephemeral=True)
        try:
            if refuse_and_log(
                getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Giveaway"
            ):
                return
            await channel.send(
                f"🔁 **Reroll** giveaway **{gw['prize']}**!\n{label}: {mention} 🥳",
                allowed_mentions=_WINNER_MENTIONS,
            )
        except Exception as e:
            logger.warning(f"[Giveaway] reroll announce failed: {e}")

    async def _finalize(self, gw: dict) -> None:
        """End a single giveaway: draw winners, announce, mark ended."""
        pool = database_service.pool
        message_id = int(gw["message_id"])
        if await GiveawayQueries.mark_ended(pool, message_id) is False:
            return  # another finalizer already claimed this giveaway

        entrants = await GiveawayQueries.entrants(pool, message_id)
        winners = draw_winners(entrants, int(gw["winners"]))

        channel = self.bot.get_channel(int(gw["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(gw["channel_id"]))
            except Exception:
                logger.warning(f"[Giveaway] channel {gw['channel_id']} unavailable")
                return

        if not winners:
            text = f"🎉 Giveaway **{gw['prize']}** skončil — bohužel nikdo se nezúčastnil."
        else:
            mention = ", ".join(f"<@{w}>" for w in winners)
            label = "Výherce" if len(winners) == 1 else "Výherci"
            text = f"🎉 Giveaway **{gw['prize']}** skončil!\n{label}: {mention} 🥳"

        try:
            await channel.send(text, allowed_mentions=_WINNER_MENTIONS)
            # Edit original message to reflect ended state if possible.
            try:
                orig = await channel.fetch_message(message_id)
                if orig.embeds:
                    emb = orig.embeds[0]
                    emb.color = discord.Color(CLR_NEUTRAL)
                    emb.title = "🏁 Giveaway (skončil)"
                    await orig.edit(embed=emb, view=None)
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[Giveaway] announce failed: {e}")

    @tasks.loop(seconds=30)
    async def check_giveaways(self) -> None:
        try:
            due = await GiveawayQueries.due(database_service.pool)
        except Exception as e:
            logger.debug(f"[Giveaway] due query failed: {e}")
            return
        for gw in due:
            try:
                await self._finalize(gw)
            except Exception as e:
                logger.warning(f"[Giveaway] finalize failed for {gw.get('message_id')}: {e}")

    @check_giveaways.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GiveawayCog(bot))
