"""AGGREGATED activity statistics collector + reporting commands.

Design goals (see also stats_queries.py):
  * Never log one row per message. Instead increment small in-memory counters
    on every on_message / on_member_join / on_member_remove, and flush them to
    the DB on a periodic tasks loop (~60s). One busy minute => a few UPSERTs.
  * Voice time: accumulate seconds per user from on_voice_state_update.
  * Stay alive when the DB is down (graceful ``pool is None`` everywhere).

Tables: stats_daily, stats_channel_daily, stats_membership, stats_voice.
All Czech-facing strings, discord.py 2.x.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, date, datetime

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.stats_queries import (
    StatsQueries,
    clamp_days,
    merge_message_buffer,
    utc_today_iso,
)

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 60

# Unified embed palette (a convention shared across cogs).
CLR_INFO = 0x3498DB
CLR_BRAND = 0x1ABC9C


def _fmt_duration(seconds: int) -> str:
    """Human-readable Czech-ish duration (e.g. '3h 12m')."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, _ = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m"
    return f"{seconds}s"


class StatsCog(commands.Cog):
    """Collection and display of server activity statistics."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)

        # In-memory buffers flushed every FLUSH_INTERVAL_S seconds.
        # messages per (date_iso, guild_id)
        self._guild_msg_buf: dict[tuple[str, int], int] = {}
        # messages per (date_iso, channel_id)
        self._chan_msg_buf: dict[tuple[str, int], int] = {}
        # distinct active users per (date_iso, guild_id) — set; counted at flush
        self._active_buf: dict[tuple[str, int], set[int]] = {}
        # membership joins/leaves per (date_iso, guild_id) -> [joins, leaves]
        self._member_buf: dict[tuple[str, int], list[int]] = {}
        # voice seconds per (date_iso, user_id)
        self._voice_buf: dict[tuple[str, int], int] = {}
        # user_id -> (channel_id, epoch_join_ts) for currently-in-voice users
        self._voice_active: dict[int, float] = {}

    async def cog_load(self):
        """Create schema (graceful if DB down) and start the flush loop."""
        try:
            await StatsQueries.ensure_schema(database_service.pool)
        except Exception as e:
            logger.warning(f"Stats schema init failed (continuing): {e}")
        if not self.flush_loop.is_running():
            self.flush_loop.start()

    async def cog_unload(self):
        """Stop the loop and flush whatever is still buffered."""
        if self.flush_loop.is_running():
            self.flush_loop.cancel()
        # close any still-open voice sessions so their time isn't lost
        self._close_all_voice_sessions()
        try:
            await self._flush()
        except Exception as e:
            logger.warning(f"Stats final flush failed: {e}")

    # ----------------------------- collection ----------------------------- #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        # Ignore system messages (join notices, pins, boosts...) - they are not "activity".
        if getattr(message, "type", None) not in (
            None,
            discord.MessageType.default,
            discord.MessageType.reply,
        ):
            return
        key_iso = utc_today_iso()
        merge_message_buffer(self._guild_msg_buf, (key_iso, message.guild.id), 1)
        merge_message_buffer(self._chan_msg_buf, (key_iso, message.channel.id), 1)
        self._active_buf.setdefault((key_iso, message.guild.id), set()).add(message.author.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        key = (utc_today_iso(), member.guild.id)
        self._member_buf.setdefault(key, [0, 0])[0] += 1

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        key = (utc_today_iso(), member.guild.id)
        self._member_buf.setdefault(key, [0, 0])[1] += 1

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ):
        if member.bot:
            return
        now = time.time()
        was_in = before.channel is not None
        is_in = after.channel is not None
        if not was_in and is_in:
            # joined voice
            self._voice_active[member.id] = now
        elif was_in and not is_in:
            # left voice -> accumulate
            self._accumulate_voice(member.id, now)
        elif was_in and is_in and before.channel.id != after.channel.id:
            # moved channels: not a session boundary, keep the original join ts.
            self._voice_active.setdefault(member.id, now)

    def _accumulate_voice(self, user_id: int, now: float) -> None:
        start = self._voice_active.pop(user_id, None)
        if start is None:
            return
        secs = int(max(0, now - start))
        if secs <= 0:
            return
        key = (utc_today_iso(), user_id)
        self._voice_buf[key] = self._voice_buf.get(key, 0) + secs

    def _close_all_voice_sessions(self) -> None:
        now = time.time()
        for uid in list(self._voice_active.keys()):
            self._accumulate_voice(uid, now)

    # ------------------------------- flush -------------------------------- #

    @tasks.loop(seconds=FLUSH_INTERVAL_S)
    async def flush_loop(self):
        try:
            await self._flush()
        except Exception as e:
            logger.error(f"Stats flush loop error: {e}")

    @flush_loop.before_loop
    async def _before_flush(self):
        await self.bot.wait_until_ready()

    async def _flush(self) -> None:
        """Drain the in-memory buffers into the DB (additive UPSERTs)."""
        if database_service.pool is None:
            # DB down: keep buffering (don't lose data, don't hammer logs).
            return

        # Snapshot + clear so collection can continue concurrently.
        guild_buf, self._guild_msg_buf = self._guild_msg_buf, {}
        chan_buf, self._chan_msg_buf = self._chan_msg_buf, {}
        active_buf, self._active_buf = self._active_buf, {}
        member_buf, self._member_buf = self._member_buf, {}
        voice_buf, self._voice_buf = self._voice_buf, {}

        guild_rows = [
            (
                date.fromisoformat(d),
                gid,
                msgs,
                len(active_buf.get((d, gid), ())),
            )
            for (d, gid), msgs in guild_buf.items()
        ]
        # include guilds that had active users but somehow no message tally
        for (d, gid), users in active_buf.items():
            if (d, gid) not in guild_buf:
                guild_rows.append((date.fromisoformat(d), gid, 0, len(users)))

        chan_rows = [(date.fromisoformat(d), cid, msgs) for (d, cid), msgs in chan_buf.items()]
        member_rows = [
            (date.fromisoformat(d), gid, jl[0], jl[1]) for (d, gid), jl in member_buf.items()
        ]
        voice_rows = [(date.fromisoformat(d), uid, secs) for (d, uid), secs in voice_buf.items()]

        pool = database_service.pool
        failure: Exception | None = None

        # Each table is flushed (and, on failure, restored) independently, so a
        # retry never re-adds counts that an earlier step already persisted.
        try:
            await StatsQueries.flush_daily(pool, guild_rows, chan_rows)
        except Exception as e:
            failure = e
            for k, v in guild_buf.items():
                self._guild_msg_buf[k] = self._guild_msg_buf.get(k, 0) + v
            for k, v in chan_buf.items():
                self._chan_msg_buf[k] = self._chan_msg_buf.get(k, 0) + v
            for k, s in active_buf.items():
                self._active_buf.setdefault(k, set()).update(s)

        try:
            await StatsQueries.flush_membership(pool, member_rows)
        except Exception as e:
            failure = e
            for k, jl in member_buf.items():
                cur = self._member_buf.setdefault(k, [0, 0])
                cur[0] += jl[0]
                cur[1] += jl[1]

        try:
            await StatsQueries.flush_voice(pool, voice_rows)
        except Exception as e:
            failure = e
            for k, v in voice_buf.items():
                self._voice_buf[k] = self._voice_buf.get(k, 0) + v

        if failure is not None:
            raise failure

    # ----------------------------- commands ------------------------------- #

    group = app_commands.Group(name="stats", description="Server statistics")

    def _guild_id_for(self, itx: Interaction) -> int:
        """Safely resolve guild_id (interaction > config); no crash if config is missing."""
        cfg = getattr(self.bot, "config", None)
        return int(itx.guild_id or getattr(cfg, "guild_id", 0) or 0)

    @group.command(name="serverstats", description="Server activity overview")
    async def serverstats(self, itx: Interaction):
        await itx.response.defer(ephemeral=True)
        pool = database_service.pool
        if pool is None:
            return await itx.followup.send(
                "Statistiky teď nejsou dostupné (databáze je nedostupná). Zkus to prosím později.",
                ephemeral=True,
            )
        guild_id = self._guild_id_for(itx)
        try:
            msgs_today = await StatsQueries.messages_in_range(pool, guild_id, 1)
            msgs_7d = await StatsQueries.messages_in_range(pool, guild_id, 7)
            msgs_30d = await StatsQueries.messages_in_range(pool, guild_id, 30)
            active_7d = await StatsQueries.active_users_in_range(pool, guild_id, 7)
            growth_7d = await StatsQueries.membership_in_range(pool, guild_id, 7)
            growth_30d = await StatsQueries.membership_in_range(pool, guild_id, 30)
            top_chans = await StatsQueries.top_channels(pool, 30, limit=5)
            top_users = await StatsQueries.top_users_by_messages(pool, limit=5)
            top_voice = await StatsQueries.top_users_by_voice(pool, 30, limit=5)

            emb = discord.Embed(
                title="📊 Statistiky serveru",
                color=CLR_INFO,
                timestamp=datetime.now(UTC),
            )
            if itx.guild and itx.guild.icon:
                emb.set_thumbnail(url=itx.guild.icon.url)
            emb.add_field(
                name="💬 Zprávy",
                value=f"Dnes: **{msgs_today}**\n7 dní: **{msgs_7d}**\n30 dní: **{msgs_30d}**",
                inline=True,
            )
            emb.add_field(
                name="👥 Aktivní uživatelé (7d)",
                value=f"**{active_7d}**",
                inline=True,
            )
            emb.add_field(
                name="📈 Růst členů",
                value=(
                    f"7 dní: **{growth_7d['growth']:+d}** "
                    f"(+{growth_7d['joins']}/-{growth_7d['leaves']})\n"
                    f"30 dní: **{growth_30d['growth']:+d}** "
                    f"(+{growth_30d['joins']}/-{growth_30d['leaves']})"
                ),
                inline=False,
            )
            if top_chans:
                emb.add_field(
                    name="🏆 Top 5 kanálů (30d)",
                    value="\n".join(
                        f"**{i}.** <#{c['channel_id']}> — {c['messages']}"
                        for i, c in enumerate(top_chans, 1)
                    ),
                    inline=False,
                )
            if top_users:
                emb.add_field(
                    name="🥇 Top 5 uživatelů (zprávy)",
                    value="\n".join(
                        f"**{i}.** <@{u['user_id']}> — {u['messages']}"
                        for i, u in enumerate(top_users, 1)
                    ),
                    inline=False,
                )
            if top_voice:
                emb.add_field(
                    name="🎙️ Top 5 ve voice (30d)",
                    value="\n".join(
                        f"**{i}.** <@{u['user_id']}> — {_fmt_duration(u['seconds'])}"
                        for i, u in enumerate(top_voice, 1)
                    ),
                    inline=False,
                )
            emb.set_footer(
                text="VŠB Discord • Statistiky • Aktivní uživatelé = součet denních oken"
            )
            # Mentions in an embed do not ping, but disable them just in case.
            await itx.followup.send(
                embed=emb,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            logger.error(f"serverstats error: {e}")
            await itx.followup.send("Chyba při načítání statistik.", ephemeral=True)

    async def _build_user_embed(self, target) -> discord.Embed:
        """Build the user statistics embed (shared by /userstats and /me)."""
        pool = database_service.pool
        xp_row = None
        if pool is not None:
            async with pool.acquire() as conn:
                xp_row = await conn.fetchrow(
                    "SELECT xp, level, messages, reactions_received FROM xp_stats WHERE user_id=$1",
                    target.id,
                )
        voice_30d = await StatsQueries.voice_seconds_for_user(pool, target.id, 30)

        joined = getattr(target, "joined_at", None)
        joined_str = discord.utils.format_dt(joined, style="D") if joined else "neznámé"

        emb = discord.Embed(
            title=f"📈 Statistiky — {target.display_name}",
            color=CLR_BRAND,
            timestamp=datetime.now(UTC),
        )
        if xp_row:
            emb.add_field(name="⭐ Úroveň", value=f"**{xp_row['level']}**", inline=True)
            emb.add_field(name="✨ XP", value=f"**{xp_row['xp']}**", inline=True)
            emb.add_field(name="💬 Zprávy", value=f"**{xp_row['messages']}**", inline=True)
            emb.add_field(
                name="👍 Reakce získané",
                value=f"**{xp_row['reactions_received']}**",
                inline=True,
            )
        elif pool is None:
            emb.add_field(name="Aktivita", value="Databáze je nedostupná.", inline=False)
        else:
            emb.add_field(name="Aktivita", value="Zatím žádná data.", inline=False)
        emb.add_field(
            name="🎙️ Hlasový čas (30d)",
            value=f"**{_fmt_duration(voice_30d)}**",
            inline=True,
        )
        emb.add_field(name="📅 Připojen", value=joined_str, inline=True)
        avatar = getattr(target, "display_avatar", None)
        if avatar is not None:
            emb.set_thumbnail(url=avatar.url)
        emb.set_footer(text="VŠB Discord • Statistiky")
        return emb

    @group.command(name="userstats", description="User statistics")
    @app_commands.describe(user="User (default: you)")
    async def userstats(self, itx: Interaction, user: discord.Member | None = None):
        await itx.response.defer(ephemeral=True)
        target = user or itx.user
        try:
            emb = await self._build_user_embed(target)
            await itx.followup.send(embed=emb, ephemeral=True)
        except Exception as e:
            logger.error(f"userstats error: {e}")
            await itx.followup.send("Chyba při načítání statistik uživatele.", ephemeral=True)

    @group.command(name="me", description="Quick overview of your statistics")
    async def me(self, itx: Interaction):
        await itx.response.defer(ephemeral=True)
        try:
            emb = await self._build_user_embed(itx.user)
            await itx.followup.send(embed=emb, ephemeral=True)
        except Exception as e:
            logger.error(f"stats me error: {e}")
            await itx.followup.send("Chyba při načítání tvých statistik.", ephemeral=True)

    @group.command(name="topchannels", description="Channel leaderboard by activity")
    @app_commands.describe(days="Number of days (1–90, default 7)")
    async def topchannels(self, itx: Interaction, days: int = 7):
        await itx.response.defer(ephemeral=True)
        days = clamp_days(days, default=7)
        pool = database_service.pool
        try:
            rows = await StatsQueries.top_channels(pool, days, limit=10)
            if not rows:
                return await itx.followup.send(
                    f"Žádná data za posledních {days} dní.", ephemeral=True
                )
            emb = discord.Embed(
                title=f"🏆 Top kanály ({days} dní)",
                color=CLR_BRAND,
                description="\n".join(
                    f"**{i}.** <#{r['channel_id']}> — {r['messages']} zpráv"
                    for i, r in enumerate(rows, 1)
                ),
                timestamp=datetime.now(UTC),
            )
            emb.set_footer(text="VŠB Discord • Statistiky")
            await itx.followup.send(embed=emb, ephemeral=True)
        except Exception as e:
            logger.error(f"topchannels error: {e}")
            await itx.followup.send("Chyba při načítání žebříčku kanálů.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StatsCog(bot))
