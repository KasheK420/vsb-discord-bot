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

# Jednotná paleta embedů (sdílená konvence napříč cogy).
CLR_SUCCESS = 0x2ECC71
CLR_INFO = 0x3498DB
CLR_WARNING = 0xF1C40F
CLR_BRAND = 0x1ABC9C


def _user_embed(
    title: str,
    *,
    color: int,
    user: discord.abc.User | None = None,
    footer: str = "VŠB Discord • XP a body",
) -> discord.Embed:
    """Malý helper: jednotný uživatelský embed (barva, timestamp, footer, avatar)."""
    emb = discord.Embed(title=title, color=color, timestamp=discord.utils.utcnow())
    emb.set_footer(text=footer)
    if user is not None:
        emb.set_thumbnail(url=user.display_avatar.url)
    return emb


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
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """Award XP for reactions received.

        Raw event on purpose: the non-raw ``on_reaction_add`` only fires for
        messages in the in-memory cache, so reactions on anything older (or on
        any message after a restart) never awarded XP. The raw payload carries
        both the reactor and the message author, so no message fetch is needed.
        """
        if not self.enabled or payload.guild_id is None:
            return
        author_id = payload.message_author_id
        if author_id is None or payload.user_id == author_id:
            return
        # Reactor must be a human (member is set on guild reaction adds).
        if payload.member is not None and payload.member.bot:
            return
        # Don't award XP to bot authors when we can tell (cache best-effort).
        author = self.bot.get_user(author_id)
        if author is not None and author.bot:
            return
        # Silently skip when DB is unavailable instead of spamming error logs.
        if database_service.pool is None:
            return
        # Anti-farm: rate-limit XP per (reactor, author) pair.
        if not self._can_award_reaction(payload.user_id, author_id):
            return

        try:
            st = await EconomyQueries.get_stats(database_service.pool, author_id)
            todays = st.get("daily_xp", 0) if st else 0

            if todays >= self.daily_cap:
                return

            xp = min(self.xp_rx, self.daily_cap - todays)
            meta = f"emoji={payload.emoji}, by={payload.user_id}"
            await EconomyQueries.add_reaction_received(
                database_service.pool, author_id, xp, self.pt_rx, meta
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

            emb = _user_embed(
                f"✨ XP a body — {itx.user.display_name}", color=CLR_INFO, user=itx.user
            )
            emb.add_field(name="⭐ Úroveň", value=f"**{st['level']}**", inline=True)
            emb.add_field(name="✨ XP", value=f"**{st['xp']}**", inline=True)
            emb.add_field(name="💰 Body", value=f"**{st['points']}**", inline=True)
            emb.add_field(name="💬 Zprávy", value=f"**{st['messages']}**", inline=True)
            emb.add_field(
                name="👍 Reakce získané", value=f"**{st['reactions_received']}**", inline=True
            )
            emb.add_field(
                name="📅 Dnešní XP",
                value=f"**{st.get('daily_xp', 0)}** / {self.daily_cap}",
                inline=True,
            )
            await itx.followup.send(embed=emb, ephemeral=True)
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
            emb = await view.render()
            await itx.followup.send(embed=emb, view=view, ephemeral=True)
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
            emb = _user_embed("💰 Zůstatek", color=CLR_BRAND, user=itx.user)
            emb.description = f"Aktuálně máš **{pts}** bodů."
            await itx.followup.send(embed=emb, ephemeral=True)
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
            emb = _user_embed("⏳ Denní odměna už vybraná", color=CLR_WARNING, user=itx.user)
            emb.add_field(name="🔁 Zkus to znovu za", value=f"**{h} h {m} min**", inline=True)
            emb.add_field(name="💰 Zůstatek", value=f"**{res.get('points', 0)}** bodů", inline=True)
            return await itx.followup.send(embed=emb, ephemeral=True)
        emb = _user_embed("🎁 Denní odměna vyzvednuta", color=CLR_SUCCESS, user=itx.user)
        emb.add_field(name="🎉 Odměna", value=f"**+{res['reward']}** bodů", inline=True)
        emb.add_field(name="🔥 Série", value=f"**{res['streak']}** dní", inline=True)
        emb.add_field(name="💰 Nový zůstatek", value=f"**{res['points']}** bodů", inline=True)
        await itx.followup.send(embed=emb, ephemeral=True)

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
            return await itx.followup.send(f"Nedostatek bodů. Zůstatek: **{bal}**.", ephemeral=True)
        except Exception as e:
            logger.error(f"Error transferring points: {e}")
            return await itx.followup.send("Převod se nezdařil (DB nedostupná?).", ephemeral=True)
        emb = _user_embed("✅ Body odeslány", color=CLR_SUCCESS, user=itx.user)
        emb.add_field(name="📤 Posláno", value=f"**{amount}** bodů", inline=True)
        emb.add_field(name="👤 Příjemce", value=user.mention, inline=True)
        emb.add_field(name="💰 Tvůj nový zůstatek", value=f"**{res['from']}** bodů", inline=True)
        await itx.followup.send(embed=emb, ephemeral=True)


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

    async def render(self) -> discord.Embed:
        offset = self.page * self.PAGE_SIZE
        rows = await EconomyQueries.leaderboard(
            database_service.pool, by=self.sort_by, limit=self.PAGE_SIZE, offset=offset
        )
        self._sync_buttons()
        emb = discord.Embed(
            title=f"🏆 Žebříček — {self._LABELS[self.sort_by]}",
            color=CLR_BRAND,
            timestamp=discord.utils.utcnow(),
        )
        if not rows:
            emb.description = "Žádná data na této stránce."
        else:
            medals = {1: "🥇", 2: "🥈", 3: "🥉"}
            lines = []
            for i, r in enumerate(rows, start=offset + 1):
                prefix = medals.get(i, f"**{i}.**")
                lines.append(
                    f"{prefix} <@{r['user_id']}> — XP: **{r['xp']}** • Body: **{r['points']}** "
                    f"• Zprávy: {r['messages']} • Reakce: {r['reactions_received']}"
                )
            emb.description = "\n".join(lines)
        emb.set_footer(text=f"VŠB Discord • Stránka {self.page + 1}/{self.max_page + 1}")
        return emb

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, itx: Interaction, _: discord.ui.Button):
        if self.page > 0:
            self.page -= 1
        await itx.response.edit_message(embed=await self.render(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, itx: Interaction, _: discord.ui.Button):
        if self.page < self.max_page:
            self.page += 1
        await itx.response.edit_message(embed=await self.render(), view=self)


async def setup(bot: commands.Bot):
    await bot.add_cog(EconomyCog(bot))
