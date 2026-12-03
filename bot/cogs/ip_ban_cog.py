# bot/cogs/ip_ban_cog.py
#
# Discord front-end for the webserver IP banlist. The logic lives in
# bot/services/ip_ban_service.py; this only exposes it as slash commands.
from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.ip_ban_queries import IPBanQueries
from bot.services.ip_ban_service import (
    IPBanService,
    format_ban_line,
    get_ip_ban_service,
    parse_duration,
    set_ip_ban_service,
)

logger = logging.getLogger(__name__)


class IPBanCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.service = get_ip_ban_service() or IPBanService(
            embed_logger=getattr(bot, "embed_logger", None)
        )
        set_ip_ban_service(self.service)

    async def cog_load(self):
        await self.service.setup()

    async def cog_unload(self):
        await self.service.stop()

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Server-side admin gate: ``default_permissions`` alone can be re-assigned in Discord."""
        perms = getattr(interaction.user, "guild_permissions", None)
        if interaction.guild is not None and perms is not None and perms.administrator:
            return True
        await interaction.response.send_message(
            "⛔ Tento příkaz je jen pro administrátory.", ephemeral=True
        )
        return False

    ipban = app_commands.Group(
        name="ipban",
        description="IP address banlist for the web server",
        default_permissions=discord.Permissions(administrator=True),
    )

    @ipban.command(name="add", description="Block an IP address or range")
    @app_commands.rename(duvod="reason", doba="duration")
    @app_commands.describe(
        ip="IP address or CIDR range (e.g. 1.2.3.4 or 1.2.3.0/24)",
        duvod="Reason for the ban",
        doba="30m / 12h / 7d / 2w, or empty for a permanent ban",
    )
    async def add(
        self,
        interaction: Interaction,
        ip: str,
        duvod: str = "Ručně přidáno",
        doba: str | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        ok, msg = await self.service.ban(
            ip,
            reason=duvod,
            added_by=str(interaction.user),
            duration=parse_duration(doba),
        )
        await interaction.followup.send(("✅ " if ok else "⚠️ ") + msg, ephemeral=True)

    @ipban.command(name="remove", description="Unblock an IP address")
    @app_commands.describe(ip="IP address or CIDR range to unblock")
    async def remove(self, interaction: Interaction, ip: str):
        await interaction.response.defer(ephemeral=True)
        ok, msg = await self.service.unban(ip)
        await interaction.followup.send(("✅ " if ok else "⚠️ ") + msg, ephemeral=True)

    @ipban.command(name="list", description="Show the banlist")
    @app_commands.rename(strana="page")
    @app_commands.describe(strana="Page of the list (15 per page)")
    async def list_cmd(self, interaction: Interaction, strana: int = 1):
        await interaction.response.defer(ephemeral=True)
        page = max(1, strana)
        rows = await IPBanQueries.list_bans(database_service.pool, limit=15, offset=(page - 1) * 15)
        total = await IPBanQueries.count(database_service.pool)
        if not rows:
            return await interaction.followup.send(
                "Banlist je prázdný." if total == 0 else "Na téhle stránce nic není.",
                ephemeral=True,
            )
        embed = discord.Embed(
            title="🚫 Banlist webserveru",
            description="\n".join(format_ban_line(r) for r in rows),
            color=discord.Color.red(),
        )
        embed.set_footer(
            text=f"Strana {page} · celkem {total} · ☁️ = i na Cloudflare, 🖥️ = jen lokálně"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @ipban.command(name="check", description="Check the status of a specific IP")
    @app_commands.describe(ip="IP address or CIDR range to check")
    async def check(self, interaction: Interaction, ip: str):
        await interaction.response.defer(ephemeral=True)
        row = await IPBanQueries.get(database_service.pool, ip)
        if row is None:
            return await interaction.followup.send(f"`{ip}` na banlistu není.", ephemeral=True)
        await interaction.followup.send(format_ban_line(row), ephemeral=True)

    @ipban.command(name="status", description="Protection status and Cloudflare connection")
    async def status(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        total = await IPBanQueries.count(database_service.pool)
        cf_ok, cf_msg = await self.service.cloudflare.verify()
        embed = discord.Embed(
            title="🛡️ Ochrana webserveru",
            color=discord.Color.green() if cf_ok else discord.Color.orange(),
        )
        embed.add_field(name="Banů v databázi", value=str(total))
        embed.add_field(name="V paměti (aktivní)", value=str(self.service.cached_count))
        embed.add_field(
            name="Cloudflare",
            value=("✅ " if cf_ok else "⚠️ ") + cf_msg[:200],
            inline=False,
        )
        embed.add_field(
            name="GEO blokace",
            value=(
                "❌ Neaktivní — „jen evropské země“ je allowlist, který jde vyjádřit "
                "pouze WAF custom rule. Token na to nemá oprávnění "
                "(`Zone → Firewall Services → Edit`)."
            ),
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(IPBanCog(bot))
