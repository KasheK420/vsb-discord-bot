# bot/cogs/onboarding_extras_cog.py
#
# MEE6-style onboarding extras, kept as a SEPARATE cog so the existing poem-based
# WelcomeCog stays untouched. Three independent features:
#
#   1. Autorole   — on join, grant a configurable set of "base" roles. Admin
#                   manages the list via /autorole add|remove|list. This is NOT
#                   the verification/student role — it is a baseline role for
#                   brand-new members, so it never collides with verification.
#   2. Welcomecard— on join, render a PIL welcome image (avatar, "Vítej {jméno}",
#                   member ordinal number) and post it to the welcome/general
#                   channel. Toggleable per-guild via /welcomecard toggle. Fully
#                   graceful when Pillow, the channel, or the avatar is missing.
#   3. Temprole   — /temprole assign|list|cancel. Grants a role temporarily; a
#                   60s background loop reaps expired grants. Persistent across
#                   restarts via the temp_roles table.
#
# Slash commands are registered guild-scoped in cog_load WITHOUT calling
# tree.sync — central sync lives in main._sync_app_commands.
from __future__ import annotations

import io
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries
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
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[OnboardingExtras] ensure_schema failed: {e}")

        if not self.reap_temp_roles.is_running():
            self.reap_temp_roles.start()

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.autorole_group, guild=guild_obj)
            self.bot.tree.add_command(self.welcomecard_group, guild=guild_obj)
            self.bot.tree.add_command(self.temprole_group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands
        except Exception as e:  # noqa: BLE001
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

    # ================================================================== #
    # 1) AUTOROLE
    # ================================================================== #
    autorole_group = app_commands.Group(
        name="autorole",
        description="Automatické role pro nové členy (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @autorole_group.command(name="add", description="Přidá roli do automatických rolí")
    @app_commands.describe(
        role="Role, kterou dostane každý nový člen po příchodu",
        pro_boty="True = role pro nově příchozí boty místo lidí (výchozí: lidé)",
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
        me = itx.guild.me
        if me is not None and role >= me.top_role:
            return await itx.response.send_message(
                f"⚠️ Role **{role.name}** je výš (nebo stejně) jako moje nejvyšší "
                "role, takže bych ji novým členům nedokázal přidělit. Posuň mou "
                "roli výš a zkus to znovu.",
                ephemeral=True,
            )

        current = await OnboardingExtrasQueries.get_autoroles(
            database_service.pool, itx.guild.id, for_bots=pro_boty
        )
        target = "boty" if pro_boty else "lidi"
        if role.id in current:
            return await itx.response.send_message(
                f"Role **{role.name}** už je v seznamu (pro {target}).", ephemeral=True
            )
        current.append(role.id)
        await OnboardingExtrasQueries.set_autoroles(
            database_service.pool, itx.guild.id, current, for_bots=pro_boty
        )
        await itx.response.send_message(
            f"✅ Role **{role.name}** přidána mezi automatické role (pro {target}).",
            ephemeral=True,
        )

    @autorole_group.command(name="remove", description="Odebere roli z automatických rolí")
    @app_commands.describe(
        role="Role, kterou chceš odebrat ze seznamu",
        pro_boty="True = odebrat ze seznamu pro boty (výchozí: lidé)",
    )
    async def autorole_remove(
        self, itx: Interaction, role: discord.Role, pro_boty: bool = False
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        current = await OnboardingExtrasQueries.get_autoroles(
            database_service.pool, itx.guild.id, for_bots=pro_boty
        )
        target = "boty" if pro_boty else "lidi"
        if role.id not in current:
            return await itx.response.send_message(
                f"Role **{role.name}** v seznamu (pro {target}) není.", ephemeral=True
            )
        current = [r for r in current if r != role.id]
        await OnboardingExtrasQueries.set_autoroles(
            database_service.pool, itx.guild.id, current, for_bots=pro_boty
        )
        await itx.response.send_message(
            f"✅ Role **{role.name}** odebrána ze seznamu (pro {target}).",
            ephemeral=True,
        )

    @autorole_group.command(name="list", description="Vypíše automatické role")
    async def autorole_list(self, itx: Interaction) -> None:
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        human_ids = await OnboardingExtrasQueries.get_autoroles(
            database_service.pool, itx.guild.id
        )
        bot_ids = await OnboardingExtrasQueries.get_autoroles(
            database_service.pool, itx.guild.id, for_bots=True
        )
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

        msg = (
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
        description="Uvítací obrázek pro nové členy (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @welcomecard_group.command(
        name="toggle", description="Zapne/vypne uvítací obrázek"
    )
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
        description="Zobrazí náhled uvítacího obrázku (jen tobě)",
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
            return await itx.followup.send(
                "Náhled se nepodařilo vygenerovat.", ephemeral=True
            )
        file = discord.File(buf, filename="welcome-preview.png")
        await itx.followup.send(
            content="Náhled uvítacího obrázku (tvůj profil):",
            file=file,
            ephemeral=True,
        )

    def _resolve_welcome_channel(
        self, guild: discord.Guild
    ) -> discord.TextChannel | None:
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
        try:
            width, height = 800, 280
            img = Image.new("RGB", (width, height), (30, 33, 36))
            draw = ImageDraw.Draw(img)

            # Background accent bar.
            draw.rectangle([(0, 0), (width, 8)], fill=(67, 181, 129))

            # Fetch + paste the avatar (circular mask).
            avatar_size = 180
            try:
                asset = member.display_avatar.replace(size=256, format="png")
                avatar_bytes = await asset.read()
                avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
                avatar = avatar.resize((avatar_size, avatar_size))
                mask = Image.new("L", (avatar_size, avatar_size), 0)
                ImageDraw.Draw(mask).ellipse(
                    [(0, 0), (avatar_size, avatar_size)], fill=255
                )
                img.paste(avatar, (40, 50), mask)
            except Exception as e:  # noqa: BLE001
                logger.debug(f"[OnboardingExtras] avatar render skipped: {e}")

            # Fonts: fall back to PIL's default bitmap font when TTF is missing.
            try:
                title_font = ImageFont.truetype("arial.ttf", 44)
                sub_font = ImageFont.truetype("arial.ttf", 28)
            except Exception:  # noqa: BLE001
                title_font = ImageFont.load_default()
                sub_font = ImageFont.load_default()

            text_x = 260
            draw.text(
                (text_x, 80),
                f"Vítej {member.display_name}!",
                fill=(255, 255, 255),
                font=title_font,
            )
            draw.text(
                (text_x, 150),
                member_count_caption(member_number),
                fill=(67, 181, 129),
                font=sub_font,
            )
            draw.text(
                (text_x, 195),
                f"{member.guild.name}",
                fill=(170, 170, 170),
                font=sub_font,
            )

            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            return buf
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[OnboardingExtras] welcome card render failed: {e}")
            return None

    async def _send_welcome_card(self, member: discord.Member) -> None:
        try:
            enabled = await OnboardingExtrasQueries.get_card_enabled(
                database_service.pool, member.guild.id
            )
        except Exception as e:  # noqa: BLE001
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
            await channel.send(
                content=f"Vítej <@{member.id}>! 🎉",
                file=file,
                allowed_mentions=discord.AllowedMentions(
                    users=True, roles=False, everyone=False
                ),
            )
        except discord.Forbidden:
            logger.warning(
                f"[OnboardingExtras] missing permission to post welcome card in {channel.id}"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[OnboardingExtras] welcome card send failed: {e}")

    # ================================================================== #
    # join handler (autorole + welcome card)
    # ================================================================== #
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        # --- autorole (humans get the human list, bots get the bot list) ---
        try:
            role_ids = await OnboardingExtrasQueries.get_autoroles(
                database_service.pool, member.guild.id, for_bots=member.bot
            )
            me = member.guild.me
            roles = []
            for rid in role_ids:
                r = member.guild.get_role(rid)
                # Skip roles we can't actually grant (deleted, @everyone, managed,
                # or above the bot) so one bad entry doesn't abort the whole add.
                if r is None or r.is_default() or r.managed:
                    continue
                if me is not None and r >= me.top_role:
                    logger.warning(
                        f"[OnboardingExtras] skipping autorole {r.id}: above my top role"
                    )
                    continue
                roles.append(r)
            if roles:
                await member.add_roles(*roles, reason="Autorole pro nového člena")
        except discord.Forbidden:
            logger.warning(
                f"[OnboardingExtras] missing permission to assign autoroles in {member.guild.id}"
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[OnboardingExtras] autorole failed: {e}")

        # --- welcome card (humans only) ---
        if not member.bot:
            await self._send_welcome_card(member)

    # ================================================================== #
    # 3) TEMP ROLES
    # ================================================================== #
    temprole_group = app_commands.Group(
        name="temprole",
        description="Dočasné role (admin)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @temprole_group.command(
        name="assign", description="Přidělí roli dočasně (např. 1h / 1d / 7d)"
    )
    @app_commands.describe(
        user="Komu roli přidělit",
        role="Která role",
        doba="Doba trvání, např. 30m / 1h / 1d / 7d",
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
        me = itx.guild.me
        if me is not None and role >= me.top_role:
            return await itx.response.send_message(
                "Tuto roli nemůžu spravovat (je výš než moje role).", ephemeral=True
            )

        try:
            await user.add_roles(role, reason=f"Dočasná role do {expires_at.isoformat()}")
        except discord.Forbidden:
            return await itx.response.send_message(
                "Nemám oprávnění přidělit tuto roli.", ephemeral=True
            )
        except Exception as e:  # noqa: BLE001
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

    @temprole_group.command(name="list", description="Vypíše aktivní dočasné role")
    async def temprole_list(self, itx: Interaction) -> None:
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
        rows = await OnboardingExtrasQueries.list_temp_roles(
            database_service.pool, itx.guild.id
        )
        if not rows:
            return await itx.response.send_message(
                "Žádné aktivní dočasné role.", ephemeral=True
            )
        lines = []
        for r in rows:
            rid = int(r["role_id"])
            role = itx.guild.get_role(rid)
            role_label = role.mention if role else f"`{rid}`"
            exp: datetime = r["expires_at"]
            lines.append(
                f"• <@{r['user_id']}> — {role_label} "
                f"(vyprší <t:{int(exp.timestamp())}:R>)"
            )
        await itx.response.send_message(
            "**Dočasné role:**\n" + "\n".join(lines[:25]), ephemeral=True
        )

    @temprole_group.command(
        name="cancel", description="Zruší dočasnou roli a hned ji odebere"
    )
    @app_commands.describe(user="Komu", role="Která role")
    async def temprole_cancel(
        self, itx: Interaction, user: discord.Member, role: discord.Role
    ) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        if itx.guild is None:
            return await itx.response.send_message("Jen na serveru.", ephemeral=True)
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
        except Exception as e:  # noqa: BLE001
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
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[OnboardingExtras] reap query failed: {e}")
            return
        for row in expired:
            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is not None:
                member = guild.get_member(int(row["user_id"]))
                role = guild.get_role(int(row["role_id"]))
                if member is not None and role is not None and role in member.roles:
                    try:
                        await member.remove_roles(
                            role, reason="Vypršela dočasná role"
                        )
                    except discord.Forbidden:
                        logger.warning(
                            "[OnboardingExtras] no permission to remove expired role "
                            f"{role.id} from {member.id}"
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            f"[OnboardingExtras] expired role removal failed: {e}"
                        )
            # Always clear the row so we don't loop forever on a stale entry.
            try:
                await OnboardingExtrasQueries.delete_temp_role(pool, int(row["id"]))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[OnboardingExtras] reap delete failed: {e}")

    @reap_temp_roles.before_loop
    async def _before_reap(self) -> None:
        await self.bot.wait_until_ready()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def setup(bot: commands.Bot):
    await bot.add_cog(OnboardingExtrasCog(bot))
