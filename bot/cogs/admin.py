# bot/cogs/admin.py
import json
import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands
from discord.ui import View, button

from bot.services.service_loader import get_moderation
from bot.services.smart_moderation_service import (
    format_duration,
    parse_duration,
    validate_mod_target,
)

from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)


def _is_admin_or_mod(member: discord.Member, moderator_role_id: int = 0) -> bool:
    """
    Pure-ish permission gate for manual mod commands.

    A member may use the mod tooling when they have administrator OR any of the
    classic moderation guild permissions (kick/ban/moderate/manage messages),
    OR they explicitly hold the configured moderator role. Used as the single
    source of truth so every command shares the same whitelist.
    """
    perms = getattr(member, "guild_permissions", None)
    if perms is not None:
        if (
            perms.administrator
            or perms.kick_members
            or perms.ban_members
            or perms.moderate_members
            or perms.manage_messages
        ):
            return True
    if moderator_role_id:
        return any(r.id == moderator_role_id for r in getattr(member, "roles", []))
    return False


class AdminCog(commands.Cog):
    """Admin / moderation utilities (slash-only)"""

    def __init__(self, bot):
        self.bot = bot

    @property
    def embed_logger(self):
        """Get embed logger from bot"""
        return getattr(self.bot, "embed_logger", None)

    mod = app_commands.Group(
        name="mod",
        description="Moderace (jen staff)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    @mod.command(name="reload", description="Reload moderation configuration")
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_reload(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        mod = get_moderation()
        if not mod:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=Exception("Moderation service unavailable"),
                    context=f"mod reload command by {interaction.user.id}",
                )
            return await interaction.followup.send(
                "❌ Moderation service unavailable.", ephemeral=True
            )

        try:
            await mod.reload_configuration()
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Admin Commands",
                    title="Moderation Config Reloaded",
                    description=f"<@{interaction.user.id}> reloaded moderation configuration",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "/mod reload",
                        "Executed By": f"<@{interaction.user.id}>",
                        "Status": "✅ Success",
                    },
                )
            await interaction.followup.send("✅ Moderation configuration reloaded", ephemeral=True)
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=e,
                    context=f"mod reload command failed - executed by {interaction.user.id}",
                )
            await interaction.followup.send(f"❌ Reload failed: {e}", ephemeral=True)

    @mod.command(name="stats", description="Show moderation statistics")
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_stats(self, interaction: Interaction):
        mod = get_moderation()
        stats = mod.get_moderation_stats() if mod else {}

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Admin Commands",
                title="Moderation Stats Requested",
                description=f"<@{interaction.user.id}> requested moderation statistics",
                level=LogLevel.INFO,
                fields={
                    "Command": "/mod stats",
                    "Executed By": f"<@{interaction.user.id}>",
                    "Stats Retrieved": str(len(stats)) + " items" if stats else "unavailable",
                },
            )

        text = (
            "\n".join(f"**{k.replace('_',' ').title()}**: {v}" for k, v in stats.items())
            or "No stats available."
        )
        await interaction.response.send_message(text, ephemeral=True)

    @mod.command(name="reset_daily", description="Reset daily AI limits")
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_reset_daily(self, interaction: Interaction):
        mod = get_moderation()
        if not mod:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=Exception("Moderation service unavailable"),
                    context=f"mod reset_daily command by {interaction.user.id}",
                )
            return await interaction.response.send_message(
                "❌ Moderation service unavailable.", ephemeral=True
            )

        old_count = mod.ai_calls_today if hasattr(mod, "ai_calls_today") else 0
        mod.reset_daily_limits()

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Admin Commands",
                title="Daily AI Limits Reset",
                description=f"<@{interaction.user.id}> reset daily AI usage limits",
                level=LogLevel.SUCCESS,
                fields={
                    "Command": "/mod reset_daily",
                    "Executed By": f"<@{interaction.user.id}>",
                    "Previous Count": str(old_count),
                    "New Count": "0",
                    "Status": "✅ Reset",
                },
            )

        await interaction.response.send_message("✅ Daily AI limits reset", ephemeral=True)

    @mod.command(
        name="lockdown",
        description="Panic switch: enable slowmode on all text channels (or 0 to lift)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_lockdown(self, interaction: Interaction, slowmode_seconds: int = 30):
        """Admin panic switch — apply (or lift, with 0) slowmode across the guild."""
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            return await interaction.followup.send("❌ Guild only.", ephemeral=True)

        slowmode_seconds = max(0, min(21600, int(slowmode_seconds)))
        affected = 0
        for channel in guild.text_channels:
            try:
                if channel.permissions_for(guild.me).manage_channels:
                    await channel.edit(slowmode_delay=slowmode_seconds)
                    affected += 1
            except discord.Forbidden:
                pass
            except Exception:
                pass

        action = "lifted" if slowmode_seconds == 0 else f"{slowmode_seconds}s slowmode"
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Admin Commands",
                title="🔒 Lockdown Toggled",
                description=f"<@{interaction.user.id}> toggled lockdown ({action})",
                level=LogLevel.CRITICAL,
                fields={
                    "Command": "/mod lockdown",
                    "Executed By": f"<@{interaction.user.id}>",
                    "Slowmode": action,
                    "Channels Affected": str(affected),
                },
            )
        await interaction.followup.send(
            f"🔒 Lockdown {action} applied to {affected} channels.", ephemeral=True
        )

    @mod.command(name="mod_check", description="Run moderation analyzer on sample text")
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_check(self, interaction: Interaction, text: str):
        await interaction.response.defer(ephemeral=True)
        mod = get_moderation()
        if not mod:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=Exception("Moderation service unavailable"),
                    context=f"mod_check command by {interaction.user.id}",
                )
            return await interaction.followup.send(
                "❌ Moderation service unavailable.", ephemeral=True
            )
        try:
            score, violations = mod.analyze_text(text)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Admin Commands",
                    title="Moderation Test Executed",
                    description=f"<@{interaction.user.id}> tested moderation analyzer",
                    level=LogLevel.INFO,
                    fields={
                        "Command": "/mod_check",
                        "Executed By": f"<@{interaction.user.id}>",
                        "Test Text Length": f"{len(text)} chars",
                        "Suspicion Score": str(score),
                        "Violations Found": str(len(violations)),
                        "Violations": ", ".join(violations) if violations else "none",
                    },
                )

            out = (
                f"**Input:** `{text}`\n"
                f"**Score:** {score}\n"
                f"**Violations:** {', '.join(violations) if violations else 'none'}"
            )
            await interaction.followup.send(out, ephemeral=True)
        except Exception as e:
            logger.exception("mod_check failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=e,
                    context=f"mod_check command failed - executed by {interaction.user.id}, text: {text[:50]}...",
                )
            await interaction.followup.send(f"❌ Command failed: {e}", ephemeral=True)

    # ----------------------------------------------------------------- #
    # Shared helpers for the manual moderator tooling
    # ----------------------------------------------------------------- #
    def _moderator_role_id(self) -> int:
        try:
            return int(getattr(self.bot.config, "moderator_role_id", 0) or 0)
        except Exception:
            return 0

    def _ensure_mod(self, interaction: Interaction) -> bool:
        """True when the invoker is allowed to use manual mod commands."""
        member = interaction.user
        if not isinstance(member, discord.Member):
            return False
        return _is_admin_or_mod(member, self._moderator_role_id())

    def _check_target(self, interaction: Interaction, target: discord.abc.User) -> str | None:
        """
        Run the pure target validation against the live guild context. Returns a
        Czech error string (refusal) or None when the action may proceed.
        """
        guild = interaction.guild
        me = guild.me if guild else None
        actor = interaction.user
        target_member = guild.get_member(target.id) if guild else None

        return validate_mod_target(
            target_id=target.id,
            actor_id=actor.id,
            bot_id=self.bot.user.id if self.bot.user else 0,
            target_is_admin=bool(target_member and target_member.guild_permissions.administrator),
            target_top_role=(target_member.top_role.position if target_member else None),
            actor_top_role=(actor.top_role.position if isinstance(actor, discord.Member) else None),
            bot_top_role=(me.top_role.position if me else None),
            guild_owner_id=(guild.owner_id if guild else None),
            # Hierarchy only meaningful when the target is actually in the guild.
            require_role_hierarchy=target_member is not None,
        )

    async def _mod_log(
        self,
        *,
        action: str,
        actor: discord.abc.User,
        target: discord.abc.User | None,
        reason: str,
        level: LogLevel = LogLevel.WARNING,
        extra: dict | None = None,
        dry_run: bool = False,
    ):
        """Emit a structured manual-moderation embed to the admin/mod log."""
        if not self.embed_logger:
            return
        fields = {
            "Action": ("[DRY-RUN] " if dry_run else "") + action,
            "Moderator": f"<@{actor.id}>",
        }
        if target is not None:
            fields["Target"] = f"<@{target.id}> (`{target.id}`)"
        fields["Reason"] = (reason or "n/a")[:1000]
        if extra:
            fields.update(extra)
        try:
            await self.embed_logger.log_custom(
                service="Manual Moderation",
                title=f"{'🧪 ' if dry_run else '🛡️ '}{action}",
                description=f"<@{actor.id}> → " + (f"<@{target.id}>" if target else "(server)"),
                level=level,
                fields=fields,
            )
        except Exception:
            logger.exception("mod-log emit failed for %s", action)

    def _db_pool(self):
        try:
            from bot.database.database_service import database_service

            return getattr(database_service, "pool", None)
        except Exception:
            return None

    async def _record_event(
        self, *, user_id: int, kind: str, reason: str, moderator_id: int
    ) -> bool:
        """Persist a manual action into the shame_* audit tables. Never raises."""
        pool = self._db_pool()
        if pool is None:
            return False
        try:
            from bot.database.queries.shame_queries import ShameQueries

            await ShameQueries.add_event(
                pool,
                user_id=int(user_id),
                kind=kind,
                reason=(reason or "")[:500],
                moderator_id=int(moderator_id),
            )
            return True
        except Exception as e:
            logger.warning("Failed to persist manual mod event: %s", e)
            return False

    # ----------------------------------------------------------------- #
    # Manual moderator commands (slash, ephemeral, audited)
    # ----------------------------------------------------------------- #
    @mod.command(name="warn", description="Varovat uživatele (uloží se do historie)")
    @app_commands.describe(user="Koho varovat", reason="Důvod varování")
    async def warn(self, interaction: Interaction, user: discord.Member, reason: str):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        err = self._check_target(interaction, user)
        if err:
            return await interaction.followup.send(f"❌ {err}", ephemeral=True)

        persisted = await self._record_event(
            user_id=user.id, kind="warn", reason=reason, moderator_id=interaction.user.id
        )
        # Best-effort DM to the user.
        dm_ok = False
        try:
            await user.send(
                f"⚠️ Dostal(a) jsi varování na serveru **{interaction.guild.name}**.\n"
                f"Důvod: {reason}"
            )
            dm_ok = True
        except Exception:
            dm_ok = False

        await self._mod_log(
            action="WARN",
            actor=interaction.user,
            target=user,
            reason=reason,
            level=LogLevel.WARNING,
            extra={
                "DM doručeno": "✅" if dm_ok else "❌",
                "Uloženo": "✅" if persisted else "⚠️ DB nedostupná",
            },
        )
        await interaction.followup.send(
            f"✅ Varování uděleno <@{user.id}>." + ("" if dm_ok else " (DM se nepodařilo doručit)"),
            ephemeral=True,
        )

    @mod.command(name="warnings", description="Zobrazit historii varování uživatele")
    @app_commands.describe(user="Koho zkontrolovat")
    async def warnings(self, interaction: Interaction, user: discord.Member):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        pool = self._db_pool()
        if pool is None:
            return await interaction.followup.send(
                "❌ Databáze není dostupná, historii nelze načíst.", ephemeral=True
            )
        from bot.database.queries.shame_queries import ShameQueries

        stats = await ShameQueries.get_stats(pool, int(user.id)) or {}
        events = await ShameQueries.get_recent_events(pool, int(user.id), limit=10)

        embed = discord.Embed(
            title=f"Historie moderace • {user.display_name}",
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="Souhrn",
            value=(
                f"⚠️ Varování: **{stats.get('warnings', 0)}**\n"
                f"⏳ Timeouty: **{stats.get('timeouts', 0)}**\n"
                f"👢 Kicky: **{stats.get('kicks', 0)}**\n"
                f"🔨 Bany: **{stats.get('bans', 0)}**"
            ),
            inline=False,
        )
        if events:
            lines = []
            for ev in events:
                at = ev.get("at")
                ts = f"<t:{int(at.timestamp())}:R>" if at else "?"
                mod = f"<@{ev['moderator_id']}>" if ev.get("moderator_id") else "auto"
                reason = (ev.get("reason") or "n/a")[:80]
                lines.append(f"`{ev['kind']}` {ts} — {reason} ({mod})")
            embed.add_field(name="Posledních 10 událostí", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="Posledních 10 událostí", value="(žádné záznamy)", inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

    @mod.command(name="clearwarnings", description="Smazat všechna varování uživatele")
    @app_commands.describe(user="Komu vymazat varování")
    async def clearwarnings(self, interaction: Interaction, user: discord.Member):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        pool = self._db_pool()
        if pool is None:
            return await interaction.followup.send("❌ Databáze není dostupná.", ephemeral=True)
        from bot.database.queries.shame_queries import ShameQueries

        deleted = await ShameQueries.clear_user(pool, int(user.id))
        # Also clear in-memory warnings on the live service if present.
        mod = get_moderation()
        if mod:
            try:
                await mod.clear_user_warnings(str(user.id))
            except Exception:
                pass

        await self._mod_log(
            action="CLEAR WARNINGS",
            actor=interaction.user,
            target=user,
            reason=f"Smazáno {deleted} záznamů",
            level=LogLevel.INFO,
        )
        await interaction.followup.send(
            f"✅ Smazáno {deleted} záznamů pro <@{user.id}>.", ephemeral=True
        )

    @mod.command(name="timeout", description="Dočasně umlčet uživatele (timeout)")
    @app_commands.describe(
        user="Koho umlčet",
        duration="Doba (např. 10m, 1h, 2d, 45s)",
        reason="Důvod",
    )
    async def timeout(
        self, interaction: Interaction, user: discord.Member, duration: str, reason: str = "n/a"
    ):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        seconds = parse_duration(duration)
        if seconds is None:
            return await interaction.followup.send(
                "❌ Neplatná doba. Použij např. `10m`, `1h`, `2d`, `45s` (max 28 dní).",
                ephemeral=True,
            )
        err = self._check_target(interaction, user)
        if err:
            return await interaction.followup.send(f"❌ {err}", ephemeral=True)

        from datetime import UTC, datetime, timedelta

        until = datetime.now(UTC) + timedelta(seconds=seconds)
        try:
            await user.timeout(until, reason=f"{reason} (by {interaction.user.id})")
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění umlčet tohoto uživatele.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Timeout selhal: {e}", ephemeral=True)

        await self._record_event(
            user_id=user.id, kind="timeout", reason=reason, moderator_id=interaction.user.id
        )
        await self._mod_log(
            action="TIMEOUT",
            actor=interaction.user,
            target=user,
            reason=reason,
            level=LogLevel.WARNING,
            extra={"Doba": format_duration(seconds), "Do": f"<t:{int(until.timestamp())}:f>"},
        )
        await interaction.followup.send(
            f"✅ <@{user.id}> umlčen na {format_duration(seconds)}.", ephemeral=True
        )

    @mod.command(name="untimeout", description="Zrušit timeout uživatele")
    @app_commands.describe(user="Komu zrušit timeout")
    async def untimeout(self, interaction: Interaction, user: discord.Member):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        try:
            await user.timeout(None, reason=f"untimeout by {interaction.user.id}")
        except discord.Forbidden:
            return await interaction.followup.send("❌ Bot nemá oprávnění.", ephemeral=True)
        except Exception as e:
            return await interaction.followup.send(f"❌ Selhalo: {e}", ephemeral=True)

        await self._mod_log(
            action="UNTIMEOUT",
            actor=interaction.user,
            target=user,
            reason="manuální zrušení timeoutu",
            level=LogLevel.INFO,
        )
        await interaction.followup.send(f"✅ Timeout zrušen pro <@{user.id}>.", ephemeral=True)

    @mod.command(name="kick", description="Vyhodit uživatele ze serveru")
    @app_commands.describe(user="Koho vyhodit", reason="Důvod")
    async def kick(self, interaction: Interaction, user: discord.Member, reason: str = "n/a"):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        if (
            not interaction.user.guild_permissions.kick_members
            and not interaction.user.guild_permissions.administrator
        ):
            return await interaction.followup.send(
                "❌ Potřebuješ oprávnění Kick Members.", ephemeral=True
            )
        err = self._check_target(interaction, user)
        if err:
            return await interaction.followup.send(f"❌ {err}", ephemeral=True)
        try:
            await user.kick(reason=f"{reason} (by {interaction.user.id})")
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění vyhodit tohoto uživatele.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Kick selhal: {e}", ephemeral=True)

        await self._record_event(
            user_id=user.id, kind="kick", reason=reason, moderator_id=interaction.user.id
        )
        await self._mod_log(
            action="KICK",
            actor=interaction.user,
            target=user,
            reason=reason,
            level=LogLevel.ERROR,
        )
        await interaction.followup.send(f"✅ <@{user.id}> vyhozen.", ephemeral=True)

    @mod.command(name="ban", description="Zabanovat uživatele")
    @app_commands.describe(
        user="Koho zabanovat",
        reason="Důvod",
        delete_message_days="Kolik dní zpráv smazat (0–7)",
    )
    async def ban(
        self,
        interaction: Interaction,
        user: discord.Member,
        reason: str = "n/a",
        delete_message_days: int = 0,
    ):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        if (
            not interaction.user.guild_permissions.ban_members
            and not interaction.user.guild_permissions.administrator
        ):
            return await interaction.followup.send(
                "❌ Potřebuješ oprávnění Ban Members.", ephemeral=True
            )
        err = self._check_target(interaction, user)
        if err:
            return await interaction.followup.send(f"❌ {err}", ephemeral=True)
        days = max(0, min(7, int(delete_message_days)))
        try:
            await interaction.guild.ban(
                user, reason=f"{reason} (by {interaction.user.id})", delete_message_days=days
            )
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění zabanovat tohoto uživatele.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Ban selhal: {e}", ephemeral=True)

        await self._record_event(
            user_id=user.id, kind="ban", reason=reason, moderator_id=interaction.user.id
        )
        await self._mod_log(
            action="BAN",
            actor=interaction.user,
            target=user,
            reason=reason,
            level=LogLevel.CRITICAL,
            extra={"Smazáno zpráv": f"{days} dní"},
        )
        await interaction.followup.send(f"✅ <@{user.id}> zabanován.", ephemeral=True)

    @mod.command(name="unban", description="Odbanovat uživatele podle ID")
    @app_commands.describe(user_id="ID uživatele k odbanování", reason="Důvod")
    async def unban(self, interaction: Interaction, user_id: str, reason: str = "n/a"):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        if (
            not interaction.user.guild_permissions.ban_members
            and not interaction.user.guild_permissions.administrator
        ):
            return await interaction.followup.send(
                "❌ Potřebuješ oprávnění Ban Members.", ephemeral=True
            )
        try:
            uid = int(user_id.strip())
        except ValueError:
            return await interaction.followup.send("❌ Neplatné ID uživatele.", ephemeral=True)
        try:
            await interaction.guild.unban(
                discord.Object(id=uid), reason=f"{reason} (by {interaction.user.id})"
            )
        except discord.NotFound:
            return await interaction.followup.send(
                "❌ Tento uživatel není zabanován.", ephemeral=True
            )
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění odbanovat.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Unban selhal: {e}", ephemeral=True)

        await self._mod_log(
            action="UNBAN",
            actor=interaction.user,
            target=discord.Object(id=uid),  # type: ignore[arg-type]
            reason=reason,
            level=LogLevel.INFO,
        )
        await interaction.followup.send(f"✅ Uživatel `{uid}` odbanován.", ephemeral=True)

    @mod.command(name="purge", description="Smazat posledních N zpráv v kanálu")
    @app_commands.describe(
        count="Počet zpráv ke smazání (1–100)", user="Volitelně jen od tohoto uživatele"
    )
    async def purge(self, interaction: Interaction, count: int, user: discord.Member | None = None):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        if (
            not interaction.user.guild_permissions.manage_messages
            and not interaction.user.guild_permissions.administrator
        ):
            return await interaction.followup.send(
                "❌ Potřebuješ oprávnění Manage Messages.", ephemeral=True
            )
        channel = interaction.channel
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return await interaction.followup.send(
                "❌ Tento příkaz funguje jen v textových kanálech.", ephemeral=True
            )
        count = max(1, min(100, int(count)))
        check = (lambda m: m.author.id == user.id) if user else None
        try:
            deleted = await channel.purge(limit=count, check=check)
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění mazat zprávy.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Purge selhal: {e}", ephemeral=True)

        await self._mod_log(
            action="PURGE",
            actor=interaction.user,
            target=user,
            reason=f"Smazáno {len(deleted)} zpráv v #{getattr(channel, 'name', '?')}",
            level=LogLevel.INFO,
            extra={"Kanál": getattr(channel, "mention", "?"), "Smazáno": str(len(deleted))},
        )
        await interaction.followup.send(f"✅ Smazáno {len(deleted)} zpráv.", ephemeral=True)

    @mod.command(name="slowmode", description="Nastavit slowmode v aktuálním kanálu")
    @app_commands.describe(seconds="Sekundy mezi zprávami (0 = vypnuto, max 21600)")
    async def slowmode(self, interaction: Interaction, seconds: int):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        if (
            not interaction.user.guild_permissions.manage_channels
            and not interaction.user.guild_permissions.administrator
        ):
            return await interaction.followup.send(
                "❌ Potřebuješ oprávnění Manage Channels.", ephemeral=True
            )
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await interaction.followup.send(
                "❌ Slowmode lze nastavit jen v textovém kanálu.", ephemeral=True
            )
        seconds = max(0, min(21600, int(seconds)))
        try:
            await channel.edit(slowmode_delay=seconds)
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ Bot nemá oprávnění upravit kanál.", ephemeral=True
            )
        except Exception as e:
            return await interaction.followup.send(f"❌ Selhalo: {e}", ephemeral=True)

        label = "vypnut" if seconds == 0 else f"{seconds}s"
        await self._mod_log(
            action="SLOWMODE",
            actor=interaction.user,
            target=None,
            reason=f"Slowmode {label} v #{channel.name}",
            level=LogLevel.INFO,
            extra={"Kanál": channel.mention, "Slowmode": label},
        )
        await interaction.followup.send(f"✅ Slowmode: {label}.", ephemeral=True)

    @mod.command(name="modconfig", description="Zobrazit aktuální stav moderace")
    async def modconfig(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        if not self._ensure_mod(interaction):
            return await interaction.followup.send(
                "❌ Nemáš oprávnění používat moderátorské příkazy.", ephemeral=True
            )
        mod = get_moderation()
        if not mod:
            return await interaction.followup.send(
                "❌ Moderation service není dostupný.", ephemeral=True
            )
        st = mod.get_runtime_status()
        override = st.get("dry_run_override")
        override_str = (
            "neaktivní (config/env)" if override is None else ("ZAP" if override else "VYP")
        )
        embed = discord.Embed(title="🛡️ Stav moderace", color=discord.Color.blurple())
        embed.add_field(name="Verze", value=str(st["version"]), inline=True)
        embed.add_field(name="Povoleno", value="✅" if st["enabled"] else "❌", inline=True)
        embed.add_field(
            name="DRY-RUN (efektivní)",
            value="🟡 ZAP (jen logování)" if st["dry_run_effective"] else "🔴 VYP (reálné akce)",
            inline=False,
        )
        embed.add_field(name="Runtime override", value=override_str, inline=True)
        embed.add_field(
            name="DRY-RUN v configu", value="✅" if st["dry_run_config"] else "❌", inline=True
        )
        embed.add_field(
            name="AI confidence práh", value=str(st["ai_confidence_threshold"]), inline=True
        )
        embed.add_field(
            name="AI volání dnes",
            value=f"{st['ai_calls_today']}/{st['daily_ai_limit']}",
            inline=True,
        )
        embed.add_field(name="Warning práh", value=str(st["warning_threshold"]), inline=True)
        embed.add_field(
            name="Anti-raid", value="✅" if st["anti_raid_enabled"] else "❌", inline=True
        )
        embed.add_field(name="Fronta k revizi", value=str(st["review_queue_size"]), inline=True)
        embed.add_field(name="Kategorie slov", value=str(st["bad_word_categories"]), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @mod.command(name="dryrun", description="Přepnout dry-run (shadow) režim moderace za běhu")
    @app_commands.describe(
        state="on = jen logovat, off = reálné akce, reset = vrátit na config/env"
    )
    @app_commands.choices(
        state=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
            app_commands.Choice(name="reset", value="reset"),
        ]
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def dryrun(self, interaction: Interaction, state: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        mod = get_moderation()
        if not mod:
            return await interaction.followup.send(
                "❌ Moderation service není dostupný.", ephemeral=True
            )
        value = state.value
        if value == "on":
            effective = mod.set_dry_run(True)
        elif value == "off":
            effective = mod.set_dry_run(False)
        else:
            effective = mod.set_dry_run(None)

        await self._mod_log(
            action="DRY-RUN TOGGLE",
            actor=interaction.user,
            target=None,
            reason=f"Nastaveno na '{value}', efektivní dry-run={effective}",
            level=LogLevel.CRITICAL if not effective else LogLevel.WARNING,
        )
        if value == "reset":
            msg = f"♻️ Dry-run override zrušen. Efektivní stav (config/env): {'🟡 ZAP' if effective else '🔴 VYP'}."
        elif value == "off":
            msg = "🔴 Dry-run VYPNUT — moderace nyní provádí REÁLNÉ akce!"
        else:
            msg = "🟡 Dry-run ZAPNUT — moderace pouze loguje, žádné reálné akce."
        await interaction.followup.send(msg, ephemeral=True)

    # NOTE: cog_app_command_error override — discord.py never dispatches an
    # "on_app_command_error" event, so the old listener of that name never ran.
    async def cog_app_command_error(
        self, interaction: Interaction, error: app_commands.AppCommandError
    ):
        from discord.app_commands import errors

        if self.embed_logger:
            await self.embed_logger.log_error(
                service="Admin Commands",
                error=error,
                context=f"Slash command error - User: {interaction.user.id}, Command: {getattr(interaction.command, 'name', 'unknown')}",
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
            logger.exception("Slash command error")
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

    @mod.command(name="sync", description="Force re-sync of all slash/context commands")
    @app_commands.checks.has_permissions(administrator=True)
    async def sync_commands(self, interaction: Interaction, scope: str = "guild"):
        """
        scope: 'guild' (fast sync in this server) or 'global' (takes up to 1h)
        """
        await interaction.response.defer(ephemeral=True)
        try:
            if scope.lower() == "guild":
                guild = discord.Object(id=self.bot.config.guild_id)
                synced = await self.bot.tree.sync(guild=guild)

                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Admin Commands",
                        title="Guild Commands Synced",
                        description=f"<@{interaction.user.id}> synced guild slash commands",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Command": "/sync_commands",
                            "Executed By": f"<@{interaction.user.id}>",
                            "Scope": "Guild",
                            "Guild ID": str(self.bot.config.guild_id),
                            "Commands Synced": str(len(synced)),
                            "Status": "✅ Success",
                        },
                    )

                await interaction.followup.send(
                    f"✅ Synced {len(synced)} commands to this guild", ephemeral=True
                )
            else:
                synced = await self.bot.tree.sync()

                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Admin Commands",
                        title="Global Commands Synced",
                        description=f"<@{interaction.user.id}> synced global slash commands",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Command": "/sync_commands",
                            "Executed By": f"<@{interaction.user.id}>",
                            "Scope": "Global",
                            "Commands Synced": str(len(synced)),
                            "Propagation Time": "~1 hour",
                            "Status": "✅ Success",
                        },
                    )

                await interaction.followup.send(
                    f"✅ Synced {len(synced)} global commands (propagation can take ~1h)",
                    ephemeral=True,
                )
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=e,
                    context=f"sync_commands failed - executed by {interaction.user.id}, scope: {scope}",
                )
            await interaction.followup.send(f"❌ Sync failed: {e}", ephemeral=True)

    @mod.command(name="config", description="Show the current moderation.json (paginated)")
    @app_commands.checks.has_permissions(administrator=True)
    async def mod_config(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        mod = get_moderation()
        if not mod or not getattr(mod, "config", None):
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Admin Commands",
                    error=Exception("Moderation service not ready or config missing"),
                    context=f"mod_config command by {interaction.user.id}",
                )
            return await interaction.followup.send(
                "❌ Moderation service not ready or config missing.", ephemeral=True
            )

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Admin Commands",
                title="Moderation Config Viewed",
                description=f"<@{interaction.user.id}> viewed moderation configuration",
                level=LogLevel.INFO,
                fields={
                    "Command": "/mod_config",
                    "Executed By": f"<@{interaction.user.id}>",
                    "Config Version": str(mod.config.get("version", "unknown")),
                    "Config Status": "Enabled" if mod.config.get("enabled") else "Disabled",
                },
            )

        cfg = mod.config  # this should be a dict
        pages: list[discord.Embed] = []

        # Helper to make a page
        def page(title: str, data: str) -> discord.Embed:
            e = discord.Embed(title=title, color=discord.Color.blurple())
            # Keep fields short to avoid 6000-char embed limit; chunk if needed
            chunk_size = 1000
            if len(data) <= chunk_size:
                e.description = f"```json\n{data}\n```"
            else:
                # Split into multiple fields if very long
                for i in range(0, len(data), chunk_size):
                    e.add_field(
                        name=f"Part {i//chunk_size + 1}",
                        value=f"```json\n{data[i:i+chunk_size]}\n```",
                        inline=False,
                    )
            return e

        # Break config into logical sections
        sections = [
            (
                "Overview",
                {
                    "version": cfg.get("version"),
                    "enabled": cfg.get("enabled"),
                    "server_type": cfg.get("server_type"),
                    "timezone": cfg.get("timezone"),
                    "warning_threshold": cfg.get("warning_threshold"),
                },
            ),
            ("Limits", cfg.get("limits")),
            ("Link Policy", cfg.get("link_policy")),
            ("Attachment Policy", cfg.get("attachment_policy")),
            ("Format Detectors", cfg.get("format_detectors")),
            ("Trusted User Criteria", cfg.get("trusted_user_criteria")),
            ("Anti-raid", cfg.get("anti_raid")),
            ("Weights", cfg.get("suspicion_weights")),
            ("Severity Mapping", cfg.get("severity_mapping")),
            ("Escalation Rules", cfg.get("escalation_rules")),
            ("Actions", cfg.get("actions")),
            ("Review Queues", cfg.get("review_queues")),
            ("Responses", cfg.get("responses")),
        ]

        # Create pages for sections
        for title, data in sections:
            if data is None:
                continue
            try:
                js = json.dumps(data, indent=2, ensure_ascii=False)
            except Exception:
                js = str(data)
            pages.append(page(f"Moderation • {title}", js))

        # Bad-word categories can be huge; show counts + samples per page
        bad = cfg.get("bad_words", {})
        if isinstance(bad, dict) and bad:
            counts = {
                k: (len(v) if isinstance(v, list) else (len(v) if v else 0)) for k, v in bad.items()
            }
            summary = "\n".join(f"- **{k}**: {counts[k]} patterns" for k in sorted(counts))
            pages.append(
                discord.Embed(
                    title="Moderation • Bad Words (summary)",
                    description=summary,
                    color=discord.Color.blurple(),
                )
            )

            # Add one page per category (first N samples)
            for k, v in bad.items():
                if not isinstance(v, list):
                    continue
                sample = v[:20]  # don't blow embed size
                js = json.dumps(sample, indent=2, ensure_ascii=False)
                pages.append(page(f"Bad Words • {k}", js))

        # Safety if no pages
        if not pages:
            pages = [
                discord.Embed(
                    title="Moderation Config", description="(empty)", color=discord.Color.blurple()
                )
            ]

        view = PagedEmbedView(pages, author_id=interaction.user.id, timeout=120)
        await interaction.followup.send(embed=pages[0], view=view, ephemeral=True)

    @mod.command(name="log_test", description="Post a test embed to the admin log channel")
    @app_commands.checks.has_permissions(administrator=True)
    async def log_test(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        logger = getattr(self.bot, "embed_logger", None)
        if not logger:
            return await interaction.followup.send("No embed logger is attached.", ephemeral=True)
        try:
            await logger.log_custom(
                service="Admin",
                title="Log Test",
                description="If you see this, logging is working.",
                level=LogLevel.SUCCESS,
                fields={"Invoker": f"<@{interaction.user.id}>"},
            )
            await interaction.followup.send(
                "Sent a test embed to the admin log channel.", ephemeral=True
            )
        except Exception as e:
            await interaction.followup.send(f"Failed to send embed: {e}", ephemeral=True)


class PagedEmbedView(View):
    def __init__(self, pages: list[discord.Embed], author_id: int, timeout: int = 60):
        super().__init__(timeout=timeout)
        self.pages = pages
        self.index = 0
        self.author_id = author_id
        # Initialize button states
        self._update_buttons()

    def _update_buttons(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                if child.custom_id == "prev":
                    child.disabled = self.index <= 0
                if child.custom_id == "next":
                    child.disabled = self.index >= len(self.pages) - 1

    async def _edit(self, interaction: discord.Interaction):
        self._update_buttons()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @button(label="◀ Prev", style=discord.ButtonStyle.secondary, custom_id="prev")
    async def prev(self, interaction: discord.Interaction, _):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(
                "❌ Only the requester can control pagination.", ephemeral=True
            )
        if self.index > 0:
            self.index -= 1
        await self._edit(interaction)

    @button(label="Next ▶", style=discord.ButtonStyle.secondary, custom_id="next")
    async def next(self, interaction: discord.Interaction, _):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(
                "❌ Only the requester can control pagination.", ephemeral=True
            )
        if self.index < len(self.pages) - 1:
            self.index += 1
        await self._edit(interaction)

    @button(label="Close", style=discord.ButtonStyle.danger, custom_id="close")
    async def close(self, interaction: discord.Interaction, _):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message(
                "❌ Only the requester can close this.", ephemeral=True
            )
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)
