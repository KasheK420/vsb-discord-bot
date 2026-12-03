"""
bot/cogs/onboarding_extras_cog.py

MEE6-style onboarding extras, kept as a SEPARATE cog so the existing poem-based
WelcomeCog stays untouched. Three independent features:

  1. Autorole   — /autorole add|remove|list. Since the 2026-07-28 unification
                  this cog only EDITS the list; granting the roles on join is
                  done by MessagesCog from the single ``messages.autorole``
                  section (docs/database-contract.md §3.2).
                  Before that, this cog kept its own table AND the web kept
                  its own list, both fired on join and the newcomer got the
                  SUM — so editing one of them silently did half of what the
                  admin expected. The command now writes where the bot reads.
  2. Welcomecard— on join, render a PIL welcome image (avatar, "Vítej {jméno}",
                  member ordinal number) and post it to the welcome/general
                  channel. Toggleable per-guild via /welcomecard toggle. Fully
                  graceful when Pillow, the channel, or the avatar is missing.
  3. Temprole   — /temprole assign|list|cancel. Grants a role temporarily; a
                  60s background loop reaps expired grants. Persistent across
                  restarts via the temp_roles table.

Slash commands are registered guild-scoped in cog_load WITHOUT calling
tree.sync — central sync lives in main._sync_app_commands.
"""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import UTC, datetime, timedelta

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.cogs.self_roles_cog import actor_may_grant, role_has_admin
from bot.database.database_service import database_service
from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries
from bot.utils.channel_guard import refuse_and_log
from bot.utils.messages_config import MAX_ROLE_IDS, normalize_messages_config
from bot.utils.utility_logic import DurationError, format_duration, parse_duration

logger = logging.getLogger(__name__)

# Pillow is available in this project (the rank card relies on it), but we import
# defensively so a missing dependency degrades gracefully instead of crashing.
try:  # pragma: no cover - import guard
    from PIL import Image, ImageDraw, ImageFont

    _PIL_AVAILABLE = True
except Exception:  # pragma: no cover
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]
    _PIL_AVAILABLE = False


# --------------------------------------------------------------------------- #
# Pure helpers (Discord/DB-free -> unit tested in tests/test_onboarding_extras)
# --------------------------------------------------------------------------- #


def compute_expiry(now: datetime, duration_text: str) -> datetime:
    """Return the absolute expiry timestamp for a temp-role grant.

    ``duration_text`` is parsed by the shared :func:`parse_duration` helper
    (supports 30m / 1h / 1d / 7d / compound). Raises ``DurationError`` on bad
    input. The result is timezone-aware (UTC) when ``now`` is.
    """
    seconds = parse_duration(duration_text)
    return now + timedelta(seconds=seconds)


def format_member_ordinal(count: int) -> str:
    """Czech-friendly ordinal label for the welcome card, e.g. 42 -> '#42'.

    ``count`` is clamped to at least 1 (a guild always has at least its newest
    member). Non-positive / nonsense input falls back to '#1'.
    """
    try:
        n = int(count)
    except (TypeError, ValueError):
        n = 1
    if n < 1:
        n = 1
    return f"#{n}"


def member_count_caption(count: int) -> str:
    """Human caption shown on the welcome card, e.g. 'Jsi náš 42. člen!'."""
    n = format_member_ordinal(count).lstrip("#")
    return f"Jsi náš {n}. člen!"


def _draw_welcome_card(
    avatar_bytes: bytes | None, display_name: str, caption: str, guild_name: str
) -> io.BytesIO | None:
    """Synchronous Pillow part of the welcome card (runs in a worker thread)."""
    try:
        width, height = 800, 280
        img = Image.new("RGB", (width, height), (30, 33, 36))
        draw = ImageDraw.Draw(img)

        # Background accent bar.
        draw.rectangle([(0, 0), (width, 8)], fill=(67, 181, 129))

        # Paste the avatar (circular mask).
        avatar_size = 180
        if avatar_bytes:
            try:
                avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
                avatar = avatar.resize((avatar_size, avatar_size))
                mask = Image.new("L", (avatar_size, avatar_size), 0)
                ImageDraw.Draw(mask).ellipse([(0, 0), (avatar_size, avatar_size)], fill=255)
                img.paste(avatar, (40, 50), mask)
            except Exception as e:
                logger.debug(f"[OnboardingExtras] avatar render skipped: {e}")

        # Fonts: fall back to PIL's default bitmap font when TTF is missing.
        try:
            title_font = ImageFont.truetype("arial.ttf", 44)
            sub_font = ImageFont.truetype("arial.ttf", 28)
        except Exception:
            title_font = ImageFont.load_default()
            sub_font = ImageFont.load_default()

        text_x = 260
        draw.text((text_x, 80), f"Vítej {display_name}!", fill=(255, 255, 255), font=title_font)
        draw.text((text_x, 150), caption, fill=(67, 181, 129), font=sub_font)
        draw.text((text_x, 195), guild_name, fill=(170, 170, 170), font=sub_font)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf
    except Exception as e:
        logger.warning(f"[OnboardingExtras] welcome card render failed: {e}")
        return None


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class OnboardingExtrasCog(commands.Cog):
    """Autorole + welcome card + temporary roles."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)
        self.moderator_role_id = getattr(bot.config, "moderator_role_id", 0)
        # Where to post the welcome card (prefer welcome, fall back to general).
        self.welcome_channel_id: int | None = getattr(
            bot.config, "welcome_channel_id", None
        ) or getattr(bot.config, "general_channel_id", None)

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def cog_load(self) -> None:
        if database_service.pool is not None:
            try:
                await OnboardingExtrasQueries.ensure_schema(database_service.pool)
            except Exception as e:
                logger.warning(f"[OnboardingExtras] ensure_schema failed: {e}")

        if not self.reap_temp_roles.is_running():
            self.reap_temp_roles.start()

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.autorole_group, guild=guild_obj)
            self.bot.tree.add_command(self.welcomecard_group, guild=guild_obj)
            self.bot.tree.add_command(self.temprole_group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands
        except Exception as e:
            logger.warning(f"[OnboardingExtras] command register: {e}")

    async def cog_unload(self) -> None:
        if self.reap_temp_roles.is_running():
            self.reap_temp_roles.cancel()

    # ------------------------------------------------------------------ #
    # permission gate
    # ------------------------------------------------------------------ #
    def _is_admin(self, member: discord.Member) -> bool:
        if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
            return True
        admin_ids = {self.admin_role_id, self.moderator_role_id}
        admin_ids.discard(0)
        return any(r.id in admin_ids for r in getattr(member, "roles", []))

    def _may_grant(self, actor: discord.Member, role: discord.Role) -> bool:
        """Hierarchy guard: staff may only hand out roles below their own top role
        (the server owner may hand out any), and never an Administrator role."""
        if role_has_admin(role):
            return False
        return actor_may_grant(
            role_position=role.position,
            actor_top_position=actor.top_role.position,
            actor_is_owner=actor.guild.owner_id == actor.id,
        )

    # ================================================================== #
    # 1) AUTOROLE — thin facade over `messages.autorole`
    # ================================================================== #
    #
    # The command stays, it just writes elsewhere. The source of truth is the
    # `messages.autorole` config section, read by MessagesCog and edited by the
    # web; if the command kept writing to its own table, the admin would again
    # have two lists, one of them silently bypassing them. This cog does not
    # grant roles on join at all.
    autorole_group = app_commands.Group(
        name="autorole",
        description="Automatic roles for new members (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    def _config_service(self):
        """The config service, or None when it is not running yet."""
        try:
            from bot.services.bot_config_service import get_config_service

            return get_config_service()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f"[OnboardingExtras] config service lookup failed: {e}")
            return None

    def _autorole_cfg(self, service) -> dict:
        """The normalized ``messages.autorole`` subsection (never incomplete)."""
        return normalize_messages_config(service.section("messages"))["autorole"]

    async def _autorole_patch(self, itx: Interaction, service, patch: dict) -> bool:
        """Write to the overlay under the name of whoever ran the command."""
        return await service.patch_section(
            "messages", {"autorole": patch}, updated_by=f"discord:{itx.user.id}"
        )

    _NO_CONFIG = (
        "⚠️ Konfigurační služba zrovna neběží, takže nemám kam seznam zapsat. "
        "Zkus to za chvíli, nebo uprav automatické role v administraci na webu."
    )

    @autorole_group.command(name="add", description="Add a role to the automatic roles")
    @app_commands.rename(pro_boty="for_bots")
    @app_commands.describe(
        role="Role every new member gets on join",
        pro_boty="True = role for newly joined bots instead of humans (default: humans)",
    )
    async def autorole_add(
        self, itx: Interaction, role: discord.Role, pro_boty: bool = False
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)

        # Reject roles the bot could never actually grant, so the admin finds out
        # now instead of silently at every join.
        if role.is_default():
            return await itx.response.send_message(
                "Roli **@everyone** nelze přidat (má ji každý automaticky).",
                ephemeral=True,
            )
        if role.managed:
            return await itx.response.send_message(
                f"Role **{role.name}** je spravovaná integrací (bot/booster) "
                "a nelze ji přidělovat ručně.",
                ephemeral=True,
            )
        if not self._may_grant(itx.user, role):
            return await itx.response.send_message(
                f"⛔ Roli **{role.name}** nemůžeš přidat: je výš než tvoje nejvyšší role "
                "(nebo má právo Administrátor).",
                ephemeral=True,
            )
        me = itx.guild.me
        if me is not None and role >= me.top_role:
            return await itx.response.send_message(
                f"⚠️ Role **{role.name}** je výš (nebo stejně) jako moje nejvyšší "
                "role, takže bych ji novým členům nedokázal přidělit. Posuň mou "
                "roli výš a zkus to znovu.",
                ephemeral=True,
            )

        service = self._config_service()
        if service is None:
            return await itx.response.send_message(self._NO_CONFIG, ephemeral=True)
        cfg = self._autorole_cfg(service)
        key = "bot_role_ids" if pro_boty else "role_ids"
        target = "boty" if pro_boty else "lidi"
        current = list(cfg[key])
        if role.id in current:
            return await itx.response.send_message(
                f"Role **{role.name}** už je v seznamu (pro {target}).", ephemeral=True
            )
        if len(current) >= MAX_ROLE_IDS:
            return await itx.response.send_message(
                f"Seznam už má {MAX_ROLE_IDS} rolí, což je maximum. Nejdřív něco odeber.",
                ephemeral=True,
            )
        current.append(role.id)
        patch: dict = {key: current}
        # The old path had no on/off switch; roles were just granted. If the
        # command only wrote the id into a disabled section, the admin would
        # wait for a role that never comes.
        notes: list[str] = []
        if not cfg["enabled"]:
            patch["enabled"] = True
            notes.append("automatické role jsem zároveň **zapnul**")
        if pro_boty and cfg["skip_bots"]:
            patch["skip_bots"] = False
            notes.append("a povolil je i pro boty")

        if not await self._autorole_patch(itx, service, patch):
            return await itx.response.send_message(
                "❌ Zápis do konfigurace se nepovedl (databáze?). Nic jsem nezměnil.",
                ephemeral=True,
            )
        tail = f" — {', '.join(notes)}." if notes else "."
        await itx.response.send_message(
            f"✅ Role **{role.name}** přidána mezi automatické role (pro {target}){tail}",
            ephemeral=True,
        )

    @autorole_group.command(name="remove", description="Remove a role from the automatic roles")
    @app_commands.rename(pro_boty="for_bots")
    @app_commands.describe(
        role="Role to remove from the list",
        pro_boty="True = remove from the bots list (default: humans)",
    )
    async def autorole_remove(
        self, itx: Interaction, role: discord.Role, pro_boty: bool = False
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        service = self._config_service()
        if service is None:
            return await itx.response.send_message(self._NO_CONFIG, ephemeral=True)
        cfg = self._autorole_cfg(service)
        key = "bot_role_ids" if pro_boty else "role_ids"
        target = "boty" if pro_boty else "lidi"
        current = list(cfg[key])
        if role.id not in current:
            return await itx.response.send_message(
                f"Role **{role.name}** v seznamu (pro {target}) není.", ephemeral=True
            )
        current = [r for r in current if r != role.id]
        if not await self._autorole_patch(itx, service, {key: current}):
            return await itx.response.send_message(
                "❌ Zápis do konfigurace se nepovedl (databáze?). Nic jsem nezměnil.",
                ephemeral=True,
            )
        await itx.response.send_message(
            f"✅ Role **{role.name}** odebrána ze seznamu (pro {target}).",
            ephemeral=True,
        )

    @autorole_group.command(name="list", description="List the automatic roles")
    async def autorole_list(self, itx: Interaction) -> None:
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        service = self._config_service()
        if service is None:
            return await itx.response.send_message(self._NO_CONFIG, ephemeral=True)
        cfg = self._autorole_cfg(service)
        human_ids = list(cfg["role_ids"])
        bot_ids = list(cfg["bot_role_ids"])
        if not human_ids and not bot_ids:
            return await itx.response.send_message(
                "Žádné automatické role nejsou nastaveny.", ephemeral=True
            )

        def _fmt(ids: list[int]) -> str:
            if not ids:
                return "• _žádné_"
            out = []
            for rid in ids:
                role = itx.guild.get_role(rid)
                out.append(f"• {role.mention if role else f'`{rid}` (smazaná?)'}")
            return "\n".join(out)

        # The state is printed too: a role list in a disabled section looks like
        # a working setup, and that is exactly how hour-long debates start about
        # why a newcomer did not get the role.
        state = "zapnuté" if cfg["enabled"] else "**vypnuté**"
        when = "až po ověření" if cfg["verified_only"] else "hned při vstupu"
        delay = f", odklad {cfg['delay_sec']} s" if cfg["delay_sec"] else ""
        bots_note = " (boti přeskočeni)" if cfg["skip_bots"] else ""
        msg = (
            f"Automatické role jsou {state} — přidělují se {when}{delay}{bots_note}.\n\n"
            "**Automatické role pro lidi:**\n"
            f"{_fmt(human_ids)}\n\n"
            "**Automatické role pro boty:**\n"
            f"{_fmt(bot_ids)}"
        )
        await itx.response.send_message(msg, ephemeral=True)

    # ================================================================== #
    # 2) WELCOME CARD
    # ================================================================== #
    welcomecard_group = app_commands.Group(
        name="welcomecard",
        description="Welcome image for new members (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @welcomecard_group.command(name="toggle", description="Turn the welcome image on/off")
    async def welcomecard_toggle(self, itx: Interaction) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        current = await OnboardingExtrasQueries.get_card_enabled(
            database_service.pool, itx.guild.id
        )
        new_state = not current
        await OnboardingExtrasQueries.set_card_enabled(
            database_service.pool, itx.guild.id, new_state
        )
        if new_state and not _PIL_AVAILABLE:
            return await itx.response.send_message(
                "✅ Uvítací obrázek **zapnut**, ale Pillow není dostupné — "
                "obrázek se nevygeneruje, dokud nebude knihovna nainstalována.",
                ephemeral=True,
            )
        await itx.response.send_message(
            f"✅ Uvítací obrázek je nyní **{'zapnutý' if new_state else 'vypnutý'}**.",
            ephemeral=True,
        )

    @welcomecard_group.command(
        name="preview",
        description="Preview the welcome image (only for you)",
    )
    async def welcomecard_preview(self, itx: Interaction) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        if not _PIL_AVAILABLE:
            return await itx.response.send_message(
                "Pillow není dostupné, obrázek nelze vykreslit.", ephemeral=True
            )
        # Rendering + avatar fetch can take a moment — defer so we never hit the
        # 3s interaction deadline.
        await itx.response.defer(ephemeral=True)
        member_number = itx.guild.member_count or len(itx.guild.members) or 1
        buf = await self._render_welcome_card(itx.user, member_number)
        if buf is None:
            return await itx.followup.send("Náhled se nepodařilo vygenerovat.", ephemeral=True)
        file = discord.File(buf, filename="welcome-preview.png")
        await itx.followup.send(
            content="Náhled uvítacího obrázku (tvůj profil):",
            file=file,
            ephemeral=True,
        )

    def _resolve_welcome_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        if not self.welcome_channel_id:
            return None
        ch = guild.get_channel(int(self.welcome_channel_id))
        return ch if isinstance(ch, discord.TextChannel) else None

    async def _render_welcome_card(
        self, member: discord.Member, member_number: int
    ) -> io.BytesIO | None:
        """Render a welcome PNG to an in-memory buffer. Returns None on any
        failure (missing Pillow, avatar fetch error, etc.)."""
        if not _PIL_AVAILABLE:
            return None
        avatar_bytes: bytes | None = None
        try:
            asset = member.display_avatar.replace(size=256, format="png")
            avatar_bytes = await asset.read()
        except Exception as e:
            logger.debug(f"[OnboardingExtras] avatar fetch skipped: {e}")
        # Pillow drawing is CPU-bound; keep it off the event loop.
        return await asyncio.to_thread(
            _draw_welcome_card,
            avatar_bytes,
            member.display_name,
            member_count_caption(member_number),
            member.guild.name,
        )

    async def _send_welcome_card(self, member: discord.Member) -> None:
        try:
            enabled = await OnboardingExtrasQueries.get_card_enabled(
                database_service.pool, member.guild.id
            )
        except Exception as e:
            logger.warning(f"[OnboardingExtras] card flag read failed: {e}")
            return
        if not enabled:
            return

        channel = self._resolve_welcome_channel(member.guild)
        if channel is None:
            logger.debug("[OnboardingExtras] no welcome channel configured/available")
            return

        member_number = member.guild.member_count or len(member.guild.members) or 1
        buf = await self._render_welcome_card(member, member_number)
        if buf is None:
            return

        try:
            file = discord.File(buf, filename="welcome.png")
            if refuse_and_log(
                getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Onboarding"
            ):
                return
            await channel.send(
                content=f"Vítej <@{member.id}>! 🎉",
                file=file,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except discord.Forbidden:
            logger.warning(
                f"[OnboardingExtras] missing permission to post welcome card in {channel.id}"
            )
        except Exception as e:
            logger.warning(f"[OnboardingExtras] welcome card send failed: {e}")

    # ================================================================== #
    # join handler (welcome card only)
    # ================================================================== #
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        # Autoroles are DELIBERATELY not here. MessagesCog grants them from the
        # single config (`messages.autorole`); both cogs used to grant them at
        # once and a new member got the sum of both lists. See the file header.
        if not member.bot:
            await self._send_welcome_card(member)

    # ================================================================== #
    # 3) TEMP ROLES
    # ================================================================== #
    temprole_group = app_commands.Group(
        name="temprole",
        description="Temporary roles (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @temprole_group.command(
        name="assign", description="Assign a role temporarily (e.g. 1h / 1d / 7d)"
    )
    @app_commands.rename(doba="duration")
    @app_commands.describe(
        user="User to give the role to",
        role="Which role",
        doba="Duration, e.g. 30m / 1h / 1d / 7d",
    )
    async def temprole_assign(
        self,
        itx: Interaction,
        user: discord.Member,
        role: discord.Role,
        doba: str,
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        try:
            expires_at = compute_expiry(_utcnow(), doba)
        except DurationError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        # Role sanity guards: @everyone and integration-managed roles can't be
        # assigned by the bot, and a role at/above our top role is out of reach.
        if role.is_default():
            return await itx.response.send_message(
                "Roli **@everyone** nelze přidělit dočasně.", ephemeral=True
            )
        if role.managed:
            return await itx.response.send_message(
                f"Role **{role.name}** je spravovaná integrací a nelze ji přidělit ručně.",
                ephemeral=True,
            )
        if not self._may_grant(itx.user, role):
            return await itx.response.send_message(
                "⛔ Tuhle roli nemůžeš přidělit: je výš než tvoje nejvyšší role "
                "(nebo má právo Administrátor).",
                ephemeral=True,
            )
        me = itx.guild.me
        if me is not None and role >= me.top_role:
            return await itx.response.send_message(
                "Tuto roli nemůžu spravovat (je výš než moje role).", ephemeral=True
            )
        if database_service.pool is None:
            # Without the row the reaper could never take the role back again.
            return await itx.response.send_message(
                "⚠️ Databáze je nedostupná, dočasnou roli teď nejde přidělit.", ephemeral=True
            )

        try:
            await user.add_roles(role, reason=f"Dočasná role do {expires_at.isoformat()}")
        except discord.Forbidden:
            return await itx.response.send_message(
                "Nemám oprávnění přidělit tuto roli.", ephemeral=True
            )
        except Exception as e:
            logger.warning(f"[OnboardingExtras] temprole add failed: {e}")
            return await itx.response.send_message(
                "Něco se pokazilo při přidělování role.", ephemeral=True
            )

        await OnboardingExtrasQueries.add_temp_role(
            database_service.pool,
            guild_id=itx.guild.id,
            user_id=user.id,
            role_id=role.id,
            expires_at=expires_at,
        )
        secs = int((expires_at - _utcnow()).total_seconds())
        await itx.response.send_message(
            f"✅ {user.mention} dostal roli **{role.name}** na **{format_duration(secs)}** "
            f"(vyprší <t:{int(expires_at.timestamp())}:R>).",
            ephemeral=True,
        )

    @temprole_group.command(name="list", description="List active temporary roles")
    async def temprole_list(self, itx: Interaction) -> None:
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        rows = await OnboardingExtrasQueries.list_temp_roles(database_service.pool, itx.guild.id)
        if not rows:
            return await itx.response.send_message("Žádné aktivní dočasné role.", ephemeral=True)
        lines = []
        for r in rows:
            rid = int(r["role_id"])
            role = itx.guild.get_role(rid)
            role_label = role.mention if role else f"`{rid}`"
            exp: datetime = r["expires_at"]
            lines.append(
                f"• <@{r['user_id']}> — {role_label} " f"(vyprší <t:{int(exp.timestamp())}:R>)"
            )
        await itx.response.send_message(
            "**Dočasné role:**\n" + "\n".join(lines[:25]), ephemeral=True
        )

    @temprole_group.command(name="cancel", description="Cancel a temporary role and remove it now")
    @app_commands.describe(user="User who has the role", role="Which role")
    async def temprole_cancel(
        self, itx: Interaction, user: discord.Member, role: discord.Role
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        if not self._may_grant(itx.user, role):
            return await itx.response.send_message(
                "⛔ Tuhle roli nemůžeš spravovat: je výš než tvoje nejvyšší role.",
                ephemeral=True,
            )
        removed = await OnboardingExtrasQueries.cancel_temp_role(
            database_service.pool,
            guild_id=itx.guild.id,
            user_id=user.id,
            role_id=role.id,
        )
        # Best-effort role removal regardless of DB row presence.
        try:
            if role in user.roles:
                await user.remove_roles(role, reason="Zrušení dočasné role")
        except discord.Forbidden:
            pass
        except Exception as e:
            logger.warning(f"[OnboardingExtras] temprole cancel remove failed: {e}")

        if removed == 0:
            return await itx.response.send_message(
                "Žádný takový dočasný záznam nebyl nalezen (role případně odebrána).",
                ephemeral=True,
            )
        await itx.response.send_message(
            f"✅ Dočasná role **{role.name}** pro {user.mention} zrušena.", ephemeral=True
        )

    # ------------------------------------------------------------------ #
    # background reaper
    # ------------------------------------------------------------------ #
    @tasks.loop(seconds=60)
    async def reap_temp_roles(self) -> None:
        pool = database_service.pool
        if pool is None:
            return
        try:
            expired = await OnboardingExtrasQueries.get_expired(pool, _utcnow())
        except Exception as e:
            logger.warning(f"[OnboardingExtras] reap query failed: {e}")
            return
        for row in expired:
            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is not None:
                member = guild.get_member(int(row["user_id"]))
                role = guild.get_role(int(row["role_id"]))
                if member is not None and role is not None and role in member.roles:
                    try:
                        await member.remove_roles(role, reason="Vypršela dočasná role")
                    except discord.Forbidden:
                        logger.warning(
                            "[OnboardingExtras] no permission to remove expired role "
                            f"{role.id} from {member.id}"
                        )
                    except Exception as e:
                        logger.warning(f"[OnboardingExtras] expired role removal failed: {e}")
            # Always clear the row so we don't loop forever on a stale entry.
            try:
                await OnboardingExtrasQueries.delete_temp_role(pool, int(row["id"]))
            except Exception as e:
                logger.warning(f"[OnboardingExtras] reap delete failed: {e}")

    @reap_temp_roles.before_loop
    async def _before_reap(self) -> None:
        await self.bot.wait_until_ready()


def _utcnow() -> datetime:
    return datetime.now(UTC)


async def setup(bot: commands.Bot):
    await bot.add_cog(OnboardingExtrasCog(bot))
