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
# Escalation steps are additionally rate-limited in time (see
# ESCALATION_COOLDOWN_SECONDS). The per-user asyncio.Lock only serialises
# processing — it does nothing about *speed*, so three messages pasted within a
# second used to walk mute -> kick -> ban before the victim had even received
# the DM. Since the ban is irreversible and the bot otherwise never bans on its
# own (smart_moderation_service only recommends bans to staff), the honeypot has
# to make sure each step lands with enough delay for a human to react. Messages
# arriving inside the cooldown are still deleted and logged, they just do not
# advance the counter.
#
# The purge relies on RecentMessageIndex, not on scanning channel history —
# Discord has no "messages by user since T" endpoint, and scanning dozens of
# channels while an account is actively spamming is the worst possible moment
# to spend rate limit.
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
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
from bot.utils.channel_guard import allow_honeypot_panel, blocked_counts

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
#
# Do NOT bump this string. It is the only link between a running bot and the
# panel already standing in the channel; changing it means the bot stops
# recognising its own message and posts a second one — in the one channel that
# must contain exactly one message.
WARNING_MARKER = "vsb-honeypot-warning-v1"

# Shortest gap between two redraws of the counter in the panel.
#
# The panel is redrawn after every hit. Hits arrive one at a time only when things
# are calm: a compromised account sends ten a second, and Discord would reject the
# edits before the count caught up. A minute is below what a person watching the
# channel can notice, and above the rate limit.
COUNTER_REFRESH_COOLDOWN_SECONDS = 60


def _env_seconds(name: str, default: int) -> float:
    """Read a non-negative number of seconds from the environment, forgivingly."""
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        logger.warning("[Honeypot] %s is not a number, using %s", name, default)
        return float(default)
    return value if value >= 0 else float(default)


# Minimum gap between two *counted* offences of the same user.
#
# 60 s by default. The first offence already timeouts the account for 24 hours,
# so a genuinely compromised account is silenced immediately and loses nothing
# by escalating a minute slower; what the delay buys is that an accidental
# triple paste, or a client that retries a send, can no longer walk someone from
# nothing to a permanent ban inside a few seconds. A minute is also roughly the
# time it takes a real person to notice the timeout and read the DM.
ESCALATION_COOLDOWN_SECONDS = _env_seconds("HONEYPOT_ESCALATION_COOLDOWN_SECONDS", 60)

# Permissions that mark someone as staff even when no staff role is configured.
# MODERATOR_ROLE_ID defaults to "0" and the producer drops zeros, so on the
# production .env the moderator role contributes nothing — without this fallback
# a moderator posting in the trap would be punished like anyone else.
STAFF_PERMISSION_FLAGS = (
    "administrator",
    "manage_guild",
    "moderate_members",
    "ban_members",
    "kick_members",
    "manage_messages",
)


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


def should_count_offense(
    last_offense_at: float | None,
    now: float,
    cooldown_seconds: float = ESCALATION_COOLDOWN_SECONDS,
) -> bool:
    """
    May this hit advance the escalation ladder?

    False while the previous counted offence is still inside the cooldown. The
    message is deleted and logged either way — only the step to kick/ban is
    withheld, because that step is the irreversible one.
    """
    if last_offense_at is None:
        return True
    return (now - last_offense_at) >= cooldown_seconds


def cooldown_remaining(
    last_offense_at: float | None,
    now: float,
    cooldown_seconds: float = ESCALATION_COOLDOWN_SECONDS,
) -> float:
    """Seconds left before the next hit counts again (0 when it already does)."""
    if last_offense_at is None:
        return 0.0
    return max(0.0, cooldown_seconds - (now - last_offense_at))


def has_staff_permissions(permissions: Any) -> bool:
    """
    True when these Discord permissions belong to somebody who moderates.

    Mirrors ``AuthManagementCog.is_admin``: role IDs are the primary signal, but
    a misconfigured or unset role ID must not be able to lock real staff out of
    their own immunity. ``getattr`` with a default keeps this usable with any
    permissions-shaped object, including test doubles.
    """
    if permissions is None:
        return False
    return any(bool(getattr(permissions, flag, False)) for flag in STAFF_PERMISSION_FLAGS)


def is_immune(
    *,
    is_bot: bool,
    is_webhook: bool,
    member_role_ids: set[int],
    privileged_role_ids: set[int],
    has_staff_permission: bool,
) -> bool:
    """
    True when the author must not be punished.

    Beyond courtesy, this is a hard technical requirement: Discord refuses
    timeout/kick/ban on a member whose top role outranks the bot's, so without
    this the bot would raise Forbidden and log an error instead of a clean note.
    """
    if is_bot or is_webhook:
        return True
    if has_staff_permission:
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


def format_counter_value(stats: dict[str, Any] | None) -> str | None:
    """
    Counter text for the warning panel, or ``None`` when it should not be shown.

    ``None`` means "we don't know", typically an unavailable database. That is a
    different state from zero and must not be confused with it: writing "nobody yet"
    when Postgres merely went down would make the counter a liar exactly when
    someone reads it.

    The wording deliberately blames no one. Accounts that posted in the trap almost
    never chose to, and the panel is also read by whoever the trap caught.
    """
    if not stats or not stats.get("ok"):
        return None

    users = int(stats.get("users") or 0)
    offenses = int(stats.get("offenses") or 0)
    if users == 0:
        return (
            "Zatím se nechytil nikdo. Což je dobrá zpráva. 🎉\n"
            "*Nothing caught yet — which is good news.*"
        )

    # Czech has three plural forms: „účtů“ is right for 0 and 5+, „účty“ for 2 to 4,
    # „účet“ for 1. Without this it would say „1 účtů“, which everyone reads as a
    # bug and then stops trusting the text.
    def _ucty(n: int) -> str:
        if n == 1:
            return "1 účet"
        if 2 <= n <= 4:
            return f"{n} účty"
        return f"{n} účtů"

    def _zpravy(n: int) -> str:
        if n == 1:
            return "1 zpráva"
        if 2 <= n <= 4:
            return f"{n} zprávy"
        return f"{n} zpráv"

    lines = [f"Past už zachytila **{_ucty(users)}** — celkem {_zpravy(offenses)}."]

    last_30d = int(stats.get("last_30d") or 0)
    if last_30d:
        lines.append(f"Za posledních 30 dní: **{_ucty(last_30d)}**.")

    last_seen = stats.get("last_seen")
    if last_seen is not None:
        with contextlib.suppress(Exception):
            lines.append(f"Naposledy {discord.utils.format_dt(last_seen, 'R')}.")

    lines.append(
        "\nSkoro ve všech případech šlo o **napadený účet**, ne o zlý úmysl "
        "jeho majitele.\n"
        "*Almost always a compromised account, not its owner's doing.*"
    )
    return "\n".join(lines)


def build_warning_embed(stats: dict[str, Any] | None = None) -> discord.Embed:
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
    counter = format_counter_value(stats)
    if counter:
        embed.add_field(name="📊  Kolik toho past už chytila", value=counter, inline=False)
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
        # When each user's last *counted* offence happened. The lock serialises
        # but does not slow anything down; this is what keeps a burst of
        # messages from walking mute -> kick -> ban in a couple of seconds.
        self._last_offense_at: dict[int, float] = {}
        # Warning panel with the counter: ID of the remembered message and when it was
        # last redrawn. The counter is edited in place, never sent as a new message.
        self._panel_message_id: int | None = None
        self._counter_refreshed_at: float = 0.0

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
                now = time.time()
                self.index.prune(now=now)
                self.prune_cooldowns(now=now)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Honeypot] prune loop: %s", e)

    def prune_cooldowns(self, *, now: float) -> None:
        """Drop cooldown stamps nobody can still be inside — memory stays flat."""
        stale = [
            user_id
            for user_id, stamp in self._last_offense_at.items()
            if now - stamp > ESCALATION_COOLDOWN_SECONDS
        ]
        for user_id in stale:
            self._last_offense_at.pop(user_id, None)
            self._locks.pop(user_id, None)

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

    def member_is_immune(self, message: discord.Message, member: discord.Member | None) -> bool:
        """
        Immunity decision for a concrete message — the producer of the sets that
        ``is_immune`` compares.

        Kept as its own method (rather than inline in ``on_message``) so it can
        be tested with a real config object: the role IDs it derives are exactly
        where the moderator-immunity bug lived.
        """
        return is_immune(
            is_bot=bool(message.author.bot),
            is_webhook=message.webhook_id is not None,
            member_role_ids={r.id for r in getattr(member, "roles", [])} if member else set(),
            privileged_role_ids=self._privileged_role_ids(),
            has_staff_permission=has_staff_permissions(
                getattr(member, "guild_permissions", None) if member else None
            ),
        )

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
        if self.member_is_immune(message, member):
            await self._log_immune_hit(message)
            return

        lock = self._locks.setdefault(message.author.id, asyncio.Lock())
        async with lock:
            await self._handle_trap_hit(message, member)

    async def _handle_trap_hit(
        self,
        message: discord.Message,
        member: discord.Member | None,
        *,
        now: float | None = None,
    ):
        guild = message.guild
        assert guild is not None
        now = time.time() if now is None else now

        last_offense_at = self._last_offense_at.get(message.author.id)
        if not should_count_offense(last_offense_at, now, ESCALATION_COOLDOWN_SECONDS):
            await self._handle_cooldown_hit(message, last_offense_at, now)
            return
        # Stamp before doing anything slow: everything below awaits, and the
        # whole point is that the *next* message must not find a stale stamp.
        self._last_offense_at[message.author.id] = now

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
        # Counter last: the punishment and the report are what matter; redrawing the
        # panel is decoration and must not delay or break them.
        with contextlib.suppress(Exception):
            await self.refresh_counter(now=now)

    async def _handle_cooldown_hit(
        self, message: discord.Message, last_offense_at: float | None, now: float
    ) -> None:
        """
        A hit that arrived too soon after the previous one.

        The message still goes away — leaving spam standing in the trap would
        defeat the point — but the counter does not move, so a burst cannot
        reach the ban.
        """
        remaining = cooldown_remaining(last_offense_at, now, ESCALATION_COOLDOWN_SECONDS)
        logger.warning(
            "[Honeypot] %s (%s) hit the trap again after %.1fs — inside the "
            "%.0fs cooldown, deleting without escalating (%.0fs left)",
            message.author,
            message.author.id,
            now - (last_offense_at or now),
            ESCALATION_COOLDOWN_SECONDS,
            remaining,
        )
        try:
            await message.delete()
        except discord.HTTPException as e:
            logger.debug("[Honeypot] could not delete cooled-down message: %s", e)

        await self._log_incident(
            title="🍯 Honeypot — zpráva v ochranné prodlevě",
            level=LogLevel.WARNING,
            author=message.author,
            fields={
                "Akce": "Zpráva smazána, trest NEZVÝŠEN",
                "Důvod": (
                    f"Předchozí prohapšek byl před {now - (last_offense_at or now):.0f} s; "
                    f"eskalace je zamčená ještě {remaining:.0f} s."
                ),
                "Obsah": (message.content or "_(bez textu)_")[:300],
            },
        )

    async def _report_to_shame(
        self, message: discord.Message, action: str, count: int, content: str
    ) -> None:
        """
        Mirror the incident into the Hall of Shame, beside AutoMod's alerts.

        The record is sent with ``likely_compromised=True``: the trap does not catch
        people breaking the rules but accounts that stopped obeying their owner.
        The labels therefore talk about the account, not the person (rendered by
        ``shame_reporter._build_compromised_embed``).
        """
        reporter = get_shame_reporter()
        if reporter is None:
            return
        label = {
            "mute": "Umlčení na 24 h + promazání rozeslaných zpráv",
            "kick": "Odebrání ze serveru",
            "ban": "Trvalé zablokování účtu",
        }.get(action, action)
        try:
            await reporter.report(
                ShameAction(
                    actor=message.author,
                    action=label,
                    rule="Zpráva v nástražné místnosti, kam nikdo dobrovolně nepíše",
                    reason=(
                        f"Už {count}. zpráva z tohohle účtu v pasti. "
                        if count > 1
                        else "První zpráva z tohohle účtu v pasti. "
                    )
                    + (
                        "Majitel účtu za to skoro jistě nemůže — poslali jsme mu "
                        "návod, jak si účet vzít zpátky."
                    ),
                    channel_id=message.channel.id,
                    content=content,
                    severity="warn",
                    likely_compromised=True,
                )
            )
        except Exception as e:  # never let reporting undo moderation
            logger.debug("[Honeypot] shame report failed: %s", e)

    async def _record(self, message: discord.Message, kind: str, reason: str) -> None:
        """Store the action for statistics; the channel post is _report_to_shame."""
        from bot.services.shame_service import record_action

        await record_action(
            self.bot,
            user=message.author,
            kind=kind,
            reason=reason,
            channel_id=getattr(message.channel, "id", None),
            report=False,
        )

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
                await self._record(message, "timeout", "Honeypot: 1. zpráva v pasti")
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
                await self._record(message, "kick", f"Honeypot: {count}. zpráva v pasti")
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
            await self._record(message, "ban", f"Honeypot: {count}. zpráva v pasti")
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

    async def _current_stats(self) -> dict[str, Any] | None:
        """Numbers for the counter, or ``None`` when they cannot be obtained."""
        guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0)
        if not guild_id:
            return None
        try:
            return await HoneypotQueries.stats(database_service.pool, guild_id=guild_id)
        except Exception as e:
            # The counter is decoration, the panel is the warning. When numbers are
            # unavailable, the panel is published without them, never the other way round.
            logger.debug("[Honeypot] statistiky pro čítač selhaly: %s", e)
            return None

    async def ensure_warning_message(self) -> str:
        """
        Make sure the warning embed is the channel's standing message.

        Idempotent: updates our previous panel if it is still there, posts a new
        one otherwise. Safe to call on every startup.

        This is the only place in the whole bot allowed to send a message into the
        trap channel, and only inside ``allow_honeypot_panel()``. Without that
        block the global guard (``bot/utils/channel_guard.py``) would stop it
        like anyone else.

        Editing an existing panel would work without permission, because the guard
        watches ``send``, not ``edit``. The block wraps both branches on purpose:
        nobody reading this code a year from now should have to work out which of
        them needs the permission.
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

        embed = build_warning_embed(await self._current_stats())
        try:
            async with allow_honeypot_panel():
                async for msg in channel.history(limit=50, oldest_first=True):
                    if (
                        self.bot.user
                        and msg.author.id == self.bot.user.id
                        and msg.embeds
                        and (msg.embeds[0].footer.text or "") == WARNING_MARKER
                    ):
                        await msg.edit(embed=embed)
                        self._panel_message_id = msg.id
                        return f"aktualizován existující panel ({msg.id})"
                sent = await channel.send(embed=embed)
            # Deliberately NOT pinned. Pinning emits a "someone pinned a
            # message" system message, and this channel has to read as empty
            # apart from the warning — anything else muddies the signal that
            # posting here is wrong.
            self._panel_message_id = sent.id
            return f"publikován nový panel ({sent.id})"
        except discord.HTTPException as e:
            return f"selhalo: {e}"

    async def refresh_counter(self, *, force: bool = False, now: float | None = None) -> bool:
        """
        Redraw the counter in the panel. Returns True when the edit actually happened.

        Edits the remembered message **in place**, never sends a new one. That is
        the essence of the function: the channel must stay empty apart from the single
        warning, so the counter must not be a separate message that would produce a
        hundred lines in the trap after a year of operation.

        Without a remembered ID (after a restart, before ``on_ready`` finishes)
        nothing happens: looking up the panel via ``history`` on every hit would turn
        an ordinary spam wave into dozens of pointless requests.
        """
        now = time.time() if now is None else now
        if self.channel_id == 0 or self._panel_message_id is None:
            return False
        if not force and (now - self._counter_refreshed_at) < COUNTER_REFRESH_COOLDOWN_SECONDS:
            return False
        self._counter_refreshed_at = now

        channel = self.bot.get_channel(self.channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            return False
        try:
            embed = build_warning_embed(await self._current_stats())
            async with allow_honeypot_panel():
                msg = await channel.fetch_message(self._panel_message_id)
                await msg.edit(embed=embed)
            return True
        except discord.NotFound:
            # Someone deleted the panel. Forget the ID; the next ensure_warning_message
            # (bot startup or /honeypot setup) publishes it again.
            self._panel_message_id = None
            return False
        except discord.HTTPException as e:
            logger.debug("[Honeypot] překreslení čítače selhalo: %s", e)
            return False

    @commands.Cog.listener()
    async def on_ready(self):
        if self.channel_id:
            result = await self.ensure_warning_message()
            logger.info("[Honeypot] warning panel: %s", result)

    # ---------------- admin commands ----------------

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Server-side staff gate: ``default_permissions`` alone can be re-assigned in Discord."""
        perms = getattr(interaction.user, "guild_permissions", None)
        if interaction.guild is not None and has_staff_permissions(perms):
            return True
        await interaction.response.send_message(
            "⛔ Tento příkaz je jen pro moderátory.", ephemeral=True
        )
        return False

    honeypot = app_commands.Group(
        name="honeypot",
        description="Manage the anti-spam honeypot channel",
        default_permissions=discord.Permissions(manage_messages=True),
    )

    @honeypot.command(name="status", description="Honeypot channel status")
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
        embed.add_field(
            name="Prodleva mezi tresty",
            value=f"{ESCALATION_COOLDOWN_SECONDS:.0f} s",
        )

        # How many times the guard stopped the bot from posting into the trap. A non-zero
        # value is not a guard bug but a clue: either someone is trying to abuse the bot,
        # or some web configuration has the wrong channel ID set.
        blocked = blocked_counts().get(self.channel_id, 0)
        embed.add_field(
            name="Zastavených pokusů bota psát sem",
            value=str(blocked) + (" ✅" if blocked == 0 else " ⚠️ (viz logy)"),
            inline=False,
        )

        stats = await self._current_stats()
        if stats and stats.get("ok"):
            embed.add_field(
                name="Zachyceno celkem",
                value=f"{stats['users']} účtů / {stats['offenses']} zpráv",
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @honeypot.command(name="setup", description="Publish or update the warning embed")
    async def setup_cmd(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await self.ensure_warning_message()
        await interaction.followup.send(f"Varovný panel: {result}", ephemeral=True)

    @honeypot.command(name="check", description="How many honeypot strikes a user has")
    @app_commands.describe(user="User to check")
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

    @honeypot.command(name="reset", description="Reset a user's strike counter")
    @app_commands.describe(user="User whose counter to reset")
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

    @honeypot.command(name="list", description="Most recent catches")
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
