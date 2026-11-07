# bot/cogs/verification.py
import contextlib
import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.queries.reverification_queries import ReverificationQueries, current_campaign
from bot.services.onboarding_service import OnboardingService

from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)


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
            verified_at.strftime("%Y-%m-%d %H:%M UTC") if hasattr(verified_at, "strftime") else "—"
        ),
    }


class VerificationCog(commands.Cog):
    """Verification and onboarding commands (slash-only)"""

    # User-facing command group. Class-level so discord.py auto-registers it when
    # the cog is added; central guild-only sync lives in main._sync_app_commands.
    # No default_permissions — any verified member may use these. No per-cog
    # tree.add_command / tree.sync here.
    verify = app_commands.Group(
        name="verify",
        description="VŠB verification",
        guild_only=True,
    )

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

    @verify.command(
        name="status",
        description="Check verification status",
    )
    @app_commands.describe(user="User to check (admins only)")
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

    @verify.command(name="claim", description="Claim Host or Absolvent role")
    @app_commands.describe(role_type="Role to claim")
    @app_commands.choices(
        role_type=[
            app_commands.Choice(name="Host", value="host"),
            app_commands.Choice(name="Absolvent", value="absolvent"),
        ]
    )
    async def claim_role(self, interaction: Interaction, role_type: str):
        """Allow verified users to claim Host or Absolvent roles."""
        from bot.cogs.auth_management_cog import AuthManagementCog, user_is_active

        user_id = str(interaction.user.id)
        config = getattr(self.bot, "config", None)

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná, zkus to prosím později. / Database is unavailable.",
                ephemeral=True,
            )
            return

        # Check if user is verified (users.id is BIGINT — query with int)
        try:
            async with self.db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT activity FROM users WHERE id = $1", interaction.user.id
                )
        except Exception as e:
            logger.error(f"claim_role: verification check failed for {user_id}: {e}")
            await interaction.response.send_message(
                "❌ Nepodařilo se ověřit tvůj stav. Zkus to prosím později.",
                ephemeral=True,
            )
            return

        # There used to be a `user_is_active(row)` condition here, i.e.
        # `activity == 1`. It blocked the command for exactly the people it is
        # meant for: after the re-verification campaign a person has
        # `activity = 0`, so they could not take the Host/Absolvent role, and that
        # is the only remaining path for someone who no longer studies. After
        # August 2026 this affected 3,063 people. The button in the verification
        # channel never had that condition, so it could be bypassed; nobody just
        # knew. Two paths to the same thing must behave the same.
        #
        # `row` is still used only to decide which message to send to whom.
        byl_overen = user_is_active(row)

        # Resolve the requested role
        if role_type == "host":
            role_id = getattr(config, "host_role_id", None)
            role_name = "Host"
        else:
            role_id = getattr(config, "absolvent_role_id", None)
            role_name = "Absolvent"

        if not role_id:
            await interaction.response.send_message(
                f"Role {role_name} není nakonfigurována. / {role_name} role not configured.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "⚠️ Tento příkaz lze použít jen na serveru.", ephemeral=True
            )
            return

        role = guild.get_role(int(role_id))
        if not role:
            await interaction.response.send_message(
                f"Role {role_name} nebyla nalezena. / {role_name} role not found.",
                ephemeral=True,
            )
            return

        if role in interaction.user.roles:
            # They have the role, but may still be missing the rest of their roles:
            # the campaign took them and they took Host before restoring existed.
            # This used to just reply "you already have it" and stop, so they had
            # no way to get their own roles back. The button worked around it
            # with two clicks (remove, add), which looked like a bug, not a fix.
            auth_cog_ = self.bot.get_cog(AuthManagementCog.__name__)
            dodatecne: list[str] = []
            if auth_cog_ is not None:
                dodatecne = await auth_cog_.restore_user_roles(
                    interaction.user, via="claim", exclude_sso=True
                )
            if dodatecne:
                await interaction.response.send_message(
                    f"Roli **{role_name}** už máš — ale našel jsem {len(dodatecne)} "
                    f"tvých rolí, které ti chyběly, a vrátil je: {', '.join(dodatecne)}.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"Roli {role_name} už máš. / You already have the {role_name} role.",
                    ephemeral=True,
                )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            await interaction.user.add_roles(role, reason=f"Claimed {role_name} role")
        except discord.Forbidden:
            logger.error(f"claim_role: missing permission to add {role_name} to {user_id}")
            await interaction.followup.send(
                "⛔ Nemám oprávnění přiřadit tuto roli. Kontaktuj moderátory.",
                ephemeral=True,
            )
            return
        except Exception as e:
            logger.error(f"claim_role: failed to add {role_name} to {user_id}: {e}")
            await interaction.followup.send(
                "❌ Roli se nepodařilo přiřadit. Zkus to prosím znovu.",
                ephemeral=True,
            )
            return

        # Restore the person's own roles lost during re-verification, but NOT
        # the roles granted by verification (Student/Teacher). Taking Host or
        # Absolvent says they are no longer a student; giving the student role
        # back would turn re-verification into a formality.
        auth_cog = self.bot.get_cog(AuthManagementCog.__name__)
        restored: list[str] = []
        if auth_cog is not None:
            try:
                await ReverificationQueries.record_optout(
                    self.db_pool,
                    interaction.user.id,
                    campaign=getattr(auth_cog, "campaign", None) or current_campaign(),
                    role=role_type,
                )
            except Exception as e:
                logger.warning(f"claim_role: opt-out pro {user_id} se nezapsal: {e}")
            restored = await auth_cog.restore_user_roles(
                interaction.user, via="claim", exclude_sso=True
            )

        if restored:
            msg = (
                f"✅ Byla ti přiřazena role **{role_name}** a vráceno {len(restored)} "
                "tvých původních rolí. Studentskou roli ti vrátí až nové ověření.\n"
                f"Assigned **{role_name}** and restored {len(restored)} of your own role(s)."
            )
        elif byl_overen:
            msg = (
                f"✅ Byla ti přiřazena role **{role_name}**.\n"
                f"You have been assigned the **{role_name}** role."
            )
        else:
            # An unverified person takes Host/Absolvent: typically someone whose
            # verification the campaign revoked and who no longer studies. Let
            # them know they can come back.
            msg = (
                f"✅ Byla ti přiřazena role **{role_name}**.\n"
                "Kdyby ses někdy chtěl ověřit znovu jako student, stačí "
                "tlačítko v ověřovacím kanálu — tahle role ti v tom nebrání.\n"
                f"*Assigned **{role_name}**. You can still verify as a student later.*"
            )
        await interaction.followup.send(msg, ephemeral=True)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Role Management",
                title=f"{role_name} Role Claimed",
                description=f"User claimed {role_name} role",
                level=LogLevel.INFO,
                fields={
                    "User": f"<@{user_id}>",
                    "Role": role_name,
                    "Roles Restored": ", ".join(restored) if restored else "None",
                },
            )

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
                with contextlib.suppress(Exception):
                    await interaction.followup.send(
                        "❌ You don't have permission to use this command.", ephemeral=True
                    )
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
