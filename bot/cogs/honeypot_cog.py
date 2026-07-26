# bot/cogs/honeypot_cog.py
#
# Honeypot channel: a public, deliberately-empty channel placed at the top of
# the server that nobody has a reason to post in.
#
# Compromised Discord accounts blast their spam into every channel they can
# reach, so a channel at the top gets hit within the first few messages. A human
# posting there is either confused (and reads the big red warning) or testing.
#
# Escalation is per user and persists forever (see honeypot_queries):
#   1st post -> delete it, purge everything they posted in the last 30 min,
#               24h timeout, DM explaining they are probably compromised
#   2nd post -> kick
#   3rd post -> ban
#
# The purge relies on RecentMessageIndex, not on scanning channel history —
# Discord has no "messages by user since T" endpoint, and scanning dozens of
# channels while an account is actively spamming is the worst possible moment
# to spend rate limit.
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import timedelta
from typing import Any

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.honeypot_queries import HoneypotQueries
from bot.services.logging_service import LogLevel
from bot.services.message_index_service import RecentMessageIndex
from bot.services.shame_reporter import ShameAction, get_shame_reporter

logger = logging.getLogger(__name__)

# How far back a first-offence purge reaches.
PURGE_WINDOW_SECONDS = 30 * 60

# First-offence timeout length.
MUTE_DURATION_SECONDS = 24 * 60 * 60

# Ban deletes messages natively; 7 days is Discord's maximum.
BAN_DELETE_SECONDS = 7 * 24 * 60 * 60

# Discord's hard cap for one bulk-delete call.
BULK_DELETE_CHUNK = 100

# Marker embedded in the warning message's footer so the bot recognises its own
# panel after a restart and updates it instead of posting a duplicate.
WARNING_MARKER = "vsb-honeypot-warning-v1"


# --------------------------------------------------------------------------- #
# Pure helpers (Discord-free — unit tested in tests/test_honeypot.py)
# --------------------------------------------------------------------------- #


def timeout_until():
    """Timeout expiry as an aware datetime — discord.py wants a point, not a delta."""
    return discord.utils.utcnow() + timedelta(seconds=MUTE_DURATION_SECONDS)


def decide_action(offense_count: int) -> str:
    """
    Map an offence count to an action.

    Counts above three keep banning: once someone is at that level there is no
    milder step left, and returning something unexpected would silently do
    nothing.
    """
    if offense_count <= 1:
        return "mute"
    if offense_count == 2:
        return "kick"
    return "ban"


def is_immune(
    *,
    is_bot: bool,
    is_webhook: bool,
    member_role_ids: set[int],
    privileged_role_ids: set[int],
    has_admin_permission: bool,
) -> bool:
    """
    True when the author must not be punished.

    Beyond courtesy, this is a hard technical requirement: Discord refuses
    timeout/kick/ban on a member whose top role outranks the bot's, so without
    this the bot would raise Forbidden and log an error instead of a clean note.
    """
    if is_bot or is_webhook:
        return True
    if has_admin_permission:
        return True
    return bool(member_role_ids & privileged_role_ids)


def format_purge_summary(by_channel: dict[int, list[int]]) -> str:
    """Human summary of what a purge is about to remove."""
    total = sum(len(v) for v in by_channel.values())
    if not total:
        return "žádné další zprávy"
    return f"{total} zpráv v {len(by_channel)} kanálech"


def truncate_archive(entries: list[dict[str, Any]], limit: int = 1000) -> str:
    """
    Render archived message contents for the mod-log embed, capped at ``limit``
    characters so the embed cannot exceed Discord's field limit.

    Deleting someone's messages is irreversible, so the archive is the only way
    to tell a real compromise from a false alarm afterwards.
    """
    if not entries:
        return "_(žádný obsah)_"
    out: list[str] = []
    used = 0
    for e in entries:
        text = (e.get("content") or "").replace("\n", " ").strip() or "_(bez textu)_"
        line = f"<#{e['channel_id']}>: {text}"
        if len(line) > 200:
            line = line[:197] + "…"
        if used + len(line) + 1 > limit:
            out.append(f"… a další ({len(entries) - len(out)})")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Embeds
# --------------------------------------------------------------------------- #


def build_warning_embed() -> discord.Embed:
    """The big red do-not-post sign, Czech first then English."""
    embed = discord.Embed(
        title="⛔  NEPIŠ SEM  ·  DO NOT POST HERE  ⛔",
        description=(
            "# 🚨 TATO MÍSTNOST JE PAST NA SPAM 🚨\n"
            "# 🚨 THIS CHANNEL IS A SPAM TRAP 🚨\n\n"
            "**Nepiš sem. Vůbec. Ani „test“, ani smajlíka.**\n"
            "**Do not post here. At all. Not even a test or an emoji.**"
        ),
        color=discord.Color.red(),
    )
    embed.add_field(
        name="🇨🇿  Proč to tu je",
        value=(
            "Když někomu ukradnou účet, začne automaticky rozesílat spam do všech "
            "místností. Tahle je schválně úplně nahoře a otevřená, takže ji "
            "napadený účet zasáhne mezi prvními — a my ho zastavíme dřív, "
            "než zaspamuje zbytek serveru.\n\n"
            "**Co se stane, když sem napíšeš:**\n"
            "1️⃣ **první zpráva** → smažeme ji i všechno, co jsi napsal(a) za "
            "posledních 30 minut, dostaneš **umlčení na 24 hodin** a soukromou "
            "zprávu s návodem\n"
            "2️⃣ **druhá zpráva** → **vyhození ze serveru**\n"
            "3️⃣ **třetí zpráva** → **trvalý ban**"
        ),
        inline=False,
    )
    embed.add_field(
        name="🇬🇧  Why this exists",
        value=(
            "Hacked accounts automatically blast spam into every channel. This "
            "one sits at the very top and is open on purpose, so a compromised "
            "account hits it first — letting us stop it before the rest of the "
            "server gets flooded.\n\n"
            "**What happens if you post here:**\n"
            "1️⃣ **first message** → it is deleted along with everything you "
            "posted in the last 30 minutes, you get a **24-hour timeout** and a DM\n"
            "2️⃣ **second message** → **kick**\n"
            "3️⃣ **third message** → **permanent ban**"
        ),
        inline=False,
    )
    embed.add_field(
        name="✅  Nejsi hacknutý a napsal(a) jsi sem omylem?",
        value=(
            "Nic se neděje — napiš administrátorům a umlčení ti zrušíme.\n"
            "*Posted here by mistake? Message the admins and we will lift it.*"
        ),
        inline=False,
    )
    embed.set_footer(text=WARNING_MARKER)
    return embed


def build_compromise_dm_embed(guild_name: str) -> discord.Embed:
    """DM sent on the first offence — the user may genuinely not know."""
    embed = discord.Embed(
        title="⚠️ Tvůj Discord účet je pravděpodobně napadený",
        description=(
            f"Na serveru **{guild_name}** jsi napsal(a) do místnosti, která slouží "
            "výhradně jako past na spam od ukradených účtů. Skoro jistě to nebylo "
            "vědomé — takhle se chová malware nebo někdo, kdo se ti dostal do účtu.\n\n"
            "*You posted in a channel that exists only as a trap for spam from "
            "compromised accounts. This is usually not something you did on purpose.*"
        ),
        color=discord.Color.orange(),
    )
    embed.add_field(
        name="🔐 Udělej tohle hned",
        value=(
            "1. **Změň si heslo** k Discordu (a všude, kde ho máš stejné)\n"
            "2. Zapni **dvoufázové ověření** (Nastavení → Můj účet)\n"
            "3. Zkontroluj **Autorizované aplikace** a odeber, co nepoznáváš\n"
            "4. Odhlas se ze všech zařízení (Nastavení → Zařízení)\n"
            "5. Projeď si počítač antivirem"
        ),
        inline=False,
    )
    embed.add_field(
        name="🔐 Do this now (EN)",
        value=(
            "1. **Change your Discord password** (and anywhere you reused it)\n"
            "2. Enable **two-factor authentication**\n"
            "3. Review **Authorized Apps** and revoke anything unfamiliar\n"
            "4. Log out of all devices\n"
            "5. Run an antivirus scan"
        ),
        inline=False,
    )
    embed.add_field(
        name="⏳ Co jsme udělali",
        value=(
            "Smazali jsme tvoje zprávy z posledních 30 minut a dali ti umlčení "
            "na 24 hodin, aby případný spam nepokračoval. Až si účet zabezpečíš, "
            "napiš administrátorům a umlčení zrušíme dřív.\n\n"
            "*We removed your last 30 minutes of messages and muted you for 24 "
            "hours. Contact the admins once your account is secured.*"
        ),
        inline=False,
    )
    return embed


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class HoneypotCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.index = RecentMessageIndex(ttl_seconds=PURGE_WINDOW_SECONDS)
        self._prune_task: asyncio.Task | None = None
        # Guards against two messages from the same user racing through the
        # escalation path and both reading offence count 1.
        self._locks: dict[int, asyncio.Lock] = {}

    # ---------------- lifecycle ----------------

    async def cog_load(self):
        await HoneypotQueries.ensure_schema(database_service.pool)
        if self._prune_task is None:
            self._prune_task = asyncio.create_task(self._prune_loop(), name="honeypot-prune")

    async def cog_unload(self):
        if self._prune_task:
            self._prune_task.cancel()
            self._prune_task = None

    async def _prune_loop(self):
        """Expire index entries so memory stays flat on a quiet server."""
        while True:
            try:
                await asyncio.sleep(300)
                self.index.prune(now=time.time())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Honeypot] prune loop: %s", e)

    @property
    def channel_id(self) -> int:
        return int(getattr(self.bot.config, "honeypot_channel_id", 0) or 0)

    def _privileged_role_ids(self) -> set[int]:
        cfg = self.bot.config
        ids = {
            int(getattr(cfg, "admin_role_id", 0) or 0),
            int(getattr(cfg, "moderator_role_id", 0) or 0),
        }
        ids.discard(0)
        return ids

    # ---------------- the trap ----------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None:
            return

        # Index every human message — this is what makes the purge possible.
        if not message.author.bot:
            self.index.record(
                user_id=message.author.id,
                channel_id=message.channel.id,
                message_id=message.id,
                now=time.time(),
            )

        if self.channel_id == 0 or message.channel.id != self.channel_id:
            return
        # Never react to our own warning panel.
        if self.bot.user and message.author.id == self.bot.user.id:
            return

        member = message.author if isinstance(message.author, discord.Member) else None
        immune = is_immune(
            is_bot=bool(message.author.bot),
            is_webhook=message.webhook_id is not None,
            member_role_ids={r.id for r in member.roles} if member else set(),
            privileged_role_ids=self._privileged_role_ids(),
            has_admin_permission=bool(member and member.guild_permissions.administrator),
        )
        if immune:
            await self._log_immune_hit(message)
            return

        lock = self._locks.setdefault(message.author.id, asyncio.Lock())
        async with lock:
            await self._handle_trap_hit(message, member)

    async def _handle_trap_hit(self, message: discord.Message, member: discord.Member | None):
        guild = message.guild
        assert guild is not None

        count = await HoneypotQueries.record_offense(
            database_service.pool,
            guild_id=guild.id,
            user_id=message.author.id,
            action="pending",
        )
        action = decide_action(count)
        logger.warning(
            "[Honeypot] %s (%s) hit the trap — offence #%d -> %s",
            message.author,
            message.author.id,
            count,
            action,
        )

        # Capture the text before deleting — the Hall of Shame entry quotes it,
        # and after the delete there is nothing left to quote.
        offending_content = message.content or ""

        # Always remove the triggering message first, whatever the stage.
        try:
            await message.delete()
        except discord.HTTPException as e:
            logger.debug("[Honeypot] could not delete trigger message: %s", e)

        if action == "mute":
            await self._first_offence(message, member, guild)
        elif action == "kick":
            await self._kick(message, member, guild, count)
        else:
            await self._ban(message, member, guild, count)

        await self._report_to_shame(message, action, count, offending_content)

    async def _report_to_shame(
        self, message: discord.Message, action: str, count: int, content: str
    ) -> None:
        """Mirror the incident into the Hall of Shame, beside AutoMod's alerts."""
        reporter = get_shame_reporter()
        if reporter is None:
            return
        label = {
            "mute": "Umlčení na 24 h + promazání zpráv",
            "kick": "Vyhození ze serveru",
            "ban": "Trvalý ban",
        }.get(action, action)
        try:
            await reporter.report(
                ShameAction(
                    actor=message.author,
                    action=label,
                    rule="Nástražná místnost (honeypot)",
                    reason=(
                        f"{count}. zpráva v místnosti, kam se nesmí psát. "
                        "Typicky známka kompromitovaného účtu."
                    ),
                    channel_id=message.channel.id,
                    content=content,
                    severity="warn" if action == "mute" else "block",
                )
            )
        except Exception as e:  # never let reporting undo moderation
            logger.debug("[Honeypot] shame report failed: %s", e)

    # ---------------- stages ----------------

    async def _first_offence(
        self, message: discord.Message, member: discord.Member | None, guild: discord.Guild
    ):
        archived, by_channel = await self._purge_recent(guild, message.author.id)

        muted = False
        if member is not None:
            try:
                await member.timeout(
                    timeout_until(),
                    reason="Honeypot: první zpráva v nástražné místnosti",
                )
                muted = True
            except discord.HTTPException as e:
                logger.warning("[Honeypot] timeout failed for %s: %s", member, e)

        dm_ok = await self._dm(message.author, build_compromise_dm_embed(guild.name))

        await self._log_incident(
            title="🍯 Honeypot — 1. prohapšek (umlčení)",
            level=LogLevel.WARNING,
            author=message.author,
            fields={
                "Akce": "Timeout 24 h" if muted else "⚠️ Timeout SELHAL",
                "Promazáno": format_purge_summary(by_channel),
                "DM doručena": "✅ ano" if dm_ok else "❌ ne (zavřené DM)",
            },
            archive=archived,
        )

    async def _kick(
        self,
        message: discord.Message,
        member: discord.Member | None,
        guild: discord.Guild,
        count: int,
    ):
        ok = False
        if member is not None:
            try:
                await member.kick(reason=f"Honeypot: {count}. zpráva v nástražné místnosti")
                ok = True
            except discord.HTTPException as e:
                logger.warning("[Honeypot] kick failed for %s: %s", member, e)

        await self._log_incident(
            title="🍯 Honeypot — 2. prohapšek (kick)",
            level=LogLevel.ERROR,
            author=message.author,
            fields={
                "Akce": "Vyhozen ze serveru" if ok else "⚠️ Kick SELHAL",
                "Prohapšek č.": str(count),
            },
        )

    async def _ban(
        self,
        message: discord.Message,
        member: discord.Member | None,
        guild: discord.Guild,
        count: int,
    ):
        ok = False
        try:
            # delete_message_seconds sweeps the whole guild natively, so the
            # in-memory index is not needed at this stage.
            await guild.ban(
                discord.Object(id=message.author.id),
                reason=f"Honeypot: {count}. zpráva v nástražné místnosti",
                delete_message_seconds=BAN_DELETE_SECONDS,
            )
            ok = True
        except discord.HTTPException as e:
            logger.warning("[Honeypot] ban failed for %s: %s", message.author, e)

        await self._log_incident(
            title="🍯 Honeypot — 3. prohapšek (ban)",
            level=LogLevel.CRITICAL,
            author=message.author,
            fields={
                "Akce": "Trvalý ban + smazání 7 dní zpráv" if ok else "⚠️ Ban SELHAL",
                "Prohapšek č.": str(count),
            },
        )

    # ---------------- purge ----------------

    async def _purge_recent(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[list[dict[str, Any]], dict[int, list[int]]]:
        """
        Delete everything the user posted in the last 30 minutes, archiving the
        content first. Returns (archived_entries, {channel_id: [message_id]}).
        """
        by_channel = self.index.recent_for_user_by_channel(
            user_id, window_seconds=PURGE_WINDOW_SECONDS, now=time.time()
        )
        archived: list[dict[str, Any]] = []

        for channel_id, message_ids in by_channel.items():
            # get_channel_or_thread, not get_channel: spam posted into a thread
            # would otherwise resolve to None and be skipped entirely.
            channel = guild.get_channel_or_thread(channel_id)
            if not isinstance(channel, discord.abc.Messageable):
                continue

            to_delete: list[discord.Message] = []
            for message_id in message_ids:
                try:
                    msg = await channel.fetch_message(message_id)
                except discord.HTTPException:
                    continue  # already gone
                archived.append(
                    {
                        "channel_id": channel_id,
                        "content": msg.content,
                        "created_at": msg.created_at.isoformat(),
                    }
                )
                to_delete.append(msg)

            if not to_delete:
                continue
            # Discord caps bulk delete at 100 per call, and discord.py raises
            # ClientException — NOT HTTPException — when handed more. A spam
            # wave is exactly when that limit is hit, so chunk rather than
            # relying on the fallback to catch it.
            for start in range(0, len(to_delete), BULK_DELETE_CHUNK):
                chunk = to_delete[start : start + BULK_DELETE_CHUNK]
                try:
                    # Bulk delete needs messages younger than 14 days, which
                    # everything in a 30-minute window is.
                    await channel.delete_messages(chunk, reason="Honeypot purge")
                except (discord.HTTPException, discord.ClientException, AttributeError):
                    # Bulk delete unavailable here — one by one; already-gone
                    # messages are fine.
                    for msg in chunk:
                        with contextlib.suppress(discord.HTTPException):
                            await msg.delete()

        self.index.forget_user(user_id)
        return archived, by_channel

    # ---------------- notifications ----------------

    async def _dm(self, user: discord.abc.User, embed: discord.Embed) -> bool:
        try:
            await user.send(embed=embed)
            return True
        except discord.HTTPException:
            return False

    async def _log_incident(
        self,
        *,
        title: str,
        level: LogLevel,
        author: discord.abc.User,
        fields: dict[str, str],
        archive: list[dict[str, Any]] | None = None,
    ):
        if not self.embed_logger:
            return
        payload = {
            "Uživatel": f"{author.mention} (`{author}` / `{author.id}`)",
            **fields,
        }
        if archive is not None:
            payload["Smazaný obsah"] = truncate_archive(archive)
        try:
            await self.embed_logger.log_custom(
                service="Moderation",
                title=title,
                description="Nástražná místnost zachytila zprávu.",
                level=level,
                fields=payload,
            )
        except Exception as e:
            logger.debug("[Honeypot] incident log failed: %s", e)

    async def _log_immune_hit(self, message: discord.Message):
        if not self.embed_logger:
            return
        try:
            await self.embed_logger.log_custom(
                service="Moderation",
                title="🍯 Honeypot — zpráva od imunního účtu",
                description="Do nástražné místnosti napsal někdo s imunitou; žádný trest.",
                level=LogLevel.INFO,
                fields={
                    "Uživatel": f"{message.author.mention} (`{message.author}`)",
                    "Obsah": (message.content or "_(bez textu)_")[:300],
                },
            )
        except Exception as e:
            logger.debug("[Honeypot] immune log failed: %s", e)

    # ---------------- warning panel ----------------

    async def ensure_warning_message(self) -> str:
        """
        Make sure the warning embed is the channel's standing message.

        Idempotent: updates our previous panel if it is still there, posts a new
        one otherwise. Safe to call on every startup.
        """
        if self.channel_id == 0:
            return "honeypot_channel_id není nastaveno"
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException as e:
                return f"kanál nedostupný: {e}"
        if not isinstance(channel, discord.abc.Messageable):
            return "kanál není textový"

        embed = build_warning_embed()
        try:
            async for msg in channel.history(limit=50, oldest_first=True):
                if (
                    self.bot.user
                    and msg.author.id == self.bot.user.id
                    and msg.embeds
                    and (msg.embeds[0].footer.text or "") == WARNING_MARKER
                ):
                    await msg.edit(embed=embed)
                    return f"aktualizován existující panel ({msg.id})"
            sent = await channel.send(embed=embed)
            # Deliberately NOT pinned. Pinning emits a "someone pinned a
            # message" system message, and this channel has to read as empty
            # apart from the warning — anything else muddies the signal that
            # posting here is wrong.
            return f"publikován nový panel ({sent.id})"
        except discord.HTTPException as e:
            return f"selhalo: {e}"

    @commands.Cog.listener()
    async def on_ready(self):
        if self.channel_id:
            result = await self.ensure_warning_message()
            logger.info("[Honeypot] warning panel: %s", result)

    # ---------------- admin commands ----------------

    honeypot = app_commands.Group(
        name="honeypot",
        description="Správa nástražné místnosti proti spamu",
        default_permissions=discord.Permissions(manage_messages=True),
    )

    @honeypot.command(name="status", description="Stav nástražné místnosti")
    async def status(self, interaction: Interaction):
        stats = self.index.stats()
        embed = discord.Embed(title="🍯 Honeypot", color=discord.Color.blurple())
        embed.add_field(
            name="Místnost",
            value=f"<#{self.channel_id}>" if self.channel_id else "⚠️ nenastaveno",
            inline=False,
        )
        embed.add_field(name="Index zpráv", value=str(stats["messages"]))
        embed.add_field(name="Sledovaných uživatelů", value=str(stats["users"]))
        embed.add_field(name="Okno promazání", value=f"{PURGE_WINDOW_SECONDS // 60} min")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @honeypot.command(name="setup", description="Publikovat/aktualizovat varovný embed")
    async def setup_cmd(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await self.ensure_warning_message()
        await interaction.followup.send(f"Varovný panel: {result}", ephemeral=True)

    @honeypot.command(name="check", description="Kolik prohapšků má uživatel")
    async def check(self, interaction: Interaction, user: discord.User):
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)
        count = await HoneypotQueries.peek_offense_count(
            database_service.pool, guild_id=interaction.guild.id, user_id=user.id
        )
        nxt = decide_action(count + 1)
        await interaction.response.send_message(
            f"{user.mention}: **{count}** prohapšků. Další zpráva → **{nxt}**.",
            ephemeral=True,
        )

    @honeypot.command(name="reset", description="Vynulovat čítač uživatele")
    async def reset(self, interaction: Interaction, user: discord.User):
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)
        ok = await HoneypotQueries.reset_user(
            database_service.pool, guild_id=interaction.guild.id, user_id=user.id
        )
        await interaction.response.send_message(
            f"Čítač pro {user.mention} {'vynulován' if ok else 'nebyl nalezen'}.",
            ephemeral=True,
        )

    @honeypot.command(name="list", description="Poslední zachycení")
    async def list_cmd(self, interaction: Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("Jen na serveru.", ephemeral=True)
        rows = await HoneypotQueries.list_offenders(
            database_service.pool, guild_id=interaction.guild.id, limit=15
        )
        if not rows:
            return await interaction.response.send_message(
                "Zatím nikdo nechytil. 🎉", ephemeral=True
            )
        lines = [
            f"<@{r['user_id']}> — **{r['offense_count']}x** "
            f"(naposledy {discord.utils.format_dt(r['last_seen'], 'R')})"
            for r in rows
        ]
        embed = discord.Embed(
            title="🍯 Zachycení v nástražné místnosti",
            description="\n".join(lines),
            color=discord.Color.orange(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(HoneypotCog(bot))
