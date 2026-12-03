"""
bot/cogs/self_roles_cog.py

SELECT-MENU (dropdown) self-role panels — a complement to the button-based
reaction_roles_cog. This cog never touches that cog's table, commands or
custom_ids: it owns the ``self_role_menus`` table, the ``/selfrole_menu``
command group and the ``srm:`` custom_id namespace.

How it works
------------
  * /selfrole_menu create <title>  (admin) opens an ephemeral builder where the
    admin picks roles (RoleSelect, multi) and sets min/max selectable. On
    publish, the bot posts a message carrying a persistent ``discord.ui.Select``
    dropdown listing those roles.
  * A member opens the dropdown and selects the roles they want. We diff their
    selection against the menu's candidate roles and add the newly-picked,
    remove the de-selected ones (multi-select toggle), respecting min/max.
  * /selfrole_menu list / delete <message_id> manage existing menus.
  * /selfrole_classes builds a menu from config.classes_role_ids automatically,
    naming each option after the live guild role name.

Persistence: the select's custom_id is ``srm:<message_id>``; the candidate role
list is rebuilt from the DB so the view survives restarts (re-registered in
cog_load via bot.add_view).
"""

from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.self_roles_queries import SelfRolesQueries
from bot.utils.channel_guard import refuse_and_log

logger = logging.getLogger(__name__)

CUSTOM_ID_PREFIX = "srm"
# Discord hard limit: a select menu may carry at most 25 options.
MAX_OPTIONS = 25


# --------------------------------------------------------------------------- #
# Pure helpers (Discord/DB-free — unit-tested in tests/test_self_roles.py)
# --------------------------------------------------------------------------- #


def build_custom_id(message_id: int) -> str:
    """Pure: encode the owning message_id into a select custom_id."""
    return f"{CUSTOM_ID_PREFIX}:{message_id}"


def parse_custom_id(custom_id: str) -> int | None:
    """Pure: parse ``srm:<message_id>`` back to an int, or None if it is not one
    of our self-role select custom_ids."""
    parts = custom_id.split(":")
    if len(parts) != 2 or parts[0] != CUSTOM_ID_PREFIX:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def clamp_bounds(min_values: int, max_values: int, option_count: int) -> tuple[int, int]:
    """Pure: clamp (min, max) selection bounds to what Discord + the option count
    allow. Guarantees ``0 <= min <= max <= min(option_count, 25)`` and max >= 1
    when there is at least one option."""
    n = max(0, min(option_count, MAX_OPTIONS))
    hi = max(0, max_values)
    hi = min(hi, n)
    if n >= 1:
        hi = max(hi, 1)
    lo = max(0, min_values)
    lo = min(lo, hi)
    return lo, hi


def validate_selection(selected_count: int, min_values: int, max_values: int) -> bool:
    """Pure: True iff ``min_values <= selected_count <= max_values``."""
    return min_values <= selected_count <= max_values


def is_role_assignable(
    *,
    role_managed: bool,
    role_is_default: bool,
    role_position: int,
    bot_top_position: int,
    role_is_admin: bool = False,
) -> bool:
    """Pure: True iff the bot may add/remove this role — i.e. it is not
    Discord-managed (integration/booster), not ``@everyone``, does not carry the
    Administrator permission, and sits strictly below the bot's highest role.
    Lets us skip impossible roles gracefully instead of failing the whole
    multi-role edit with a Forbidden.

    ``role_is_admin`` is a last line of defence: a self-service panel must never
    hand out an Administrator role, whatever the panel's author picked."""
    if role_managed or role_is_default or role_is_admin:
        return False
    return role_position < bot_top_position


def role_has_admin(role: discord.Role) -> bool:
    """True iff the role grants Administrator (identity check, so mocks are False)."""
    return getattr(getattr(role, "permissions", None), "administrator", False) is True


def actor_may_grant(*, role_position: int, actor_top_position: int, actor_is_owner: bool) -> bool:
    """Pure: may a staff member put this role into a self-service panel or
    automatic list? Mirrors Discord's own hierarchy rule: only roles strictly
    below the actor's highest role, unless the actor owns the server. Without
    it, anyone with Manage Roles could publish a menu that lets them (or
    everybody) pick up a role above their own."""
    return actor_is_owner or role_position < actor_top_position


def compute_toggle_diff(
    candidate_ids: list[int],
    member_role_ids: set[int],
    selected_ids: set[int],
) -> tuple[list[int], list[int]]:
    """Pure: given the menu's candidate roles, the roles the member currently
    has, and the roles the member just selected, return ``(to_add, to_remove)``.

    Only candidate roles are ever touched. A candidate that is selected but not
    yet held is added; a candidate that is held but not selected is removed.
    Output lists preserve ``candidate_ids`` order and are disjoint.
    """
    to_add: list[int] = []
    to_remove: list[int] = []
    for rid in candidate_ids:
        picked = rid in selected_ids
        held = rid in member_role_ids
        if picked and not held:
            to_add.append(rid)
        elif held and not picked:
            to_remove.append(rid)
    return to_add, to_remove


# --------------------------------------------------------------------------- #
# Persistent select + view
# --------------------------------------------------------------------------- #


class _SelfRoleSelect(discord.ui.Select):
    def __init__(
        self,
        *,
        message_id: int,
        candidate_ids: list[int],
        labels: dict[str, str],
        min_values: int,
        max_values: int,
    ):
        self.message_id = message_id
        self.candidate_ids = candidate_ids
        lo, hi = clamp_bounds(min_values, max_values, len(candidate_ids))
        options = [
            discord.SelectOption(
                label=(labels.get(str(rid)) or f"Role {rid}")[:100],
                value=str(rid),
            )
            for rid in candidate_ids[:MAX_OPTIONS]
        ]
        if not options:
            # Discord requires >=1 option; provide a disabled-looking placeholder.
            options = [discord.SelectOption(label="(žádné role)", value="__none__")]
        super().__init__(
            placeholder="Vyber si role…",
            min_values=lo,
            max_values=max(hi, 1) if options else 1,
            options=options,
            custom_id=build_custom_id(message_id),
        )

    async def callback(self, interaction: Interaction):
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tohle jde použít jen na serveru.", ephemeral=True
            )

        # Re-read the menu from DB so config changes / restarts are respected.
        pool = database_service.pool
        menu = await SelfRolesQueries.get_menu(pool, self.message_id) if pool else None
        if menu is not None:
            candidate_ids = menu["role_ids"]
            min_values = menu.get("min_values", 0)
            max_values = menu.get("max_values", 1)
        else:
            candidate_ids = self.candidate_ids
            min_values, max_values = self.min_values, self.max_values

        # Re-clamp against the current candidate count so stale DB bounds can
        # never demand more roles than the menu actually offers.
        min_values, max_values = clamp_bounds(min_values, max_values, len(candidate_ids))

        selected_ids: set[int] = set()
        for v in self.values:
            try:
                selected_ids.add(int(v))
            except (TypeError, ValueError):
                continue
        # Only ever consider candidate roles.
        selected_ids &= set(candidate_ids)

        if not validate_selection(len(selected_ids), min_values, max_values):
            return await interaction.response.send_message(
                f"Musíš vybrat {min_values}–{max_values} rolí.", ephemeral=True
            )

        member = interaction.user
        member_role_ids = {r.id for r in member.roles}
        to_add, to_remove = compute_toggle_diff(candidate_ids, member_role_ids, selected_ids)

        me = guild.me
        bot_top = me.top_role.position if me else 0

        def _assignable(rid: int) -> discord.Role | None:
            role = guild.get_role(rid)
            if role is None:
                return None
            if not is_role_assignable(
                role_managed=role.managed,
                role_is_default=role.is_default(),
                role_position=role.position,
                bot_top_position=bot_top,
                role_is_admin=role_has_admin(role),
            ):
                return None
            return role

        add_roles = [r for rid in to_add if (r := _assignable(rid)) is not None]
        remove_roles = [r for rid in to_remove if (r := _assignable(rid)) is not None]
        # Roles the diff wanted to touch but the bot can't (above it / managed /
        # deleted) — surfaced as a gentle warning rather than a hard failure.
        skipped = (len(to_add) + len(to_remove)) - (len(add_roles) + len(remove_roles))

        try:
            if add_roles:
                await member.add_roles(*add_roles, reason="Self-role menu")
            if remove_roles:
                await member.remove_roles(*remove_roles, reason="Self-role menu")
        except discord.Forbidden:
            return await interaction.response.send_message(
                "Nemám oprávnění upravit některé role (zkontroluj pořadí rolí bota).",
                ephemeral=True,
            )
        except discord.HTTPException as e:
            logger.warning(f"Self-role toggle failed: {e}")
            return await interaction.response.send_message(
                "Něco se pokazilo, zkus to prosím znovu.", ephemeral=True
            )

        parts = []
        if add_roles:
            parts.append("přidáno: " + ", ".join(f"**{r.name}**" for r in add_roles))
        if remove_roles:
            parts.append("odebráno: " + ", ".join(f"**{r.name}**" for r in remove_roles))
        msg = "Role aktualizovány — " + "; ".join(parts) + "." if parts else "Beze změny."
        if skipped:
            msg += (
                f"\n⚠️ {skipped} roli/í jsem nemohl upravit "
                "(je výš než bot nebo ji spravuje integrace)."
            )
        await interaction.response.send_message(msg, ephemeral=True)


class SelfRoleMenuView(discord.ui.View):
    """Persistent view holding a single self-role dropdown."""

    def __init__(
        self,
        *,
        message_id: int,
        role_ids: list[int],
        labels: dict[str, str],
        min_values: int,
        max_values: int,
    ):
        super().__init__(timeout=None)  # persistent
        self.add_item(
            _SelfRoleSelect(
                message_id=message_id,
                candidate_ids=role_ids,
                labels=labels,
                min_values=min_values,
                max_values=max_values,
            )
        )


# --------------------------------------------------------------------------- #
# Builder view (admin-only, ephemeral) used by /selfrole_menu create
# --------------------------------------------------------------------------- #


def author_may_offer(interaction: Interaction, role: discord.Role) -> bool:
    """Is this role one the staff member may put into a self-service panel?"""
    if role_has_admin(role):
        return False
    user = interaction.user
    guild = interaction.guild
    if guild is None or not isinstance(user, discord.Member):
        return False
    return actor_may_grant(
        role_position=role.position,
        actor_top_position=user.top_role.position,
        actor_is_owner=guild.owner_id == user.id,
    )


class _MenuBuilderView(discord.ui.View):
    """Ephemeral builder: admin picks roles + min/max, then hits Publish."""

    # mode -> (min_values, max_values_is_count). "single" caps at one role,
    # "multi" lets a member hold any subset, "exactly_one" forces a choice.
    MODE_SINGLE = "single"
    MODE_MULTI = "multi"
    MODE_EXACTLY_ONE = "exactly_one"

    def __init__(self, cog: SelfRolesCog, author_id: int, title: str):
        super().__init__(timeout=300)
        self.cog = cog
        self.author_id = author_id
        self.title = title
        self.selected: dict[str, str] = {}  # role_id(str) -> label
        self.order: list[int] = []
        self.mode = self.MODE_SINGLE  # default: pick at most one

        self.role_select = discord.ui.RoleSelect(
            placeholder="Vyber role do menu (max 25)",
            min_values=1,
            max_values=MAX_OPTIONS,
        )
        self.role_select.callback = self._on_select  # type: ignore[assignment]
        self.add_item(self.role_select)

        self.mode_select = discord.ui.Select(
            placeholder="Režim výběru (výchozí: max jedna role)",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Max jedna role (0–1)",
                    value=self.MODE_SINGLE,
                    default=True,
                    description="Člen může mít z menu nejvýš jednu roli.",
                ),
                discord.SelectOption(
                    label="Více rolí (0–N)",
                    value=self.MODE_MULTI,
                    description="Člen si může vybrat libovolnou podmnožinu.",
                ),
                discord.SelectOption(
                    label="Právě jedna role (1–1)",
                    value=self.MODE_EXACTLY_ONE,
                    description="Člen musí mít vždy přesně jednu roli.",
                ),
            ],
        )
        self.mode_select.callback = self._on_mode  # type: ignore[assignment]
        self.add_item(self.mode_select)

    async def interaction_check(self, interaction: Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Tohle není tvoje session.", ephemeral=True)
            return False
        return True

    def _bounds(self) -> tuple[int, int]:
        """Translate the chosen mode + selected count into (min, max)."""
        n = len(self.order)
        if self.mode == self.MODE_MULTI:
            return 0, n
        if self.mode == self.MODE_EXACTLY_ONE:
            return (1, 1) if n else (0, 0)
        return 0, 1  # MODE_SINGLE

    async def _on_select(self, interaction: Interaction):
        allowed = [r for r in self.role_select.values if author_may_offer(interaction, r)]
        refused = [r.name for r in self.role_select.values if r not in allowed]
        self.order = [r.id for r in allowed]
        self.selected = {str(r.id): r.name for r in allowed}
        lo, hi = self._bounds()
        msg = (
            f"Vybrané role: **{', '.join(self.selected.values()) or '—'}**. "
            f"Režim výběru {lo}–{hi}. Uprav režim nebo stiskni **Publikovat**."
        )
        if refused:
            msg += (
                "\n⚠️ Vynecháno (je výš než tvoje nejvyšší role, nebo má právo "
                f"Administrátor): {', '.join(refused)}"
            )
        await interaction.response.send_message(msg, ephemeral=True)

    async def _on_mode(self, interaction: Interaction):
        self.mode = self.mode_select.values[0]
        lo, hi = self._bounds()
        await interaction.response.send_message(
            f"Režim nastaven: výběr **{lo}–{hi}** rolí.", ephemeral=True
        )

    @discord.ui.button(label="Publikovat", style=discord.ButtonStyle.success)
    async def publish(self, interaction: Interaction, button: discord.ui.Button):
        if not self.selected:
            return await interaction.response.send_message(
                "Nejdřív vyber alespoň jednu roli.", ephemeral=True
            )
        lo, hi = self._bounds()
        await self.cog.publish_menu(
            interaction,
            title=self.title,
            role_ids=list(self.order),
            labels=dict(self.selected),
            min_values=lo,
            max_values=hi,
        )
        self.stop()


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class SelfRolesCog(commands.Cog):
    """Dropdown (select-menu) self-role panels."""

    group = app_commands.Group(
        name="selfrole_menu",
        description="Self-role dropdown menu (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)

    async def cog_load(self):
        """Ensure schema, re-register persistent views from DB, register group."""
        if database_service.pool is not None:
            try:
                await SelfRolesQueries.ensure_schema(database_service.pool)
                menus = await SelfRolesQueries.all_menus(database_service.pool)
                restored = 0
                for m in menus:
                    # A menu with no candidate roles still re-registers fine (the
                    # select shows a "(žádné role)" placeholder), so we keep it.
                    self.bot.add_view(
                        SelfRoleMenuView(
                            message_id=int(m["message_id"]),
                            role_ids=m["role_ids"],
                            labels=m["labels"],
                            min_values=m.get("min_values", 0),
                            max_values=m.get("max_values", 1),
                        ),
                        message_id=int(m["message_id"]),
                    )
                    restored += 1
                logger.info(f"Re-registered {restored} self-role menu(s)")
            except Exception as e:
                logger.warning(f"Self-role menu restore failed: {e}")

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            # selfrole_classes is a standalone (non-group) command and must be
            # registered explicitly — otherwise it never appears in the tree.
            self.bot.tree.add_command(self.selfrole_classes, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Self-role group sync: {e}")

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

    async def publish_menu(
        self,
        interaction: Interaction,
        *,
        title: str,
        role_ids: list[int],
        labels: dict[str, str],
        min_values: int,
        max_values: int,
    ):
        """Post the menu message, attach a persistent view, and persist it."""
        channel = interaction.channel
        if channel is None or interaction.guild is None:
            return await interaction.response.send_message("Nelze publikovat zde.", ephemeral=True)

        embed = discord.Embed(
            title=title or "Vyber si role",
            description="Otevři menu níže a vyber si role. Odznačením je zase odebereš.",
            color=discord.Color.blurple(),
        )
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        # Send first to obtain message_id (needed for the stable custom_id).
        if refuse_and_log(
            getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Self roles"
        ):
            return await interaction.followup.send(
                "Do tohohle kanálu bot nesmí psát, menu tu nejde vytvořit.", ephemeral=True
            )
        msg = await channel.send(embed=embed)

        view = SelfRoleMenuView(
            message_id=msg.id,
            role_ids=role_ids,
            labels=labels,
            min_values=min_values,
            max_values=max_values,
        )
        await msg.edit(view=view)
        self.bot.add_view(view, message_id=msg.id)

        await SelfRolesQueries.create_menu(
            database_service.pool,
            message_id=msg.id,
            guild_id=interaction.guild.id,
            channel_id=channel.id,
            title=title or "Vyber si role",
            role_ids=role_ids,
            labels=labels,
            min_values=min_values,
            max_values=max_values,
        )
        await interaction.followup.send(
            f"Menu vytvořeno v {channel.mention}. ✅ (message_id: `{msg.id}`)",
            ephemeral=True,
        )

    @group.command(name="create", description="Create a self-role dropdown menu (admin)")
    @app_commands.describe(title="Menu title")
    async def create(self, interaction: Interaction, title: str = "Vyber si role"):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        view = _MenuBuilderView(self, interaction.user.id, title)
        await interaction.response.send_message(
            "Vyber role pro dropdown a stiskni **Publikovat**.",
            view=view,
            ephemeral=True,
        )

    @group.command(name="list", description="List self-role menus on this server (admin)")
    async def list_cmd(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)
        menus = await SelfRolesQueries.list_menus(database_service.pool, interaction.guild.id)
        if not menus:
            return await interaction.response.send_message(
                "Žádná self-role menu zatím nejsou.", ephemeral=True
            )
        lines = []
        for m in menus:
            lines.append(
                f"• `{m['message_id']}` — **{m.get('title') or '—'}** "
                f"({len(m['role_ids'])} rolí, výběr {m.get('min_values', 0)}–{m.get('max_values', 1)})"
            )
        await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

    @group.command(name="delete", description="Delete a self-role menu by message_id (admin)")
    @app_commands.describe(message_id="Message ID of the menu")
    async def delete_cmd(self, interaction: Interaction, message_id: str):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        try:
            mid = int(message_id)
        except ValueError:
            return await interaction.response.send_message("Neplatné message_id.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        # Fetch the row first so we know the exact channel and avoid scanning
        # every text channel (and the risk of deleting the wrong message).
        menu = await SelfRolesQueries.get_menu(database_service.pool, mid)
        deleted = await SelfRolesQueries.delete_menu(database_service.pool, mid)
        if menu is not None and interaction.guild is not None:
            ch = interaction.guild.get_channel(int(menu.get("channel_id", 0)))
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(mid)
                    await msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        await interaction.followup.send(
            "Menu smazáno. ✅" if deleted else "Žádné takové menu v DB nenalezeno.",
            ephemeral=True,
        )

    @app_commands.command(
        name="selfrole_classes",
        description="Quick menu from the configured year/class roles (admin)",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_roles=True)
    async def selfrole_classes(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member) or not self._is_admin(interaction.user):
            return await interaction.response.send_message(
                "Na tohle potřebuješ oprávnění Spravovat role.", ephemeral=True
            )
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)

        class_ids = list(getattr(self.bot.config, "classes_role_ids", []) or [])
        # Resolve to live roles, naming options by guild role name.
        role_ids: list[int] = []
        labels: dict[str, str] = {}
        for rid in class_ids[:MAX_OPTIONS]:
            role = interaction.guild.get_role(int(rid))
            if role is None:
                continue
            role_ids.append(role.id)
            labels[str(role.id)] = role.name
        if not role_ids:
            return await interaction.response.send_message(
                "V configu nejsou žádné platné `classes_role_ids` na tomto serveru.",
                ephemeral=True,
            )
        # Pick exactly one year/class is the usual intent → min 0, max 1.
        await self.publish_menu(
            interaction,
            title="Vyber si ročník / třídu",
            role_ids=role_ids,
            labels=labels,
            min_values=0,
            max_values=1,
        )

    async def cog_unload(self):
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.remove_command(self.group.name, guild=guild_obj)
            self.bot.tree.remove_command("selfrole_classes", guild=guild_obj)
        except Exception:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(SelfRolesCog(bot))
