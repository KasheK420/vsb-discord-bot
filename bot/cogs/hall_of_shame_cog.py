# bot/cogs/hall_of_shame_cog.py
from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.shame_queries import ShameQueries, clamp_limit

logger = logging.getLogger(__name__)

# Friendly, Czech labels for each metric column.
_METRIC_LABELS = {
    "warnings": "varování",
    "kicks": "kicky",
    "bans": "bany",
    "timeouts": "timeouty",
    "total": "celkem přestupků",
}

_KIND_LABELS = {
    "warn": "⚠️ Varování",
    "kick": "👢 Kick",
    "ban": "🔨 Ban",
    "timeout": "🔇 Timeout",
}


def audit_entry_kind(entry: discord.AuditLogEntry) -> str | None:
    """Which shame kind an audit log entry represents, if any. Pure."""
    action = entry.action
    if action == discord.AuditLogAction.ban:
        return "ban"
    if action == discord.AuditLogAction.kick:
        return "kick"
    if action == discord.AuditLogAction.automod_timeout_member:
        return "timeout"
    if action == discord.AuditLogAction.member_update:
        after = getattr(entry, "after", None)
        until = getattr(after, "timed_out_until", None)
        if until is not None and until > discord.utils.utcnow():
            return "timeout"
    return None


class HallOfShameCog(commands.Cog):
    """Tracks moderation events and shows leaderboards (Hall of Shame)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.shame_channel_id = getattr(bot.config, "hall_of_shame_channel_id", 0)

    async def cog_load(self):
        await ShameQueries.ensure_schema(database_service.pool)
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            self.bot.tree.add_command(self.admin_group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Shame group sync: {e}")

    # --- Actions done outside the bot ---
    #
    # The bot records what it does itself (shame_service.record_action, called
    # by /mod, automod, honeypot and the web actions). The audit log adds what
    # people do directly in Discord and what other bots (Discord AutoMod) do.
    # Entries made by this bot are skipped, otherwise everything would be
    # counted twice again, which is what the old on_member_ban /
    # on_member_update listeners did.

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if database_service.pool is None:
            return
        me = getattr(self.bot, "user", None)
        if me is not None and entry.user_id == me.id:
            return
        kind = audit_entry_kind(entry)
        if kind is None:
            return
        from bot.services.shame_service import record_action

        target = entry.target
        reason = entry.reason or ""
        # Discord AutoMod already posts its own alert into the shame channel;
        # count it, but do not post a second copy.
        automod = entry.action == discord.AuditLogAction.automod_timeout_member
        if automod:
            rule = getattr(getattr(entry, "extra", None), "automod_rule_name", None)
            reason = reason or (f"Discord AutoMod: {rule}" if rule else "Discord AutoMod")
        await record_action(
            self.bot,
            user=target if target is not None else 0,
            kind=kind,
            reason=reason,
            moderator=entry.user or entry.user_id,
            rule=f"Ruční zásah v Discordu: {reason}" if reason else "Ruční zásah v Discordu",
            report=not automod,
        )

    # --- Slash commands ---

    group = app_commands.Group(name="shame", description="Hall of Shame – offence leaderboards")
    # Per-user history (incl. reasons) is staff-only. Discord honours
    # default_permissions only on top-level groups, hence a sibling group.
    admin_group = app_commands.Group(
        name="shame-admin",
        description="Hall of Shame – user offence history (staff)",
        default_permissions=discord.Permissions(manage_messages=True),
        guild_only=True,
    )

    @group.command(name="top", description="Show the offence leaderboard")
    @app_commands.describe(
        metric="What to sort by",
        period="Time window (default: last 90 days)",
        limit="Number of results (1–20)",
    )
    @app_commands.choices(
        metric=[
            app_commands.Choice(name="Total (all)", value="total"),
            app_commands.Choice(name="Warnings", value="warnings"),
            app_commands.Choice(name="Kicks", value="kicks"),
            app_commands.Choice(name="Bans", value="bans"),
            app_commands.Choice(name="Timeouts", value="timeouts"),
        ],
        period=[
            app_commands.Choice(name="Last 30 days", value=30),
            app_commands.Choice(name="Last 90 days", value=90),
            app_commands.Choice(name="All time", value=0),
        ],
    )
    async def shame_top(
        self,
        itx: Interaction,
        metric: app_commands.Choice[str] | None = None,
        period: app_commands.Choice[int] | None = None,
        limit: int = 10,
    ):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        metric_value = metric.value if metric else "total"
        days = period.value if period else 90
        limit = clamp_limit(limit)
        rows = await ShameQueries.leaderboard_since(
            database_service.pool, days=days or None, by=metric_value, limit=200
        )
        # Only people who are still here: banned accounts used to fill the top.
        guild = itx.guild
        if guild is not None:
            rows = [r for r in rows if guild.get_member(int(r["user_id"])) is not None]
        rows = rows[:limit]
        if not rows:
            return await itx.followup.send(
                "Za tohle období tu nikdo nemá žádný přestupek. 😇", ephemeral=True
            )

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for i, r in enumerate(rows, 1):
            prefix = medals.get(i, f"**{i}.**")
            lines.append(
                f"{prefix} <@{r['user_id']}> — "
                f"⚠️{r['warnings']} 👢{r['kicks']} 🔨{r['bans']} 🔇{r['timeouts']}"
            )

        emb = discord.Embed(
            title="😈 Hall of Shame",
            description="\n".join(lines),
            color=discord.Color.dark_red(),
        )
        window = f"posledních {days} dní" if days else "celá historie"
        emb.set_footer(
            text=f"Řazeno podle: {_METRIC_LABELS.get(metric_value, metric_value)} · {window}"
        )
        # Never ping the listed offenders.
        await itx.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @admin_group.command(name="user", description="Offence statistics of a user")
    @app_commands.describe(user="User to check")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def shame_user(self, itx: Interaction, user: discord.User):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        st = await ShameQueries.get_stats(database_service.pool, user.id)
        total = 0
        if st:
            total = st["warnings"] + st["kicks"] + st["bans"] + st["timeouts"]
        if not st or total == 0:
            return await itx.followup.send(
                f"✅ **{user}** nemá žádné zaznamenané přestupky. Hodný/á!", ephemeral=True
            )
        emb = discord.Embed(
            title=f"📋 Přestupky – {user.display_name}",
            color=discord.Color.orange(),
        )
        emb.set_thumbnail(url=user.display_avatar.url)
        emb.add_field(name="⚠️ Varování", value=str(st["warnings"]), inline=True)
        emb.add_field(name="👢 Kicky", value=str(st["kicks"]), inline=True)
        emb.add_field(name="🔨 Bany", value=str(st["bans"]), inline=True)
        emb.add_field(name="🔇 Timeouty", value=str(st["timeouts"]), inline=True)
        emb.add_field(name="📊 Celkem", value=f"**{total}**", inline=True)
        await itx.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @admin_group.command(name="recent", description="Most recent offences of a user")
    @app_commands.describe(user="User to check", limit="Number of events (1–20)")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def shame_recent(self, itx: Interaction, user: discord.User, limit: int = 5):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        limit = clamp_limit(limit, lo=1, hi=20, default=5)
        events = await ShameQueries.get_recent_events(database_service.pool, user.id, limit=limit)
        if not events:
            return await itx.followup.send(
                f"✅ **{user}** nemá žádné zaznamenané přestupky.", ephemeral=True
            )
        lines = []
        for ev in events:
            label = _KIND_LABELS.get(ev["kind"], ev["kind"])
            when = discord.utils.format_dt(ev["at"], style="R") if ev.get("at") else ""
            reason = f" — {ev['reason']}" if ev.get("reason") else ""
            lines.append(f"{label} {when}{reason}")
        emb = discord.Embed(
            title=f"🕒 Poslední přestupky – {user.display_name}",
            description="\n".join(lines)[:4000],
            color=discord.Color.orange(),
        )
        await itx.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @admin_group.command(name="clear", description="Delete a user's offences (administrators only)")
    @app_commands.describe(user="User whose offences should be deleted")
    @app_commands.checks.has_permissions(administrator=True)
    async def shame_clear(self, itx: Interaction, user: discord.User):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        deleted = await ShameQueries.clear_user(database_service.pool, user.id)
        if self.embed_logger:
            try:
                await self.embed_logger.log_custom(
                    service="HallOfShame",
                    title="Shame záznamy smazány",
                    description=f"<@{itx.user.id}> vymazal/a přestupky uživatele <@{user.id}>",
                    fields={"Smazané události": str(deleted)},
                )
            except Exception:
                pass
        await itx.followup.send(
            f"🧹 Smazáno **{deleted}** událostí uživatele **{user}**.", ephemeral=True
        )
