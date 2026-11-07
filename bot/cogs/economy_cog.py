# bot/cogs/economy_cog.py
#
# XP vs POINTS (single source of truth, see also economy_queries.py):
#   * xp     — PASSIVE activity metric. Auto-earned from messages & received
#              reactions. Drives `level` and the activity leaderboard. Never spent.
#   * points — the GAME CURRENCY for casino / gambling / shop. Activity grants a
#              small, consistent amount of points too, but games never touch xp.
# This cog only *grants* xp (+ a little points) for activity. Spending/winning of
# points happens exclusively in the casino/gambling/shop cogs.
#
# TUNING lives in bot_config, not here: every number below comes from the
# ``economy`` section of the web-editable overlay (see bot/utils/economy_logic.py
# and docs/2026-07-28-db-kontrakt-web.md §3). The defaults reproduce the exact
# behaviour this cog had before the section existed, so nothing changes until
# somebody edits it from the web.
from __future__ import annotations

import logging
import time
from typing import ClassVar

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.economy_queries import EconomyQueries
from bot.utils.economy_logic import (
    ActivityWindow,
    build_economy_defaults,
    clamp_to_daily_cap,
    compute_message_award,
    compute_reaction_award,
    merge_economy,
    normalize_economy_config,
    should_award_reaction,
)

logger = logging.getLogger(__name__)

# Unified embed palette (a convention shared across cogs).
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
    """Small helper: a uniform user embed (color, timestamp, footer, avatar)."""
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
        # Base defaults = env vars = exactly what this cog did before the
        # bot_config section existed. Registered as the overlay whitelist in
        # cog_load; the web can then deep-merge on top of it.
        self.base_economy = build_economy_defaults(bot.config)
        self.econ = normalize_economy_config(self.base_economy)
        # Reload marker of the config service the current `econ` came from.
        self._econ_reloads = -1
        # Sliding window of awarded messages per user (diminishing returns).
        self._activity = ActivityWindow()
        # Also sets the daily reward (section `economy.daily`) — see `_apply_econ`.
        self._apply_econ()
        self._last_msg_ts: dict[int, float] = {}
        # key: (reactor_id, author_id) -> last awarded timestamp
        self._last_rx_ts: dict[tuple[int, int], float] = {}
        # Opportunistic eviction: every N cooldown checks, sweep entries whose
        # cooldown window has already elapsed so the dicts stay bounded.
        self._sweep_every = 512
        self._sweep_counter = 0

    # ------------------------------------------------------------------ #
    # Configuration (bot_config overlay, section "economy")
    # ------------------------------------------------------------------ #

    def _apply_econ(self) -> None:
        """Mirror the normalized config onto the attributes the cog reads.

        Kept as plain attributes (not properties) because they are part of this
        cog's tested surface and other code sets them directly in tests.
        """
        self.enabled = bool(self.econ["enabled"])
        self.cooldown = self.econ["message"]["cooldown_sec"]
        # cooldown for *receiving* reaction XP, keyed per (reactor, author) pair
        # so two users cannot farm each other by spamming reactions.
        self.reaction_cooldown = self.econ["reaction"]["cooldown_sec"]
        self.xp_msg = self.econ["message"]["xp"]
        self.pt_msg = self.econ["message"]["points"]
        self.xp_rx = self.econ["reaction"]["xp"]
        self.pt_rx = self.econ["reaction"]["points"]
        self.daily_cap = self.econ["daily_cap_xp"]
        # Daily reward — formerly three constants from `bot.config` that could not
        # be changed without a deploy. `build_economy_defaults` still takes them
        # from `bot.config` as defaults, so existing deployments do not shift.
        self.daily_reward = self.econ["daily"]["base"]
        self.daily_streak_bonus = self.econ["daily"]["streak_bonus"]
        self.daily_cooldown_hours = self.econ["daily"]["cooldown_hours"]

    def _refresh_econ(self) -> None:
        """Pick up a new ``economy`` section after the 60 s overlay poll.

        Cheap: only rebuilds when the config service's reload counter moved.
        A missing/broken service leaves the current config untouched — the
        economy must keep working when the DB or the overlay is down.
        """
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is None or service.reloads == self._econ_reloads:
                return
            self._econ_reloads = service.reloads
            # Layered over base_economy, never over the shipped literals: an
            # overlay that is missing (registration failed, DB was down) must
            # not silently discard an XP_PER_MESSAGE set in the deployment.
            self.econ = merge_economy(self.base_economy, service.section("economy"))
            self._apply_econ()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Economy config refresh failed (keeping current): %s", e)

    async def cog_load(self):
        """Initialize schema, register config defaults and sync commands."""
        if database_service.pool is not None:
            await EconomyQueries.ensure_schema(database_service.pool)
        # Contribute the "economy" defaults to the web-editable overlay. Without
        # this the key is not whitelisted and the web could not tune anything.
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is not None:
                service.register_defaults("economy", self.base_economy)
                await service.reload(force=True)
                self._refresh_econ()
                logger.info("Economy config section registered (overlay-tunable)")
        except Exception as e:
            logger.warning("Economy config registration failed (using defaults): %s", e)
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
        window = getattr(self, "_activity", None)
        if window is not None:
            window.sweep(now, self.econ["diminishing"]["window_min"] * 60)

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
        self._refresh_econ()
        if not self.enabled or message.guild is None or message.author.bot:
            return
        # Silently skip when DB is unavailable instead of spamming error logs.
        if database_service.pool is None:
            return
        if not self._can_award_message(message.author.id):
            return

        try:
            # Diminishing returns: how many awards this user already got inside
            # the window (the current one counts). Recorded only for awards that
            # passed the cooldown, so the window stays small.
            recent = 1
            dim = self.econ["diminishing"]
            if dim["enabled"]:
                recent = self._activity.record(
                    message.author.id, time.time(), dim["window_min"] * 60
                )

            award = compute_message_award(message.content, self.econ, recent_count=recent)
            if award["xp"] <= 0 and award["points"] <= 0:
                return

            # Get stats with proper int user_id
            st = await EconomyQueries.get_stats(database_service.pool, message.author.id)
            todays = st.get("daily_xp", 0) if st else 0

            xp = clamp_to_daily_cap(award["xp"], todays, self.daily_cap)
            if xp <= 0 and self.daily_cap > 0:
                return

            await EconomyQueries.add_message_xp(
                database_service.pool, message.author.id, xp, award["points"]
            )
        except Exception as e:
            logger.error(f"Error awarding message XP: {e}")

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        """Award XP for reactions received."""
        self._refresh_econ()
        if not self.enabled or reaction.message.guild is None:
            return
        author = reaction.message.author
        if author.bot:
            return
        # Self-reactions, bot reactors and (optionally) fresh alt accounts.
        allowed, _reason = should_award_reaction(
            self.econ,
            reactor_is_bot=bool(getattr(user, "bot", False)),
            reactor_id=user.id,
            author_id=author.id,
            reactor_created_at=getattr(user, "created_at", None),
            now=discord.utils.utcnow(),
        )
        if not allowed:
            return
        # Silently skip when DB is unavailable instead of spamming error logs.
        if database_service.pool is None:
            return
        # Anti-farm: rate-limit XP per (reactor, author) pair.
        if not self._can_award_reaction(user.id, author.id):
            return

        try:
            award = compute_reaction_award(self.econ)
            if award["xp"] <= 0 and award["points"] <= 0:
                return

            st = await EconomyQueries.get_stats(database_service.pool, author.id)
            todays = st.get("daily_xp", 0) if st else 0

            xp = clamp_to_daily_cap(award["xp"], todays, self.daily_cap)
            if xp <= 0 and self.daily_cap > 0:
                return

            meta = f"emoji={reaction.emoji}, by={user.id}"
            await EconomyQueries.add_reaction_received(
                database_service.pool, author.id, xp, award["points"], meta
            )
        except Exception as e:
            logger.error(f"Error awarding reaction XP: {e}")

    # --- Slash Commands ---
    group = app_commands.Group(name="xp", description="XP / points")

    @group.command(name="me", description="Show your XP and points")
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
                value=f"**{st.get('daily_xp', 0)}** / {self.daily_cap or '∞'}",
                inline=True,
            )
            await itx.followup.send(embed=emb, ephemeral=True)
        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            await itx.followup.send("Chyba při načítání dat.", ephemeral=True)

    @group.command(name="top", description="Leaderboard by XP/points (paginated)")
    @app_commands.describe(by="What to sort by")
    @app_commands.choices(
        by=[
            app_commands.Choice(name="XP", value="xp"),
            app_commands.Choice(name="Points", value="points"),
            app_commands.Choice(name="Messages", value="messages"),
            app_commands.Choice(name="Reactions received", value="reactions_received"),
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

    @group.command(name="balance", description="Show your points balance")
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

    @group.command(name="daily", description="Claim your daily points reward (every 24 h)")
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

    @group.command(name="pay", description="Transfer points to another user")
    @app_commands.describe(user="Recipient", amount="Number of points")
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
    _LABELS: ClassVar[dict[str, str]] = {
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
