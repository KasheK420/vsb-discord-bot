"""
bot/cogs/reaction_roles_cog.py

Self-assign reaction-role panels via persistent button Views.

  * /reactionrole_create  (admin) — opens a builder: pick up to 5 roles and a
    title, the bot posts a message with one toggle button per role.
  * Clicking a button toggles that role on the clicking member (add/remove).

Persistence: each button's custom_id is ``rr:<message_id>:<role_id>`` so the
View survives restarts. On cog_load we read every stored panel from the DB and
re-register a persistent View via ``bot.add_view`` so old messages keep working
after a reboot.

Admin gate: creating panels requires the Manage Roles permission OR the
configured admin/moderator role.
"""

from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.cogs.self_roles_cog import author_may_offer, role_has_admin
from bot.database.database_service import database_service
from bot.database.queries.reaction_roles_queries import ReactionRolesQueries
from bot.utils.channel_guard import refuse_and_log

logger = logging.getLogger(__name__)

CUSTOM_ID_PREFIX = "rr"
# Discord lets a message carry at most 5 action rows × 5 buttons = 25 buttons.
# We keep every panel to a single message, so 25 is the hard ceiling.
MAX_ROLES_PER_PANEL = 25


def build_custom_id(message_id: int, role_id: int) -> str:
    """Pure: encode (message_id, role_id) into a button custom_id."""
    return f"{CUSTOM_ID_PREFIX}:{message_id}:{role_id}"


def parse_custom_id(custom_id: str) -> tuple[int, int] | None:
    """Pure: parse ``rr:<message_id>:<role_id>`` back to ints, or None if it is
    not one of our reaction-role custom_ids."""
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] != CUSTOM_ID_PREFIX:
        return None
    try:
        return int(parts[1]), int(parts[2])
    except ValueError:
        return None


def is_role_assignable(
    *,
    role_managed: bool,
    role_is_default: bool,
    role_position: int,
    bot_top_position: int,
    role_is_admin: bool = False,
) -> bool:
    """Pure: decide whether the bot may hand out this role.

    A role is assignable only if it is not Discord-managed (integration/booster),
    not the ``@everyone`` default role, not an Administrator role, and strictly
    below the bot's highest role in the hierarchy. Mirrors Discord's own permission check so the builder
    can warn admins *before* a member ever hits a Forbidden at click time.
    """
    if role_managed or role_is_default or role_is_admin:
        return False
    return role_position < bot_top_position


# --------------------------------------------------------------------------- #
# Persistent toggle button + view
# --------------------------------------------------------------------------- #


class _RoleToggleButton(discord.ui.Button):
    def __init__(self, *, message_id: int, role_id: int, label: str):
        super().__init__(
            label=label[:80] or "Role",
            style=discord.ButtonStyle.secondary,
            custom_id=build_custom_id(message_id, role_id),
        )
        self.role_id = role_id

    async def callback(self, interaction: Interaction):
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tohle jde použít jen na serveru.", ephemeral=True
            )
        role = guild.get_role(self.role_id)
        if role is None:
            # Role was deleted after the panel was created — skip gracefully.
            return await interaction.response.send_message(
                "Tato role už neexistuje. Kontaktuj prosím administrátora.", ephemeral=True
            )
        member = interaction.user
        me = guild.me
        # Pre-check the hierarchy so the user gets a clear message instead of a
        # raw Forbidden (and so we never even attempt an impossible edit).
        if me is None or not is_role_assignable(
            role_managed=role.managed,
            role_is_default=role.is_default(),
            role_position=role.position,
            bot_top_position=me.top_role.position if me else 0,
            role_is_admin=role_has_admin(role),
        ):
            return await interaction.response.send_message(
                f"Roli **{role.name}** ti nemůžu přidělit – je výš než moje role "
                "nebo ji spravuje integrace. Napiš prosím administrátorovi.",
                ephemeral=True,
            )
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Reaction role toggle")
                await interaction.response.send_message(
                    f"Role **{role.name}** ti byla odebrána.", ephemeral=True
                )
            else:
                await member.add_roles(role, reason="Reaction role toggle")
                await interaction.response.send_message(
                    f"Role **{role.name}** ti byla přidělena. ✅", ephemeral=True
                )
        except discord.Forbidden:
            await interaction.response.send_message(
                "Nemám oprávnění upravit tuto roli (zkontroluj pořadí rolí bota).",
                ephemeral=True,
            )
        except discord.HTTPException as e:
            logger.warning(f"Reaction role toggle failed: {e}")
            await interaction.response.send_message(
                "Něco se pokazilo, zkus to prosím znovu.", ephemeral=True
            )


class ReactionRoleView(discord.ui.View):
    """Persistent view rebuilt from a stored panel's role mapping."""

    def __init__(self, message_id: int, roles: dict[str, str]):
        super().__init__(timeout=None)  # persistent
        for role_id_str, label in roles.items():
            try:
                role_id = int(role_id_str)
            except (TypeError, ValueError):
                continue
            self.add_item(_RoleToggleButton(message_id=message_id, role_id=role_id, label=label))


# --------------------------------------------------------------------------- #
# Builder view (admin-only, ephemeral) used by /reactionrole_create
# --------------------------------------------------------------------------- #


class _PanelBuilderView(discord.ui.View):
    """Ephemeral builder: admin picks roles via a select, then hits Publish."""

    def __init__(self, cog: ReactionRolesCog, author_id: int, title: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.title = title
        self.selected: dict[str, str] = {}  # role_id(str) -> label

        self.role_select = discord.ui.RoleSelect(
            placeholder=f"Vyber role pro panel (max {MAX_ROLES_PER_PANEL})",
            min_values=1,
            max_values=MAX_ROLES_PER_PANEL,
        )
        self.role_select.callback = self._on_select  # type: ignore[assignment]
        self.add_item(self.role_select)

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Tohle není tvoje session.", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: Interaction):
        guild = interaction.guild
        me = guild.me if guild else None
        usable: dict[str, str] = {}
        skipped: list[str] = []
        for r in self.role_select.values:
            if (
                me is not None
                and author_may_offer(interaction, r)
                and is_role_assignable(
                    role_managed=r.managed,
                    role_is_default=r.is_default(),
                    role_position=r.position,
                    bot_top_position=me.top_role.position,
                    role_is_admin=role_has_admin(r),
                )
            ):
                usable[str(r.id)] = r.name
            else:
                skipped.append(r.name)
        self.selected = usable

        if not usable:
            return await interaction.response.send_message(
                "Žádná z vybraných rolí není přidělitelná (jsou výš než bot nebo tvoje "
                "nejvyšší role, spravuje je integrace, nebo mají právo Administrátor). "
                "Vyber jiné role.",
                ephemeral=True,
            )
        msg = f"Vybrané role: **{', '.join(usable.values())}**. Pokračuj tlačítkem **Publikovat**."
        if skipped:
            msg += (
                f"\n⚠️ Přeskočeno (nepřidělitelné): {', '.join(skipped)} — "
                "jsou výš než bot nebo tvoje role, spravuje je integrace nebo mají právo Administrátor."
            )
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="Publikovat", style=discord.ButtonStyle.success)
    async def publish(self, interaction: Interaction, button: discord.ui.Button):
        if not self.selected:
            return await interaction.response.send_message(
                "Nejdřív vyber alespoň jednu roli.", ephemeral=True
            )
        await self.cog.publish_panel(interaction, title=self.title, roles=dict(self.selected))
        self.stop()


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class ReactionRolesCog(commands.Cog):
    """Self-assign role panels with persistent buttons."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)

    async def cog_load(self):
        """Ensure schema, re-register persistent views from DB, sync command."""
        if database_service.pool is not None:
            try:
                await ReactionRolesQueries.ensure_schema(database_service.pool)
                panels = await ReactionRolesQueries.all_panels(database_service.pool)
                restored = 0
                for p in panels:
                    roles = p.get("roles") or {}
                    if not roles:
                        # An empty panel would build a view with no buttons; skip.
                        continue
                    self.bot.add_view(
                        ReactionRoleView(int(p["message_id"]), roles),
                        message_id=int(p["message_id"]),
                    )
                    restored += 1
                logger.info(f"Re-registered {restored} reaction-role panel(s)")
            except Exception as e:
                logger.warning(f"Reaction-role panel restore failed: {e}")

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.reactionrole_create, guild=guild_obj)
            self.bot.tree.add_command(self.reactionrole_list, guild=guild_obj)
            self.bot.tree.add_command(self.reactionrole_delete, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Reaction-role command sync: {e}")

    def _is_admin(self, member: discord.Member) -> bool:
        """Manage Roles permission OR configured admin/moderator role."""
        if member.guild_permissions.manage_roles or member.guild_permissions.administrator:
            return True
        cfg = self.bot.config
        admin_ids = {
            getattr(cfg, "admin_role_id", 0),
            getattr(cfg, "moderator_role_id", 0),
        }
        admin_ids.discard(0)
        return any(r.id in admin_ids for r in member.roles)

    async def publish_panel(self, interaction: Interaction, *, title: str, roles: dict[str, str]):
        """Post the panel message, attach a persistent view, and persist it."""
        channel = interaction.channel
        if channel is None or interaction.guild is None:
            return await interaction.response.send_message("Nelze publikovat zde.", ephemeral=True)

        embed = discord.Embed(
            title=title or "Vyber si role",
            description="Klikni na tlačítko pro přidání/odebrání role.",
            color=discord.Color.blurple(),
        )
        # First send without the final view (we need the message_id to build
        # stable custom_ids), then edit in the real persistent view.
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        if refuse_and_log(
            getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Reaction roles"
        ):
            return
        msg = await channel.send(embed=embed)

        view = ReactionRoleView(msg.id, roles)
        await msg.edit(view=view)
        # register so it works immediately before any restart
        self.bot.add_view(view, message_id=msg.id)

        await ReactionRolesQueries.create_panel(
            database_service.pool,
            message_id=msg.id,
            guild_id=interaction.guild.id,
            channel_id=channel.id,
            title=title or "Vyber si role",
            roles=roles,
        )
        await interaction.followup.send(f"Panel vytvořen v {channel.mention}. ✅", ephemeral=True)

    @app_commands.command(
        name="reactionrole_create",
        description="Create a button panel for self-assignable roles (admin)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.describe(title="Panel title")
    async def reactionrole_create(self, interaction: Interaction, title: str = "Vyber si role"):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        view = _PanelBuilderView(self, interaction.user.id, title)
        await interaction.response.send_message(
            "Vyber role, které půjde získat kliknutím, a stiskni **Publikovat**.",
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="reactionrole_list",
        description="List reaction-role panels on this server (admin)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def reactionrole_list(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)
        panels = await ReactionRolesQueries.list_panels(database_service.pool, interaction.guild.id)
        if not panels:
            return await interaction.response.send_message(
                "Žádné reaction-role panely zatím nejsou.", ephemeral=True
            )
        lines = []
        for p in panels:
            roles = p.get("roles") or {}
            lines.append(f"• `{p['message_id']}` — **{p.get('title') or '—'}** ({len(roles)} rolí)")
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @app_commands.command(
        name="reactionrole_delete",
        description="Delete a reaction-role panel by message_id (admin)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.describe(message_id="Message ID of the panel")
    async def reactionrole_delete(self, interaction: Interaction, message_id: str):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        try:
            mid = int(message_id)
        except ValueError:
            return await interaction.response.send_message("Neplatné message_id.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        # Look up the panel first so we can delete the original message precisely
        # (by stored channel_id) instead of scanning every channel.
        panel = await ReactionRolesQueries.get_panel(database_service.pool, mid)
        deleted = await ReactionRolesQueries.delete_panel(database_service.pool, mid)
        if panel is not None and interaction.guild is not None:
            ch = interaction.guild.get_channel(int(panel.get("channel_id", 0)))
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(mid)
                    await msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        await interaction.followup.send(
            "Panel smazán. ✅" if deleted else "Žádný takový panel v DB nenalezen.",
            ephemeral=True,
        )

    async def cog_unload(self):
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            for name in ("reactionrole_create", "reactionrole_list", "reactionrole_delete"):
                self.bot.tree.remove_command(name, guild=guild_obj)
        except Exception:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(ReactionRolesCog(bot))
