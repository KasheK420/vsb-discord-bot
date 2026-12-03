"""STAFF-only management of the "funny GIF pool" (table ``gif_pool``). Admins
curate a list of GIF URLs; the AI mention handler (bot/cogs/ai.py) occasionally
replies with a random GIF from this pool instead of calling the model — a cheap
easter egg that also saves AI tokens. See config.ai_random_gif_chance.

Commands (class-level group ``/gifpool``, guild_only + Manage Server):
  * /gifpool add <url>     — add a GIF URL to the pool (validated as a GIF/CDN link)
  * /gifpool list          — paginated list of pool entries (id + url preview)
  * /gifpool remove <id>   — remove an entry by id
  * /gifpool count         — how many GIFs are in the pool

Registration/sync is NOT handled here: the central guild-only sync lives in
main, and the cog is added in service_loader (see module-level TODO there).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.gifpool_queries import GifPoolQueries

logger = logging.getLogger(__name__)

# How many entries to show per /gifpool list page.
PAGE_SIZE = 15

# Hosts we accept as "looks like a GIF source" even without a .gif suffix.
_GIF_HOSTS = (
    "tenor.com",
    "klipy.com",
    "static.klipy.com",
    "giphy.com",
    "media.giphy.com",
    "cdn.discordapp.com",
    "media.discordapp.net",
    "media.tenor.com",
    "c.tenor.com",
)


# --------------------------------------------------------------------------- #
# Pure helper (Discord/DB-free — unit-tested in tests/test_gifpool.py)
# --------------------------------------------------------------------------- #


def looks_like_gif_url(url: str) -> bool:
    """Pure & defensive: True iff ``url`` looks like an http(s) link to a GIF.

    Accepted when the URL is a valid http(s) link AND either:
      * the path ends in ``.gif`` (optionally with query string), or
      * the host is a known GIF provider / Discord CDN (tenor, giphy, discord).

    Never raises — returns False on junk/empty input.
    """
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc:
        return False
    host = parsed.netloc.lower()
    path = (parsed.path or "").lower()
    if re.search(r"\.gif($|[?#])", path):
        return True
    return any(host == h or host.endswith("." + h) for h in _GIF_HOSTS)


class GifPoolCog(commands.Cog):
    # CLASS-LEVEL /gifpool slash command group (STAFF).
    # guild_only + Manage Server as the Discord-level gate. Registration/sync is
    # NOT handled by the cog; the central guild-only sync lives in main.
    gifpool = app_commands.Group(
        name="gifpool",
        description="Manage the pool of funny GIFs (staff)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def embed_logger(self):
        return getattr(self.bot, "embed_logger", None)

    async def cog_load(self) -> None:
        """Bootstrap the gif_pool schema (graceful when DB is unavailable)."""
        try:
            await GifPoolQueries.ensure_schema(database_service.pool)
        except Exception:
            logger.exception("GifPoolCog: ensure_schema failed")

    # ----------------------------------------------------------- commands #

    @gifpool.command(name="add", description="Add a GIF to the pool (GIF link)")
    @app_commands.describe(url="GIF link (tenor/giphy/discord or .gif)")
    async def gifpool_add(self, interaction: Interaction, url: str) -> None:
        url = (url or "").strip()
        if not looks_like_gif_url(url):
            return await interaction.response.send_message(
                "❌ To nevypadá jako odkaz na GIF. Použij odkaz z **Tenoru/Giphy**, "
                "z **Discord CDN**, nebo přímý odkaz končící na `.gif`.",
                ephemeral=True,
            )

        if database_service.pool is None:
            return await interaction.response.send_message(
                "⚠️ Databáze není dostupná, GIF teď nemůžu uložit.", ephemeral=True
            )

        try:
            gif_id = await GifPoolQueries.add(
                database_service.pool,
                interaction.guild_id,
                url,
                interaction.user.id,
            )
        except Exception as e:
            logger.exception("gifpool_add failed")
            if self.embed_logger:
                from bot.services.logging_service import LogLevel

                await self.embed_logger.log_error(
                    service="GIF Pool",
                    error=e,
                    context=f"gifpool add failed - user: {interaction.user.id}",
                )
            return await interaction.response.send_message(
                f"❌ Nepodařilo se přidat GIF: {e}", ephemeral=True
            )

        if self.embed_logger:
            from bot.services.logging_service import LogLevel

            await self.embed_logger.log_custom(
                service="GIF Pool",
                title="GIF přidán do poolu",
                description=f"<@{interaction.user.id}> přidal GIF do poolu",
                level=LogLevel.SUCCESS,
                fields={"ID": str(gif_id), "URL": url[:200]},
            )

        await interaction.response.send_message(
            f"✅ GIF přidán do poolu (ID **{gif_id}**).", ephemeral=True
        )

    @gifpool.command(name="list", description="List GIFs in the pool")
    @app_commands.describe(page="Page (from 1)")
    async def gifpool_list(self, interaction: Interaction, page: int | None = 1) -> None:
        try:
            rows = await GifPoolQueries.list(database_service.pool, interaction.guild_id)
        except Exception as e:
            logger.exception("gifpool_list failed")
            return await interaction.response.send_message(
                f"❌ Nepodařilo se načíst pool: {e}", ephemeral=True
            )

        if not rows:
            return await interaction.response.send_message(
                "📭 Pool je prázdný. Přidej GIF přes `/gifpool add`.", ephemeral=True
            )

        total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        p = max(1, min(int(page or 1), total_pages))
        start = (p - 1) * PAGE_SIZE
        chunk = rows[start : start + PAGE_SIZE]

        lines = [f"**#{r['id']}** — {r['url']}" for r in chunk]
        embed = discord.Embed(
            title=f"🎞️ GIF pool ({len(rows)} celkem)",
            description="\n".join(lines)[:4000],
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Stránka {p}/{total_pages}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @gifpool.command(name="remove", description="Remove a GIF from the pool by ID")
    @app_commands.describe(gif_id="GIF ID (see /gifpool list)")
    async def gifpool_remove(self, interaction: Interaction, gif_id: int) -> None:
        if database_service.pool is None:
            return await interaction.response.send_message(
                "⚠️ Databáze není dostupná.", ephemeral=True
            )
        try:
            removed = await GifPoolQueries.remove(
                database_service.pool, gif_id=gif_id, guild_id=interaction.guild_id
            )
        except Exception as e:
            logger.exception("gifpool_remove failed")
            return await interaction.response.send_message(
                f"❌ Nepodařilo se odebrat GIF: {e}", ephemeral=True
            )

        if removed:
            if self.embed_logger:
                from bot.services.logging_service import LogLevel

                await self.embed_logger.log_custom(
                    service="GIF Pool",
                    title="GIF odebrán z poolu",
                    description=f"<@{interaction.user.id}> odebral GIF z poolu",
                    level=LogLevel.INFO,
                    fields={"ID": str(gif_id)},
                )
            await interaction.response.send_message(
                f"🗑️ GIF s ID **{gif_id}** odebrán.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"❓ Žádný GIF s ID **{gif_id}** v poolu není.", ephemeral=True
            )

    @gifpool.command(name="count", description="How many GIFs are in the pool")
    async def gifpool_count(self, interaction: Interaction) -> None:
        try:
            n = await GifPoolQueries.count(database_service.pool, interaction.guild_id)
        except Exception as e:
            logger.exception("gifpool_count failed")
            return await interaction.response.send_message(
                f"❌ Nepodařilo se spočítat pool: {e}", ephemeral=True
            )
        await interaction.response.send_message(f"🎞️ V poolu je **{n}** GIFů.", ephemeral=True)
