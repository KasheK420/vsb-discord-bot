"""One error handler for every slash command and context menu.

discord.py 2.x never dispatches an ``app_command_error`` event, so the cog
listeners that used to "handle" these errors were dead code: a failed
permission check left people with "The application did not respond" and an
exception after ``defer()`` left the spinner running forever.
"""

from __future__ import annotations

import logging
from contextlib import suppress

import discord
from discord import app_commands

logger = logging.getLogger(__name__)


def user_message(error: app_commands.AppCommandError) -> tuple[str, bool]:
    """Czech text for the user and whether the error is worth logging. Pure."""
    if isinstance(error, app_commands.MissingPermissions | app_commands.MissingAnyRole):
        return "❌ Na tenhle příkaz nemáš oprávnění.", False
    if isinstance(error, app_commands.MissingRole):
        return "❌ Na tenhle příkaz nemáš potřebnou roli.", False
    if isinstance(error, app_commands.BotMissingPermissions):
        perms = ", ".join(error.missing_permissions)
        return f"❌ Botovi tady chybí oprávnění: {perms}.", True
    if isinstance(error, app_commands.CommandOnCooldown):
        return f"⏳ Zpomal, zkus to znovu za {error.retry_after:.0f} s.", False
    if isinstance(error, app_commands.NoPrivateMessage):
        return "Tenhle příkaz funguje jen na serveru.", False
    if isinstance(error, app_commands.CheckFailure):
        return "❌ Tenhle příkaz tady nebo teď použít nemůžeš.", False
    if isinstance(error, app_commands.TransformerError):
        return "❌ Tuhle hodnotu nerozumím, zkontroluj zadání.", False
    return "❌ Příkaz selhal. Chyba je zalogovaná, zkus to prosím za chvíli.", True


class VSBCommandTree(app_commands.CommandTree):
    """Command tree whose ``on_error`` answers the user and logs unexpected failures."""

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        text, log_it = user_message(error)
        command = getattr(interaction.command, "qualified_name", "?")
        if log_it:
            original = getattr(error, "original", error)
            logger.error("App command /%s failed: %r", command, original, exc_info=original)
            embed_logger = getattr(self.client, "embed_logger", None)
            if embed_logger is not None:
                with suppress(Exception):
                    await embed_logger.log_error(
                        service="App Commands",
                        error=original if isinstance(original, Exception) else error,
                        context=f"/{command} by {interaction.user.id}",
                    )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass
