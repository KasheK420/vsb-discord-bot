# bot/cogs/verification.py
import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.services.onboarding_service import OnboardingService

from ..services.logging_service import LogLevel


def format_verify_status(row: dict | None) -> dict:
    """Pure helper: turn a ``users`` row (or None) into display fields.

    Kept Discord/DB-free so it is unit-testable. ``row`` is the mapping returned
    by ``SELECT * FROM users WHERE id = $1`` (or ``None`` when the user is not in
    the database). Returns a dict with Czech/English display strings.
    """
    if not row:
        return {
            "verified": False,
            "status": "❌ Neověřený / Not verified",
            "type": "—",
            "login": "—",
            "verified_at": "—",
        }

    activity = row.get("activity")
    user_type = row.get("type")
    verified_at = row.get("verified_at")

    return {
        "verified": activity == 1,
        "status": "✅ Ověřený / Verified" if activity == 1 else "❌ Neaktivní / Inactive",
        "type": "Učitel / Teacher" if user_type == 2 else "Student",
        "login": row.get("login") or "—",
        "verified_at": (
            verified_at.strftime("%Y-%m-%d %H:%M UTC")
            if hasattr(verified_at, "strftime")
            else "—"
        ),
    }


class VerificationCog(commands.Cog):
    """Verification and onboarding commands (slash-only)"""

    def __init__(self, bot, onboarding: OnboardingService | None):
        self.bot = bot
        self.onboarding = onboarding

    @property
    def embed_logger(self):
        """Get embed logger from bot"""
        return getattr(self.bot, "embed_logger", None)

    @property
    def db_pool(self):
        """Best-effort access to the shared asyncpg pool (may be None).

        Prefers an attribute set on the bot (used in tests), otherwise falls
        back to the shared ``database_service`` singleton used everywhere else.
        """
        pool = getattr(self.bot, "db_pool", None)
        if pool is not None:
            return pool
        try:
            from bot.database.database_service import database_service

            return database_service.pool
        except Exception:
            return None

    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.command(
        name="setup_verification",
        description="Post the verification message with VSB SSO button in the configured welcome channel",
    )
    async def setup_verification(self, interaction: Interaction):
        if not self.onboarding:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=Exception("Onboarding service not available"),
                    context=f"setup_verification command by {interaction.user.id}",
                )
            return await interaction.response.send_message(
                "❌ Onboarding service not available.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)

        try:
            await self.onboarding.ensure_verification_message(self.bot)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Verification Commands",
                    title="Verification Message Posted",
                    description=f"<@{interaction.user.id}> posted verification message in welcome channel",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "/setup_verification",
                        "Executed By": f"<@{interaction.user.id}>",
                        "Channel": f"<#{self.bot.config.verification_channel_id}>",
                        "Status": "✅ Posted successfully",
                    },
                )

            await interaction.followup.send("✅ Verification message posted", ephemeral=True)

        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=e,
                    context=f"setup_verification command failed - executed by {interaction.user.id}",
                )
            await interaction.followup.send(
                f"❌ Failed to post verification message: {e}", ephemeral=True
            )

    @app_commands.command(
        name="verify_status",
        description="Zjisti stav ověření / Check verification status",
    )
    @app_commands.describe(user="Koho zkontrolovat (jen pro správce) / User to check (admins only)")
    async def verify_status(self, interaction: Interaction, user: discord.Member | None = None):
        """Show a user's verification status.

        Without ``user`` everyone may check themselves. Checking *someone else*
        requires administrator permission (avoids leaking who is verified).
        """
        target = user or interaction.user

        # Only admins may inspect other members.
        if user is not None and user.id != interaction.user.id:
            perms = getattr(interaction.user, "guild_permissions", None)
            if not (perms and perms.administrator):
                return await interaction.response.send_message(
                    "❌ Stav jiného uživatele může zjišťovat jen správce.\n"
                    "Only administrators can check another user's status.",
                    ephemeral=True,
                )

        pool = self.db_pool
        if pool is None:
            return await interaction.response.send_message(
                "⚠️ Databáze je dočasně nedostupná. Zkus to prosím později.\n"
                "Database is temporarily unavailable. Please try again later.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT * FROM users WHERE id = $1", target.id)
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=e,
                    context=f"verify_status DB query failed for {target.id}",
                )
            return await interaction.followup.send(
                "❌ Nepodařilo se načíst stav z databáze.\n"
                "Failed to load status from the database.",
                ephemeral=True,
            )

        info = format_verify_status(dict(row) if row else None)

        embed = discord.Embed(
            title="🔒 Stav ověření / Verification status",
            color=discord.Color.green() if info["verified"] else discord.Color.orange(),
        )
        embed.add_field(name="Uživatel / User", value=target.mention, inline=False)
        embed.add_field(name="Stav / Status", value=info["status"], inline=True)
        embed.add_field(name="Typ / Type", value=info["type"], inline=True)
        embed.add_field(name="VSB Login", value=info["login"], inline=True)
        embed.add_field(name="Ověřeno / Verified at", value=info["verified_at"], inline=True)

        if not info["verified"]:
            embed.set_footer(
                text="Ověř se tlačítkem v ověřovacím kanálu. / Verify via the button in the verification channel."
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_app_command_error(
        self, interaction: Interaction, error: app_commands.AppCommandError
    ):
        from discord.app_commands import errors

        if self.embed_logger:
            await self.embed_logger.log_error(
                service="Verification Commands",
                error=error,
                context=f"Verification command error - User: {interaction.user.id}, Command: {getattr(interaction.command, 'name', 'unknown')}",
            )

        if isinstance(error, errors.MissingPermissions):
            try:
                await interaction.response.send_message(
                    "❌ You don't have permission to use this command.", ephemeral=True
                )
            except Exception:
                try:
                    await interaction.followup.send(
                        "❌ You don't have permission to use this command.", ephemeral=True
                    )
                except Exception:
                    pass
        else:
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "❌ Command failed unexpectedly.", ephemeral=True
                    )
                else:
                    await interaction.response.send_message(
                        "❌ Command failed unexpectedly.", ephemeral=True
                    )
            except Exception:
                pass
