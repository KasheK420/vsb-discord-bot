# bot/cogs/economy_cog.py
#
# XP vs POINTS (single source of truth, see also economy_queries.py):
#   * xp     — PASSIVE activity metric. Auto-earned from messages & received
#              reactions. Drives `level` and the activity leaderboard. Never spent.
#   * points — the GAME CURRENCY for casino / gambling / shop. Activity grants a
#              small, consistent amount of points too, but games never touch xp.
# This cog only *grants* xp (+ a little points) for activity. Spending/winning of
# points happens exclusively in the casino/gambling/shop cogs.
from __future__ import annotations
import logging
import time
import discord
from discord import Interaction, app_commands
from discord.ext import commands
from bot.database.database_service import database_service
from bot.database.queries.economy_queries import EconomyQueries

logger = logging.getLogger(__name__)


def _cooldown_ok(store: dict, key, cooldown: float, now: float) -> bool:
    """Pure cooldown check. Returns True (and records `now`) if `cooldown`
    seconds have elapsed since the last recorded timestamp for `key`. The store
    maps an arbitrary hashable key (e.g. a user id, or a (reactor, author) pair)
    to the last-awarded monotonic/epoch timestamp."""
    last = store.get(key, 0.0)
    if now - last >= cooldown:
        store[key] = now
        return True
    return False


def _sweep_stale(store: dict, cooldown: float, now: float) -> int:
    """Drop entries whose cooldown has already elapsed (they would grant
    anyway), so the cooldown dicts don't grow O(users) / O(user pairs) forever.
    Returns the number of evicted keys. Pure, so it is unit-testable."""
    stale = [key for key, ts in store.items() if now - ts >= cooldown]
    for key in stale:
        del store[key]
    return len(stale)


class EconomyCog(commands.Cog):
    """XP/points system with proper type handling."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.enabled = getattr(bot.config, "xp_enabled", True)
        self.cooldown = getattr(bot.config, "xp_message_cooldown_sec", 15)
        # cooldown for *receiving* reaction XP, keyed per (reactor, author) pair
        # so two users cannot farm each other by spamming reactions.
        self.reaction_cooldown = getattr(bot.config, "xp_reaction_cooldown_sec", 60)
        self.xp_msg = getattr(bot.config, "xp_per_message", 5)
        self.pt_msg = getattr(bot.config, "points_per_message", 1)
        self.xp_rx = getattr(bot.config, "xp_per_reaction_received", 2)
        self.pt_rx = getattr(bot.config, "points_per_reaction_received", 1)
        self.daily_cap = getattr(bot.config, "xp_daily_cap", 500)
        # Daily-reward tuning (config flags optional; sensible defaults).
        # TODO(config): expose DAILY_REWARD_BASE / DAILY_REWARD_STREAK_BONUS /
        # DAILY_REWARD_COOLDOWN_HOURS in bot/utils/config.py.
        self.daily_reward = getattr(bot.config, "daily_reward_base", 100)
        self.daily_streak_bonus = getattr(bot.config, "daily_reward_streak_bonus", 25)
        self.daily_cooldown_hours = getattr(bot.config, "daily_reward_cooldown_hours", 24)
        self._last_msg_ts: dict[int, float] = {}
        # key: (reactor_id, author_id) -> last awarded timestamp
        self._last_rx_ts: dict[tuple[int, int], float] = {}
        # Opportunistic eviction: every N cooldown checks, sweep entries whose
        # cooldown window has already elapsed so the dicts stay bounded.
        self._sweep_every = 512
        self._sweep_counter = 0

    async def cog_load(self):
        """Initialize schema and sync commands."""
        if database_service.pool is not None:
            await EconomyQueries.ensure_schema(database_service.pool)
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Economy group sync: {e}")

    def _maybe_sweep_cooldowns(self) -> None:
        """Every ``_sweep_every`` cooldown checks, evict expired entries from
        both cooldown stores so they don't accumulate stale users/pairs."""
        self._sweep_counter += 1
        if self._sweep_counter < self._sweep_every:
            return
        self._sweep_counter = 0
        now = time.time()
        _sweep_stale(self._last_msg_ts, self.cooldown, now)
        _sweep_stale(self._last_rx_ts, self.reaction_cooldown, now)

    def _can_award_message(self, user_id: int) -> bool:
        """Check cooldown for message XP."""
        self._maybe_sweep_cooldowns()
        return _cooldown_ok(self._last_msg_ts, user_id, self.cooldown, time.time())

    def _can_award_reaction(self, reactor_id: int, author_id: int) -> bool:
        """Check cooldown for reaction XP, per (reactor, author) pair, so two
        users cannot farm XP by repeatedly reacting to each other."""
        self._maybe_sweep_cooldowns()
        return _cooldown_ok(
            self._last_rx_ts, (reactor_id, author_id), self.reaction_cooldown, time.time()
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Award XP for messages."""
        if not self.enabled or message.guild is None or message.author.bot:
            return
        # Silently skip when DB is unavailable instead of spamming error logs.
        if database_service.pool is None:
            return
        if not self._can_award_message(message.author.id):
            return

        try:
            # Get stats with proper int user_id
            st = await EconomyQueries.get_stats(database_service.pool, message.author.id)
            todays = st.get("daily_xp", 0) if st else 0
            
            if todays >= self.daily_cap:
                return
                
            xp = min(self.xp_msg, self.daily_cap - todays)
            await EconomyQueries.add_message_xp(
                database_service.pool, message.author.id, xp, self.pt_msg
            )
        except Exception as e:
            logger.error(f"Error awarding message XP: {e}")

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        """Award XP for reactions received."""
        if not self.enabled or reaction.message.guild is None:
            return
        author = reaction.message.author
        if author.bot or user.id == author.id:
            return
        # Silently skip when DB is unavailable instead of spamming error logs.
        if database_service.pool is None:
            return
        # Anti-farm: rate-limit XP per (reactor, author) pair.
        if not self._can_award_reaction(user.id, author.id):
            return

        try:
            st = await EconomyQueries.get_stats(database_service.pool, author.id)
            todays = st.get("daily_xp", 0) if st else 0
            
            if todays >= self.daily_cap:
                return
                
            xp = min(self.xp_rx, self.daily_cap - todays)
            meta = f"emoji={reaction.emoji}, by={user.id}"
            await EconomyQueries.add_reaction_received(
                database_service.pool, author.id, xp, self.pt_rx, meta
            )
        except Exception as e:
            logger.error(f"Error awarding reaction XP: {e}")

    # --- Slash Commands ---
    group = app_commands.Group(name="xp", description="XP / body")

    @group.command(name="me", description="Zobrazí tvé XP a body")
    async def xp_me(self, itx: Interaction):
        """Show user's XP stats."""
        await itx.response.defer(ephemeral=True)
        try:
            st = await EconomyQueries.get_stats(database_service.pool, itx.user.id)
            if not st:
                return await itx.followup.send("Zatím nemáš žádná data.", ephemeral=True)
                
            msg = (
                f"**{itx.user}**\n"
                f"XP: **{st['xp']}**, Body: **{st['points']}**\n"
                f"Úroveň: **{st['level']}**\n"
                f"Zprávy: **{st['messages']}**, Reakce získané: **{st['reactions_received']}**\n"
                f"Dnešní XP: **{st.get('daily_xp', 0)}** / {self.daily_cap}"
            )
            await itx.followup.send(msg, ephemeral=True)
        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            await itx.followup.send("Chyba při načítání dat.", ephemeral=True)

    @group.command(name="top", description="Žebříček podle XP/bodů (se stránkováním)")
    @app_commands.describe(by="Podle čeho řadit")
    @app_commands.choices(
        by=[
            app_commands.Choice(name="XP", value="xp"),
            app_commands.Choice(name="Body", value="points"),
            app_commands.Choice(name="Zprávy", value="messages"),
            app_commands.Choice(name="Reakce získané", value="reactions_received"),
        ]
    )
    async def xp_top(self, itx: Interaction, by: app_commands.Choice[str] | None = None):
        """Show paginated leaderboard."""
        await itx.response.defer(ephemeral=True)
        sort_by = by.value if by else "xp"
        try:
            total = await EconomyQueries.count_users(database_service.pool)
            if total == 0:
                return await itx.followup.send("Žádná data zatím nejsou.", ephemeral=True)
            view = LeaderboardView(sort_by=sort_by, total=total)
            content = await view.render()
            await itx.followup.send(content, view=view, ephemeral=True)
        except Exception as e:
            logger.error(f"Error getting leaderboard: {e}")
            await itx.followup.send("Chyba při načítání žebříčku.", ephemeral=True)

    @group.command(name="balance", description="Zobrazí tvůj zůstatek bodů")
    async def xp_balance(self, itx: Interaction):
        """Quick balance check (alias-friendly entrypoint)."""
        await itx.response.defer(ephemeral=True)
        try:
            st = await EconomyQueries.get_stats(database_service.pool, itx.user.id)
            pts = int(st["points"]) if st else 0
            await itx.followup.send(f"💰 **Zůstatek:** {pts} bodů", ephemeral=True)
        except Exception as e:
            logger.error(f"Error getting balance: {e}")
            await itx.followup.send("Chyba při načítání zůstatku.", ephemeral=True)

    @group.command(name="daily", description="Vyber si denní odměnu v bodech (každých 24 h)")
    async def xp_daily(self, itx: Interaction):
        """Claim the daily points reward (24h cooldown, streak bonus)."""
        await itx.response.defer(ephemeral=True)
        try:
            res = await EconomyQueries.claim_daily(
                database_service.pool,
                itx.user.id,
                base_reward=self.daily_reward,
                streak_bonus=self.daily_streak_bonus,
                cooldown_hours=self.daily_cooldown_hours,
            )
        except Exception as e:
            logger.error(f"Error claiming daily: {e}")
            return await itx.followup.send(
                "Denní odměnu se teď nepodařilo vyzvednout (DB nedostupná?).", ephemeral=True
            )
        if not res.get("claimed"):
            secs = int(res.get("retry_after", 0))
            h, rem = divmod(secs, 3600)
            m = rem // 60
            return await itx.followup.send(
                f"⏳ Denní odměnu sis už vybral. Zkus to znovu za **{h} h {m} min**.\n"
                f"💰 Zůstatek: **{res.get('points', 0)}** bodů",
                ephemeral=True,
            )
        await itx.followup.send(
            f"🎁 Denní odměna: **+{res['reward']}** bodů "
            f"(série **{res['streak']}** dní)\n"
            f"💰 Nový zůstatek: **{res['points']}** bodů",
            ephemeral=True,
        )

    @group.command(name="pay", description="Převeď body jinému uživateli")
    @app_commands.describe(user="Komu", amount="Kolik bodů")
    async def xp_pay(self, itx: Interaction, user: discord.User, amount: int):
        """Transfer points to another user (atomic, with all the guards)."""
        await itx.response.defer(ephemeral=True)
        if amount <= 0:
            return await itx.followup.send("Částka musí být kladná.", ephemeral=True)
        if user.bot:
            return await itx.followup.send("Botům body posílat nelze.", ephemeral=True)
        if user.id == itx.user.id:
            return await itx.followup.send("Sám sobě body poslat nemůžeš.", ephemeral=True)
        try:
            res = await EconomyQueries.transfer_points(
                database_service.pool,
                itx.user.id,
                user.id,
                amount,
                meta=f"pay:{itx.user.id}->{user.id}",
            )
        except ValueError:
            st = await EconomyQueries.get_stats(database_service.pool, itx.user.id)
            bal = int(st["points"]) if st else 0
            return await itx.followup.send(
                f"Nedostatek bodů. Zůstatek: **{bal}**.", ephemeral=True
            )
        except Exception as e:
            logger.error(f"Error transferring points: {e}")
            return await itx.followup.send("Převod se nezdařil (DB nedostupná?).", ephemeral=True)
        await itx.followup.send(
            f"✅ Posláno **{amount}** bodů uživateli {user.mention}.\n"
            f"💰 Tvůj nový zůstatek: **{res['from']}** bodů",
            ephemeral=True,
        )


class LeaderboardView(discord.ui.View):
    """Paged leaderboard. Prev/Next buttons re-query a single page (10 rows)."""

    PAGE_SIZE = 10
    _LABELS = {
        "xp": "XP",
        "points": "Body",
        "messages": "Zprávy",
        "reactions_received": "Reakce",
    }

    def __init__(self, *, sort_by: str, total: int):
        super().__init__(timeout=120)
        self.sort_by = sort_by if sort_by in self._LABELS else "xp"
        self.total = total
        self.page = 0
        self.max_page = max(0, (total - 1) // self.PAGE_SIZE)
        self._sync_buttons()

    def _sync_buttons(self):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.max_page

    async def render(self) -> str:
        offset = self.page * self.PAGE_SIZE
        rows = await EconomyQueries.leaderboard(
            database_service.pool, by=self.sort_by, limit=self.PAGE_SIZE, offset=offset
        )
        self._sync_buttons()
        if not rows:
            return "Žádná data na této stránce."
        header = f"🏆 **Žebříček — {self._LABELS[self.sort_by]}** (str. {self.page + 1}/{self.max_page + 1})"
        lines = [header]
        for i, r in enumerate(rows, start=offset + 1):
            lines.append(
                f"**{i}.** <@{r['user_id']}> — XP:{r['xp']} Body:{r['points']} "
                f"Msg:{r['messages']} Rx:{r['reactions_received']}"
            )
        return "\n".join(lines)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, itx: Interaction, _: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        await itx.response.edit_message(content=await self.render(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, itx: Interaction, _: discord.ui.Button):
        if self.page < self.max_page:
            self.page += 1
        await itx.response.edit_message(content=await self.render(), view=self)


async def setup(bot: commands.Bot):
    await bot.add_cog(EconomyCog(bot))