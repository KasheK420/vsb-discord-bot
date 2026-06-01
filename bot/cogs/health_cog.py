# bot/cogs/health_cog.py
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..services.health_service import HealthMonitorService
from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)

class HealthCog(commands.Cog):
    """Slash commands + startup for Health Monitor."""

    def __init__(self, bot: commands.Bot, config):
        self.bot = bot
        self.config = config
        self.health: Optional[HealthMonitorService] = None

    async def cog_load(self):
        # Start the monitor as the cog loads
        self.health = HealthMonitorService(self.bot, self.config)
        await self.health.start()
        logger.info("[Health] monitor started")

        # Optional: register your core services into registry so they show up
        # Example:
        # self.health.register_service("Moderation", ok=True, details="loaded")

    async def cog_unload(self):
        if self.health:
            await self.health.stop()
            logger.info("[Health] monitor stopped")

    def _is_mod(self, user: discord.abc.User) -> bool:
        """True for members with Manage Server / admin. Robust mimo guildu."""
        perms = getattr(user, "guild_permissions", None)
        if perms is None:
            return False
        return bool(perms.manage_guild or perms.administrator)

    @app_commands.command(name="health", description="Zobrazí/aktualizuje health embed.")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(action="snapshot = jen tobě / refresh = obnoví kanál / post = znovu publikuje")
    @app_commands.choices(action=[
        app_commands.Choice(name="snapshot", value="snapshot"),
        app_commands.Choice(name="refresh", value="refresh"),
        app_commands.Choice(name="post", value="post"),
    ])
    async def health_cmd(self, interaction: discord.Interaction, action: app_commands.Choice[str]):
        if not self._is_mod(interaction.user):
            await interaction.response.send_message("⛔ Jen pro moderátory.", ephemeral=True)
            return

        if not self.health:
            await interaction.response.send_message(
                "⚠️ Health service není inicializován.", ephemeral=True
            )
            return

        if action.value == "snapshot":
            # On-demand snímek — nikam nezasahuje, jen pošle embed jen tobě.
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                embed = await self.health.build_snapshot_embed()
                await interaction.followup.send(embed=embed, ephemeral=True)
            except Exception as e:  # noqa: BLE001
                logger.exception("[Health] snapshot failed: %s", e)
                await interaction.followup.send(
                    f"❌ Snímek se nepodařilo sestavit: {e}", ephemeral=True
                )
            return

        if action.value == "refresh":
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.health.force_refresh_now()
                await interaction.followup.send("✅ Health embed aktualizován.", ephemeral=True)
            except Exception as e:  # noqa: BLE001
                logger.exception("[Health] refresh failed: %s", e)
                await interaction.followup.send(f"❌ Obnova selhala: {e}", ephemeral=True)
            return

        if action.value == "post":
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.health.repost_message()
                await interaction.followup.send("✅ Health embed znovu publikován.", ephemeral=True)
            except Exception as e:  # noqa: BLE001
                logger.exception("[Health] repost failed: %s", e)
                await interaction.followup.send(f"❌ Publikace selhala: {e}", ephemeral=True)
            return

        await interaction.followup.send("Neznámá akce.", ephemeral=True)


async def setup(bot: commands.Bot):
    # Import your existing Config loader if needed; assume bot keeps `bot.config`
    config = getattr(bot, "config", None)
    await bot.add_cog(HealthCog(bot, config))
