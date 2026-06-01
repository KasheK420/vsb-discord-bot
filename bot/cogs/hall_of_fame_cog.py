# bot/cogs/hall_of_fame_cog.py
from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.hof_queries import HOFQueries, qualifies_for_fame
from bot.services.logging_service import LogLevel
from bot.services.message_render_service import render_message_card
from bot.utils.ai_helper import get_ai_service

logger = logging.getLogger(__name__)


class HallOfFameCog(commands.Cog):
    """Posts messages that reach reaction threshold into Hall of Fame channel with an AI quip (CZ)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.hof_channel_id = getattr(bot.config, "hall_of_fame_channel_id", 0)
        self.threshold = getattr(bot.config, "fame_reaction_threshold", 5)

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

        # Render the message card (best effort)
        file = None
        try:
            image_bytes = await render_message_card(message)
            file = discord.File(fp=image_bytes, filename="fame.png")
        except Exception as e:
            logger.warning("HOF render_message_card failed: %s", e)

        # AI quip (CZ)
        ai = get_ai_service()
        quip = ""
        try:
            if ai:
                system = "Jsi vtipný a milý moderátor českého Discordu VŠB. Odpovídej jednou větou, česky."
                user = (
                    f"Napiš krátkou vtipnou poznámku (max 1 věta) k příspěvku, který získal {total} reakcí. "
                    f"Autor: {message.author.display_name}. Buď přátelský a nezesměšňuj nikoho."
                )
                r = await ai.generate_response(
                    messages=[{"role": "user", "content": user}],
                    system_prompt=system,
                    max_tokens=60,
                    temperature=0.7,
                    model=None,  # default chat model
                )
                quip = (r["content"] or "").strip()
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error("HallOfFame", e, context="AI quip failed")
            quip = ""

        emb = discord.Embed(
            title="🏆 Hall of Fame",
            description=quip or f"{message.author.display_name} nasbíral/a **{total}** reakcí!",
            color=discord.Color.gold(),
        )
        emb.add_field(name="Odkaz", value=f"[Přejít na zprávu]({message.jump_url})", inline=False)
        emb.add_field(name="Reakcí", value=f"⭐ {total}", inline=True)
        emb.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)

        try:
            if file is not None:
                emb.set_image(url="attachment://fame.png")
                sent = await ch.send(
                    embed=emb, file=file, allowed_mentions=discord.AllowedMentions.none()
                )
            else:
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
        # cheap pre-filter on the raw sum before the more expensive unique count
        if sum(r.count for r in message.reactions) < max(1, self.threshold):
            return
        total = await self._effective_reaction_count(message)
        if qualifies_for_fame(total, self.threshold):
            await self._post_to_hof(message, total)

    @commands.Cog.listener()
    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        if reaction.message.guild is None:
            return
        await self._check_message(reaction.message)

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
