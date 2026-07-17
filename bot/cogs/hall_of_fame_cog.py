# bot/cogs/hall_of_fame_cog.py
from __future__ import annotations

import io
import logging
import time

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.hof_queries import HOFQueries, qualifies_for_fame
from bot.services.logging_service import LogLevel
from bot.services.message_render_service import render_message_card

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Pure (Discord-free) helpers — easy to unit test.
# --------------------------------------------------------------------------- #


def build_hof_caption(author_name: str, total: int, jump_url: str) -> str:
    """Short companion text for a Hall of Fame post.

    The rendered screenshot is the main visual, so this is intentionally
    terse: who got famed, how many stars, and a link to the original. It is
    used as the embed description so the image stays the focus.
    """
    name = (author_name or "Někdo").strip() or "Někdo"
    n = max(0, int(total))
    return (
        f"🏆 **{name}** se dostal/a do Síně slávy!\n⭐ {n} reakcí · [Přejít na zprávu]({jump_url})"
    )


def should_use_image(rendered: bytes | None) -> bool:
    """Decide whether to post the rendered screenshot as the main visual.

    Returns ``True`` only when the render produced non-empty PNG-ish bytes.
    Anything else (None on failure, empty payload) means fall back to the
    plain textual embed so HOF always posts *something*.
    """
    return bool(rendered) and isinstance(rendered, (bytes, bytearray)) and len(rendered) > 0


class HallOfFameCog(commands.Cog):
    """Posts messages that reach reaction threshold into Hall of Fame channel with an AI quip (CZ)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.hof_channel_id = getattr(bot.config, "hall_of_fame_channel_id", 0)
        self.threshold = getattr(bot.config, "fame_reaction_threshold", 20)
        # --- Rate-limit protection -------------------------------------------
        # Enumerating reactors (reaction.users()) is one API call *per reaction*
        # on the message. Running it on every on_reaction_add for a popular post
        # caused 429 storms in production. We gate the expensive count behind:
        #   * an in-memory set of already-famed messages (no API, no DB), and
        #   * a per-message cooldown so a burst of reactions can't trigger an
        #     enumeration each.
        self._famed: set[int] = set()
        # Cap for the fast-path set above; the DB ``was_posted`` check is the
        # real authority, so dropping arbitrary overflow entries is harmless
        # (worst case: one extra DB lookup for an old message).
        self._famed_max = 4096
        self._last_enum: dict[int, float] = {}
        self._enum_cooldown_sec = 60.0
        # Per-message cooldown for fetching *uncached* messages in the raw
        # reaction listener (one REST call per fetch — must be throttled too).
        self._last_fetch: dict[int, float] = {}
        self._fetch_cooldown_sec = 30.0

    async def cog_load(self):
        await HOFQueries.ensure_schema(database_service.pool)
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"HallOfFame group sync: {e}")

    async def _effective_reaction_count(self, message: discord.Message) -> int:
        """Count *unique* human reactors, excluding the author (no self-star)
        and bots. Falls back to the raw reaction sum if the gateway/cache does
        not let us enumerate reactors."""
        author_id = message.author.id
        unique: set[int] = set()
        try:
            for reaction in message.reactions:
                async for user in reaction.users():
                    if user.bot or user.id == author_id:
                        continue
                    unique.add(user.id)
            return len(unique)
        except Exception:
            # Could not enumerate (e.g. partial message) — fall back to raw sum
            # minus an estimate of one self-star if the author shows up.
            return sum(r.count for r in message.reactions)

    async def _post_to_hof(self, message: discord.Message, total: int):
        if not self.hof_channel_id:
            return
        if database_service.pool is None:
            return
        if await HOFQueries.was_posted(database_service.pool, message.id):
            return

        ch = message.guild.get_channel(self.hof_channel_id)
        if not isinstance(ch, discord.TextChannel):
            return

        author_name = message.author.display_name

        # Render the awarded message as a screenshot-style PNG (best effort).
        # The image is the *main* visual; if it fails we fall back below.
        rendered: bytes | None = None
        try:
            rendered = await render_message_card(message, stars=total)
        except Exception as e:
            logger.warning("HOF render_message_card failed: %s", e)
            rendered = None
            if self.embed_logger:
                await self.embed_logger.log_error(
                    "HallOfFame",
                    e,
                    context="render_message_card failed; falling back to text embed",
                )

        # Build a small accompaniment embed around the image. The screenshot is
        # the focus, so the embed text stays terse (author + stars + link) and
        # never pings (it's an image, but the companion text must not mention).
        emb = discord.Embed(
            title="🏆 Hall of Fame",
            description=build_hof_caption(author_name, total, message.jump_url),
            color=discord.Color.gold(),
        )
        emb.add_field(name="Reakcí", value=f"⭐ {total}", inline=True)
        emb.set_author(name=author_name, icon_url=message.author.display_avatar.url)

        try:
            if should_use_image(rendered):
                # Wrap raw PNG bytes in a BytesIO so discord.File can read it.
                file = discord.File(fp=io.BytesIO(rendered), filename="fame.png")
                emb.set_image(url="attachment://fame.png")
                sent = await ch.send(
                    embed=emb, file=file, allowed_mentions=discord.AllowedMentions.none()
                )
            else:
                # Graceful fallback: text-only embed so HOF always posts.
                emb.add_field(
                    name="Odkaz",
                    value=f"[Přejít na zprávu]({message.jump_url})",
                    inline=False,
                )
                sent = await ch.send(embed=emb, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    "HallOfFame", e, context=f"No permission to post in HOF channel {ch.id}"
                )
            return

        # Idempotent: record_post returns False if another path already inserted
        # this message (race between two reaction events). If so, delete our dup.
        inserted = await HOFQueries.record_post(
            database_service.pool,
            message_id=message.id,
            channel_id=message.channel.id,
            author_id=message.author.id,
            posted_in=ch.id,
            fame_message_id=sent.id,
            reaction_total=total,
        )
        if not inserted:
            try:
                await sent.delete()
            except Exception:
                pass
            return

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="HallOfFame",
                title="Posted to HOF",
                description=f"Message {message.id} → {sent.jump_url}",
                level=LogLevel.SUCCESS,
                fields={"Total reactions": str(total)},
            )

    async def _check_message(self, message: discord.Message):
        if not message or not message.guild or message.author.bot:
            return
        if message.channel.id == self.hof_channel_id:
            return
        if database_service.pool is None:
            return
        # 1) Already famed this run? Cheapest possible exit (no API, no DB).
        if message.id in self._famed:
            return
        # 2) Cheap pre-filter on the raw reaction sum (reads cache, no API call).
        if sum(r.count for r in message.reactions) < max(1, self.threshold):
            return
        # 3) Throttle the expensive unique-reactor enumeration per message so a
        #    burst of reactions on one popular post can't fire an API call each.
        now = time.monotonic()
        last = self._last_enum.get(message.id)
        if last is not None and (now - last) < self._enum_cooldown_sec:
            return
        self._last_enum[message.id] = now
        self._prune_cache(self._last_enum, now)
        # 4) Skip enumeration entirely if it's already in the Hall of Fame (DB).
        if await HOFQueries.was_posted(database_service.pool, message.id):
            self._mark_famed(message.id)
            return
        # 5) Only now (rarely) do the expensive unique-reactor count.
        total = await self._effective_reaction_count(message)
        if qualifies_for_fame(total, self.threshold):
            self._mark_famed(message.id)
            await self._post_to_hof(message, total)

    def _mark_famed(self, message_id: int) -> None:
        """Record a message as famed in the fast-path set, keeping it bounded.

        When the set exceeds ``_famed_max`` arbitrary entries are dropped —
        evicted messages just fall back to the DB ``was_posted`` check."""
        self._famed.add(message_id)
        while len(self._famed) > self._famed_max:
            self._famed.pop()

    @staticmethod
    def _prune_cache(cache: dict[int, float], now: float) -> None:
        """Cap memory: drop per-message cooldown entries older than 10 minutes
        once the cache grows past a small bound."""
        if len(cache) <= 512:
            return
        cutoff = now - 600
        for mid in [m for m, t in cache.items() if t < cutoff]:
            cache.pop(mid, None)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        """Entry point for fame checks.

        Uses the RAW event on purpose: ``on_reaction_add`` only fires for
        messages in the bot's in-memory message cache (~1000 most recent, empty
        after every restart), so reactions on older messages silently never
        triggered the Hall of Fame. The raw event fires for *every* reaction;
        we resolve the full message from cache when possible and fetch it
        (throttled) otherwise.
        """
        if payload.guild_id is None:
            return
        if payload.channel_id == self.hof_channel_id:
            return
        # Cheap exits that need no message object at all.
        if payload.message_id in self._famed:
            return
        if database_service.pool is None:
            return
        # No self-fame trigger: the author reacting to their own message can't
        # be the reaction that pushes it over (their reaction doesn't count).
        author_id = getattr(payload, "message_author_id", None)
        if author_id is not None and payload.user_id == author_id:
            return

        message = discord.utils.get(self.bot.cached_messages, id=payload.message_id)
        if message is None:
            # Uncached — fetching costs one REST call per event, so throttle it
            # per message just like the reactor enumeration below.
            now = time.monotonic()
            last = self._last_fetch.get(payload.message_id)
            if last is not None and (now - last) < self._fetch_cooldown_sec:
                return
            self._last_fetch[payload.message_id] = now
            self._prune_cache(self._last_fetch, now)
            channel = self.bot.get_channel(payload.channel_id)
            if channel is None or not hasattr(channel, "fetch_message"):
                return
            try:
                message = await channel.fetch_message(payload.message_id)
            except (discord.NotFound, discord.Forbidden):
                return
            except discord.HTTPException as e:
                logger.debug("HOF fetch_message failed: %s", e)
                return
        await self._check_message(message)

    # NOTE: we intentionally do NOT recheck on reaction removal — once a message
    # is famed it stays famed, and removals can only lower the count.

    # --- Slash commands ---

    group = app_commands.Group(name="hof", description="Hall of Fame – síň slávy")

    @group.command(name="top", description="Žebříček nejslavnějších autorů (top hvězdy)")
    @app_commands.describe(limit="počet výsledků (1–25)")
    async def hof_top(self, itx: Interaction, limit: int = 10):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        limit = max(1, min(25, limit))
        rows = await HOFQueries.leaderboard(database_service.pool, limit=limit)
        if not rows:
            return await itx.followup.send(
                "Síň slávy je zatím prázdná. Buď první! 🏆", ephemeral=True
            )
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for i, r in enumerate(rows, 1):
            prefix = medals.get(i, f"**{i}.**")
            lines.append(
                f"{prefix} <@{r['author_id']}> — 🏆 {r['posts']} příspěvků, ⭐ {r['stars']} reakcí"
            )
        emb = discord.Embed(
            title="🏆 Hall of Fame – top hvězdy",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        await itx.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
