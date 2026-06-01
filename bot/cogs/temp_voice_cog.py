# bot/cogs/temp_voice_cog.py
#
# Temporary "join-to-create" voice channels (Discord-style temp VC).
#
# Flow:
#   1. An admin sets a "hub" voice channel with /voicehub set <kanál>.
#   2. When any member joins that hub, the cog creates a personal temp voice
#      channel ("🔊 {jméno}") in the hub's category, moves the member into it,
#      and records it in `temp_voice_channels`.
#   3. The temp channel's owner can manage it via the /voice command group
#      (rename, limit, lock/unlock, kick).
#   4. As soon as a temp channel becomes empty it is deleted and its row removed.
#   5. On startup (cog_load) orphaned temp channels (empty or already deleted
#      out-of-band) are cleaned up.
#
# Pure decision logic lives in bot/utils/temp_voice_logic.py (unit-tested).
# All DB access tolerates a missing pool gracefully.
from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.temp_voice_queries import TempVoiceQueries, VoiceHubQueries
from bot.utils.temp_voice_logic import (
    can_claim_ownership,
    clamp_user_limit,
    is_owner,
    pick_new_owner,
    sanitize_rename,
    should_delete_channel,
    temp_channel_name,
)

logger = logging.getLogger(__name__)


def _human_member_ids(channel: discord.VoiceChannel) -> list[int]:
    """Ids of the non-bot members currently sitting in a voice channel."""
    return [m.id for m in channel.members if not m.bot]


class TempVoiceCog(commands.Cog):
    """Dočasné (join-to-create) hlasové kanály."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)
        self.moderator_role_id = getattr(bot.config, "moderator_role_id", 0)

    async def cog_load(self) -> None:
        pool = database_service.pool
        await VoiceHubQueries.ensure_schema(pool)
        await TempVoiceQueries.ensure_schema(pool)

        # Register slash command groups for the configured guild. Central sync is
        # handled once in main (we deliberately do NOT sync here).
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            for grp in (self.voicehub_group, self.voice_group):
                self.bot.tree.add_command(grp, guild=guild_obj)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[TempVoice] command register: {e}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Orphan cleanup must wait until the gateway is ready so channels resolve.
        await self._cleanup_orphans()

    # ------------------------------------------------------------- permissions #
    def _is_admin(self, member: discord.Member) -> bool:
        if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
            return True
        wanted = {self.admin_role_id, self.moderator_role_id} - {0}
        return any(r.id in wanted for r in getattr(member, "roles", []))

    # --------------------------------------------------------- orphan cleanup #
    async def _cleanup_orphans(self) -> None:
        """Delete temp channels that are empty or no longer exist (post-restart)."""
        pool = database_service.pool
        try:
            rows = await TempVoiceQueries.all_channels(pool)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[TempVoice] orphan list failed: {e}")
            return
        for row in rows:
            cid = int(row["channel_id"])
            channel = self.bot.get_channel(cid)
            if channel is None:
                # Channel was deleted out-of-band; just drop the stale row.
                await TempVoiceQueries.remove(pool, cid)
                continue
            if not isinstance(channel, discord.VoiceChannel):
                await TempVoiceQueries.remove(pool, cid)
                continue
            if should_delete_channel(_human_member_ids(channel)):
                await self._delete_temp_channel(channel)

    async def _delete_temp_channel(self, channel: discord.VoiceChannel) -> None:
        """Delete a temp channel and its DB row, tolerating manual deletion."""
        pool = database_service.pool
        try:
            await channel.delete(reason="Dočasný hlasový kanál je prázdný")
        except discord.NotFound:
            pass  # already gone (deleted manually / race) — fine
        except discord.Forbidden:
            logger.warning(f"[TempVoice] no permission to delete channel {channel.id}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[TempVoice] delete channel {channel.id} failed: {e}")
        finally:
            await TempVoiceQueries.remove(pool, channel.id)

    # --------------------------------------------------- voice state listener #
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return
        pool = database_service.pool

        # 1) Joined the hub -> spawn a personal temp channel and move them in.
        if after.channel is not None and (
            before.channel is None or before.channel.id != after.channel.id
        ):
            await self._maybe_spawn_temp(member, after.channel)

        # 2) Left a temp channel that is now empty -> tear it down.
        if before.channel is not None and (
            after.channel is None or after.channel.id != before.channel.id
        ):
            await self._maybe_cleanup_left(before.channel)

    async def _maybe_spawn_temp(
        self, member: discord.Member, joined: discord.abc.GuildChannel
    ) -> None:
        pool = database_service.pool
        guild = member.guild
        hub = await VoiceHubQueries.get_hub(pool, guild.id)
        if not hub or int(hub["hub_channel_id"]) != joined.id:
            return

        category = None
        cat_id = hub.get("category_id")
        if cat_id:
            category = guild.get_channel(int(cat_id))
            if not isinstance(category, discord.CategoryChannel):
                category = None
        if category is None and isinstance(joined, discord.VoiceChannel):
            category = joined.category

        name = temp_channel_name(member.display_name)
        try:
            new_channel = await guild.create_voice_channel(
                name=name,
                category=category,
                reason=f"Dočasný hlasový kanál pro {member}",
            )
        except discord.Forbidden:
            logger.warning("[TempVoice] missing permission to create voice channel")
            return
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[TempVoice] create voice channel failed: {e}")
            return

        await TempVoiceQueries.add(
            pool, channel_id=new_channel.id, owner_id=member.id, guild_id=guild.id
        )

        try:
            await member.move_to(new_channel, reason="Přesun do dočasného kanálu")
        except (discord.NotFound, discord.HTTPException):
            # The member may have left before we could move them; if the freshly
            # made channel is empty, clean it up immediately.
            if should_delete_channel(_human_member_ids(new_channel)):
                await self._delete_temp_channel(new_channel)

    async def _maybe_cleanup_left(self, left: discord.abc.GuildChannel) -> None:
        if not isinstance(left, discord.VoiceChannel):
            return
        pool = database_service.pool
        if not await TempVoiceQueries.is_temp(pool, left.id):
            return
        remaining = _human_member_ids(left)
        if should_delete_channel(remaining):
            await self._delete_temp_channel(left)
            return
        # Channel still occupied — if the owner just left, hand ownership to a
        # remaining member so the channel stays manageable.
        owner_id = await TempVoiceQueries.get_owner(pool, left.id)
        if owner_id is not None and owner_id not in remaining:
            new_owner = pick_new_owner(owner_id, remaining)
            if new_owner is not None:
                await TempVoiceQueries.set_owner(
                    pool, channel_id=left.id, owner_id=new_owner
                )

    @commands.Cog.listener()
    async def on_guild_channel_delete(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        """Keep DB in sync when channels are deleted out-of-band.

        * A tracked temp channel deleted manually -> drop its stale row.
        * The configured hub channel deleted -> drop the hub config so joins
          stop trying to spawn into a dead reference.
        """
        pool = database_service.pool
        guild = getattr(channel, "guild", None)
        if guild is None:
            return
        try:
            if await TempVoiceQueries.is_temp(pool, channel.id):
                await TempVoiceQueries.remove(pool, channel.id)
                return
            hub = await VoiceHubQueries.get_hub(pool, guild.id)
            if hub and int(hub["hub_channel_id"]) == channel.id:
                await VoiceHubQueries.clear_hub(pool, guild.id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[TempVoice] channel delete sync failed: {e}")

    # -------------------------------------------------- owner-command helpers #
    async def _resolve_owned_channel(
        self, itx: Interaction
    ) -> discord.VoiceChannel | None:
        """Return the caller's current temp voice channel iff they own it.

        Sends an ephemeral error and returns None otherwise. The caller must be
        connected to the temp channel they want to manage.
        """
        pool = database_service.pool
        member = itx.user
        voice = getattr(member, "voice", None)
        channel = voice.channel if voice else None
        if not isinstance(channel, discord.VoiceChannel):
            await itx.response.send_message(
                "⛔ Musíš být ve svém dočasném hlasovém kanálu.", ephemeral=True
            )
            return None
        owner_id = await TempVoiceQueries.get_owner(pool, channel.id)
        if owner_id is None:
            await itx.response.send_message(
                "⛔ Tohle není dočasný hlasový kanál.", ephemeral=True
            )
            return None
        if not is_owner(owner_id, member.id):
            await itx.response.send_message(
                "⛔ Tento kanál nepatří tobě.", ephemeral=True
            )
            return None
        return channel

    # --------------------------------------------------------- /voicehub group #
    voicehub_group = app_commands.Group(
        name="voicehub",
        description="Správa hub kanálu (join-to-create)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_channels=True),
    )

    @voicehub_group.command(
        name="set", description="Nastaví hub hlasový kanál (vstup vytvoří dočasný kanál)."
    )
    @app_commands.describe(kanal="Hlasový kanál, který bude sloužit jako hub")
    async def voicehub_set(self, itx: Interaction, kanal: discord.VoiceChannel) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_admin(itx.user):
            return await itx.response.send_message("⛔ Jen pro adminy.", ephemeral=True)
        category_id = kanal.category.id if kanal.category else None
        await VoiceHubQueries.set_hub(
            database_service.pool,
            guild_id=itx.guild_id or 0,
            hub_channel_id=kanal.id,
            category_id=category_id,
        )
        await itx.response.send_message(
            f"✅ Hub nastaven na {kanal.mention}. "
            "Vstup do něj teď vytvoří dočasný kanál.",
            ephemeral=True,
        )

    # ------------------------------------------------------------- /voice group #
    voice_group = app_commands.Group(
        name="voice", description="Správa tvého dočasného hlasového kanálu"
    )

    @voice_group.command(name="rename", description="Přejmenuje tvůj dočasný kanál.")
    @app_commands.describe(nazev="Nový název kanálu")
    async def voice_rename(self, itx: Interaction, nazev: str) -> None:
        channel = await self._resolve_owned_channel(itx)
        if channel is None:
            return
        try:
            clean = sanitize_rename(nazev)
        except ValueError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
        try:
            await channel.edit(name=clean, reason="Vlastník přejmenoval kanál")
        except discord.NotFound:
            return await itx.response.send_message("Kanál už neexistuje.", ephemeral=True)
        except discord.HTTPException as e:
            return await itx.response.send_message(f"Nepodařilo se přejmenovat: {e}", ephemeral=True)
        await itx.response.send_message(f"✅ Kanál přejmenován na **{clean}**.", ephemeral=True)

    @voice_group.command(name="limit", description="Nastaví limit uživatelů (0 = bez limitu).")
    @app_commands.describe(pocet="Maximální počet uživatelů (0–99, 0 = bez limitu)")
    async def voice_limit(self, itx: Interaction, pocet: int) -> None:
        channel = await self._resolve_owned_channel(itx)
        if channel is None:
            return
        limit = clamp_user_limit(pocet)
        try:
            await channel.edit(user_limit=limit, reason="Vlastník nastavil limit")
        except discord.NotFound:
            return await itx.response.send_message("Kanál už neexistuje.", ephemeral=True)
        except discord.HTTPException as e:
            return await itx.response.send_message(f"Nepodařilo se nastavit limit: {e}", ephemeral=True)
        txt = "bez limitu" if limit == 0 else f"{limit} uživatelů"
        await itx.response.send_message(f"✅ Limit nastaven na **{txt}**.", ephemeral=True)

    @voice_group.command(name="lock", description="Zamkne kanál (nikdo další se nepřipojí).")
    async def voice_lock(self, itx: Interaction) -> None:
        await self._set_lock(itx, locked=True)

    @voice_group.command(name="unlock", description="Odemkne kanál.")
    async def voice_unlock(self, itx: Interaction) -> None:
        await self._set_lock(itx, locked=False)

    async def _set_lock(self, itx: Interaction, *, locked: bool) -> None:
        channel = await self._resolve_owned_channel(itx)
        if channel is None:
            return
        guild = channel.guild
        overwrite = channel.overwrites_for(guild.default_role)
        overwrite.connect = False if locked else None
        try:
            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason="Vlastník zamkl/odemkl kanál",
            )
        except discord.NotFound:
            return await itx.response.send_message("Kanál už neexistuje.", ephemeral=True)
        except discord.HTTPException as e:
            return await itx.response.send_message(f"Nepodařilo se: {e}", ephemeral=True)
        await itx.response.send_message(
            "🔒 Kanál zamknut." if locked else "🔓 Kanál odemknut.", ephemeral=True
        )

    @voice_group.command(
        name="claim",
        description="Převezme kanál, pokud jeho vlastník odešel.",
    )
    async def voice_claim(self, itx: Interaction) -> None:
        pool = database_service.pool
        member = itx.user
        voice = getattr(member, "voice", None)
        channel = voice.channel if voice else None
        if not isinstance(channel, discord.VoiceChannel):
            return await itx.response.send_message(
                "⛔ Musíš být v dočasném hlasovém kanálu, který chceš převzít.",
                ephemeral=True,
            )
        owner_id = await TempVoiceQueries.get_owner(pool, channel.id)
        if owner_id is None:
            return await itx.response.send_message(
                "⛔ Tohle není dočasný hlasový kanál.", ephemeral=True
            )
        if is_owner(owner_id, member.id):
            return await itx.response.send_message(
                "Tento kanál už je tvůj. 🙂", ephemeral=True
            )
        present = _human_member_ids(channel)
        if not can_claim_ownership(owner_id, present, member.id):
            return await itx.response.send_message(
                "⛔ Kanál nelze převzít – jeho vlastník je stále přítomen.",
                ephemeral=True,
            )
        ok = await TempVoiceQueries.set_owner(
            pool, channel_id=channel.id, owner_id=member.id
        )
        if not ok:
            return await itx.response.send_message(
                "Nepodařilo se převzít kanál, zkus to prosím znovu.", ephemeral=True
            )
        await itx.response.send_message(
            "✅ Převzal/a jsi tento kanál. Teď ho můžeš spravovat přes `/voice`.",
            ephemeral=True,
        )

    @voice_group.command(name="kick", description="Vyhodí uživatele z tvého kanálu.")
    @app_commands.describe(uzivatel="Koho vyhodit z kanálu")
    async def voice_kick(self, itx: Interaction, uzivatel: discord.Member) -> None:
        channel = await self._resolve_owned_channel(itx)
        if channel is None:
            return
        if uzivatel.id == itx.user.id:
            return await itx.response.send_message("Nemůžeš vyhodit sám sebe.", ephemeral=True)
        member_voice = getattr(uzivatel, "voice", None)
        if not member_voice or not member_voice.channel or member_voice.channel.id != channel.id:
            return await itx.response.send_message(
                f"{uzivatel.mention} není v tomto kanálu.", ephemeral=True
            )
        try:
            await uzivatel.move_to(None, reason="Vyhozen vlastníkem dočasného kanálu")
        except discord.NotFound:
            return await itx.response.send_message("Uživatel už není v kanálu.", ephemeral=True)
        except discord.HTTPException as e:
            return await itx.response.send_message(f"Nepodařilo se vyhodit: {e}", ephemeral=True)
        await itx.response.send_message(f"👢 {uzivatel.mention} vyhozen.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVoiceCog(bot))
