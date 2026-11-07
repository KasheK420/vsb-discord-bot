# bot/cogs/server_log_cog.py
#
# ServerLogCog (W5 — structured server logging).
#
# Sends structured embeds about server activity to the log channel:
#   * on_message_delete / on_message_edit  (who, where, before/after, link redaction)
#   * on_member_join / on_member_remove    (account age, member count)
#   * on_member_update                     (role changes, nickname)
#   * on_voice_state_update                (join / leave / move in voice)
#
# Everything is fault-tolerant (try/except, never takes the bot down), respects a
# light rate limit, ignores bots and uses tz-aware times. The channel comes from
# the config (`admin_log_channel_id`) or from the env `SERVER_LOG_CHANNEL_ID`
# (which takes precedence).
from __future__ import annotations

import logging
import os
import re
import time
from collections import deque
from datetime import UTC, datetime

import discord
from discord.ext import commands

from ..services.logging_service import LogCategory, LogLevel

logger = logging.getLogger(__name__)

# Link detection — for "redaction" (wrapping in a code block so no embeds/pings unfurl).
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_INVITE_RE = re.compile(r"(discord\.gg/\S+|discord(?:app)?\.com/invite/\S+)", re.IGNORECASE)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def redact_links(text: str | None) -> str:
    """Defuse links in the text — wrap them in `inline code` so Discord does not
    create embeds or clickable invites in the log channel. Returns safe text."""
    if not text:
        return ""
    text = _INVITE_RE.sub(lambda m: f"`{m.group(0)}`", text)
    text = _URL_RE.sub(lambda m: f"`{m.group(0)}`", text)
    return text


def truncate(text: str | None, limit: int = 1024) -> str:
    """Truncate text to the Discord embed field limit (with an ellipsis)."""
    if not text:
        return "—"
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


# Events that do not go to Discord are sent here — `bot_log_sink` carries them
# to `bot_logs` and the web (`/administrace/logy`) shows them. Without this, a
# disabled switch meant the event was lost entirely: the handler returned right
# at the start and never wrote anything to the database. Meanwhile the comment by
# the switches promised that "the full history is on the web" — which was not
# true without this.
_db_only_logger = logging.getLogger("bot.log.web_only")


def _log_db_only(kind: str, **fields) -> None:
    """Write a server event to the database only (not to Discord)."""
    try:
        parts = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
        _db_only_logger.info("[ServerLog] %s %s", kind, parts)
    except Exception:  # logging must not take down the event handler
        pass


def _env_flag(name: str, default: bool = True) -> bool:
    """Read a boolean switch from env (``1/0/true/false/yes/no``)."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "ano")


def account_age_days(created_at: datetime, now: datetime | None = None) -> int:
    """Account age in days (tz-aware). Pure helper function for logs/tests."""
    now = now or _utcnow()
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return max(0, (now - created_at).days)


def diff_roles(before: list[int], after: list[int]) -> tuple[list[int], list[int]]:
    """Return (added_role_ids, removed_role_ids) as a pure function."""
    bset, aset = set(before), set(after)
    added = sorted(aset - bset)
    removed = sorted(bset - aset)
    return added, removed


class ServerLogCog(commands.Cog):
    """Structured logging of server activity to the log channel."""

    # Simple rate limit so the log channel is not flooded (e.g. during mass edits).
    _MAX_PER_WINDOW = 25
    _WINDOW_SECONDS = 10

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        cfg = getattr(bot, "config", None)
        env_chan = os.getenv("SERVER_LOG_CHANNEL_ID", "").strip()
        chan_id = 0
        if env_chan:
            try:
                chan_id = int(env_chan)
            except ValueError:
                chan_id = 0
        if not chan_id:
            chan_id = int(getattr(cfg, "admin_log_channel_id", 0) or 0)
        self.log_channel_id = chan_id
        self._recent_sends: deque[float] = deque()

        # Configurable: what to log (env switches, on by default).
        # In 2026-08 the defaults were flipped for the two highest-volume
        # categories. Every deleted and edited post and every move between voice
        # channels flowed into Discord — hence 112 × HTTP 429 per week, i.e.
        # dropped embeds, including the ones that matter. Both are also
        # sensitive: the content of deleted messages ended up in a channel the
        # whole server can see.
        # The full history is on the web (`/administrace/logy`); anyone who wants
        # it in Discord too can set SERVER_LOG_MESSAGES=1 / SERVER_LOG_VOICE=1.
        self._log_messages = _env_flag("SERVER_LOG_MESSAGES", default=False)
        self._log_members = _env_flag("SERVER_LOG_MEMBERS")
        self._log_roles = _env_flag("SERVER_LOG_ROLES")
        self._log_voice = _env_flag("SERVER_LOG_VOICE", default=False)

    # --------------------------------------------------------------- helpers #
    def _rate_ok(self) -> bool:
        """Light sliding-window rate limit so we do not hammer the log channel."""
        now = time.monotonic()
        while self._recent_sends and (now - self._recent_sends[0]) > self._WINDOW_SECONDS:
            self._recent_sends.popleft()
        if len(self._recent_sends) >= self._MAX_PER_WINDOW:
            return False
        self._recent_sends.append(now)
        return True

    async def _resolve_channel(self) -> discord.abc.Messageable | None:
        if not self.log_channel_id:
            return None
        chan = self.bot.get_channel(self.log_channel_id)
        if chan is None:
            try:
                chan = await self.bot.fetch_channel(self.log_channel_id)
            except Exception:
                return None
        if isinstance(chan, (discord.TextChannel, discord.Thread)):
            return chan
        return None

    async def _send(self, embed: discord.Embed) -> None:
        """Send an embed to the log channel. Prefers EmbedLogger and its SERVER
        category (the "Server Events" thread + dedup + shared rate limit),
        otherwise a direct channel.send. Never raises."""
        try:
            if not self._rate_ok():
                logger.debug("[ServerLog] rate-limited, embed dropped")
                return
            logger_obj = getattr(self.bot, "embed_logger", None) or self.embed_logger
            if logger_obj is not None and hasattr(logger_obj, "_route"):
                # Route via the SERVER category into its thread (with dedup TTL),
                # not via _safe_send, which always posts to the root channel.
                await logger_obj._route(
                    LogCategory.SERVER,
                    embed,
                    dedup_title=embed.title or "",
                    dedup_fields=[(f.name, f.value) for f in embed.fields],
                )
                return
            if logger_obj is not None:
                # Older logger without _route — safe fallback.
                await logger_obj._safe_send(embed)
                return
            chan = await self._resolve_channel()
            if chan is not None:
                # allowed_mentions=none → the log never pings anyone (even outside the embed).
                await chan.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception as e:
            logger.debug(f"[ServerLog] send failed: {e}")

    @staticmethod
    def _base_embed(title: str, level: LogLevel) -> discord.Embed:
        color, emoji = level.value
        return discord.Embed(
            title=f"{emoji} {title}",
            color=color,
            timestamp=_utcnow(),
        )

    @staticmethod
    def _is_bot_author(obj) -> bool:
        author = getattr(obj, "author", None) or getattr(obj, "user", None)
        return bool(getattr(author, "bot", False))

    # ------------------------------------------------------------- messages #
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message) -> None:
        try:
            if message.guild is None or self._is_bot_author(message):
                return
            if not self._log_messages:
                _log_db_only(
                    "zprava-smazana",
                    autor=getattr(message.author, "id", None),
                    kanal=getattr(message.channel, "id", None),
                    obsah=truncate(message.content or "", 500),
                    priloh=len(message.attachments or []),
                )
                return
            # Skip empty deletions (embed only, no text and no attachments).
            if not message.content and not message.attachments:
                return
            embed = self._base_embed("Zpráva smazána", LogLevel.WARNING)
            embed.add_field(
                name="Autor", value=f"{message.author.mention} (`{message.author.id}`)", inline=True
            )
            embed.add_field(
                name="Kanál", value=getattr(message.channel, "mention", "—"), inline=True
            )
            embed.add_field(
                name="Obsah", value=truncate(redact_links(message.content)), inline=False
            )
            if message.attachments:
                names = ", ".join(a.filename for a in message.attachments[:5])
                embed.add_field(name="Přílohy", value=truncate(names, 256), inline=False)
            embed.set_footer(text="Server Log • message_delete")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_message_delete failed: {e}")

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        try:
            if after.guild is None or self._is_bot_author(after):
                return
            if not self._log_messages:
                if (before.content or "") != (after.content or ""):
                    _log_db_only(
                        "zprava-upravena",
                        autor=getattr(after.author, "id", None),
                        kanal=getattr(after.channel, "id", None),
                        pred=truncate(before.content or "", 300),
                        po=truncate(after.content or "", 300),
                    )
                return
            # Ignore fake edits (embed unfurl without a content change).
            if before.content == after.content:
                return
            embed = self._base_embed("Zpráva upravena", LogLevel.INFO)
            embed.add_field(
                name="Autor", value=f"{after.author.mention} (`{after.author.id}`)", inline=True
            )
            embed.add_field(name="Kanál", value=getattr(after.channel, "mention", "—"), inline=True)
            if getattr(after, "jump_url", None):
                embed.add_field(
                    name="Odkaz", value=f"[skok na zprávu]({after.jump_url})", inline=True
                )
            embed.add_field(name="Před", value=truncate(redact_links(before.content)), inline=False)
            embed.add_field(name="Po", value=truncate(redact_links(after.content)), inline=False)
            embed.set_footer(text="Server Log • message_edit")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_message_edit failed: {e}")

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        """Bulk deletion (purge / mod tool) — one summary embed, so the log
        channel is not flooded with individual ``on_message_delete`` events."""
        try:
            if not messages:
                return
            if not self._log_messages:
                first = messages[0]
                _log_db_only(
                    "hromadne-smazani",
                    kanal=getattr(getattr(first, "channel", None), "id", None),
                    pocet=len(messages),
                )
                return
            first = messages[0]
            if getattr(first, "guild", None) is None:
                return
            channel = getattr(first, "channel", None)
            # Only non-bot messages go into the preview, but show the full total count.
            human = [m for m in messages if not self._is_bot_author(m)]
            embed = self._base_embed("Hromadné smazání zpráv", LogLevel.WARNING)
            embed.add_field(name="Kanál", value=getattr(channel, "mention", "—"), inline=True)
            embed.add_field(name="Počet zpráv", value=str(len(messages)), inline=True)
            # Preview of the last few deleted messages (truncated).
            preview_lines = []
            for m in human[:10]:
                author = getattr(getattr(m, "author", None), "display_name", "?")
                content = redact_links(getattr(m, "content", "") or "")
                preview_lines.append(f"**{author}:** {content or '—'}")
            if preview_lines:
                embed.add_field(
                    name="Náhled",
                    value=truncate("\n".join(preview_lines), 1024),
                    inline=False,
                )
            embed.set_footer(text="Server Log • bulk_message_delete")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_bulk_message_delete failed: {e}")

    # -------------------------------------------------------------- members #
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        try:
            if not self._log_members or member.bot:
                return
            age = account_age_days(member.created_at)
            count = member.guild.member_count if member.guild else 0
            level = LogLevel.WARNING if age < 7 else LogLevel.SUCCESS
            embed = self._base_embed("Člen se připojil", level)
            embed.add_field(name="Uživatel", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Účet", value=f"{member.name}", inline=True)
            embed.add_field(
                name="Stáří účtu",
                value=f"{age} dní" + (" ⚠️ nový účet" if age < 7 else ""),
                inline=True,
            )
            embed.add_field(
                name="Vytvořen", value=f"<t:{int(member.created_at.timestamp())}:R>", inline=True
            )
            embed.add_field(name="Členů celkem", value=str(count), inline=True)
            embed.set_footer(text="Server Log • member_join")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_member_join failed: {e}")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        try:
            if not self._log_members or member.bot:
                return
            count = member.guild.member_count if member.guild else 0
            roles = [r.mention for r in getattr(member, "roles", []) if r.name != "@everyone"]
            embed = self._base_embed("Člen odešel", LogLevel.WARNING)
            embed.add_field(name="Uživatel", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Účet", value=f"{member.name}", inline=True)
            embed.add_field(name="Členů celkem", value=str(count), inline=True)
            if roles:
                embed.add_field(
                    name="Měl role", value=truncate(", ".join(roles), 1024), inline=False
                )
            embed.set_footer(text="Server Log • member_remove")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_member_remove failed: {e}")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        try:
            if after.bot or not (self._log_members or self._log_roles):
                return
            changes = False
            embed = self._base_embed("Člen upraven", LogLevel.INFO)
            embed.add_field(name="Uživatel", value=f"{after.mention} (`{after.id}`)", inline=False)

            # Nickname (part of "members")
            if self._log_members and before.nick != after.nick:
                changes = True
                embed.add_field(
                    name="Přezdívka",
                    value=f"`{before.nick or '—'}` → `{after.nick or '—'}`",
                    inline=False,
                )

            # Roles
            added, removed = (
                diff_roles([r.id for r in before.roles], [r.id for r in after.roles])
                if self._log_roles
                else ([], [])
            )
            if added:
                changes = True
                embed.add_field(
                    name="Přidané role",
                    value=truncate(", ".join(f"<@&{rid}>" for rid in added), 1024),
                    inline=False,
                )
            if removed:
                changes = True
                embed.add_field(
                    name="Odebrané role",
                    value=truncate(", ".join(f"<@&{rid}>" for rid in removed), 1024),
                    inline=False,
                )

            if not changes:
                return  # nothing interesting (e.g. status/activity) — not logged
            embed.set_footer(text="Server Log • member_update")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_member_update failed: {e}")

    # ---------------------------------------------------------------- voice #
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        try:
            if member.bot:
                return
            if not self._log_voice:
                _log_db_only(
                    "voice",
                    uzivatel=member.id,
                    z=getattr(getattr(before, "channel", None), "id", None),
                    do=getattr(getattr(after, "channel", None), "id", None),
                )
                return
            bchan = before.channel
            achan = after.channel
            if bchan == achan:
                return  # mute/deaf/stream toggle — not logged (noise)

            if bchan is None and achan is not None:
                title, level, detail = "Voice — připojení", LogLevel.SUCCESS, achan.mention
            elif bchan is not None and achan is None:
                title, level, detail = "Voice — odpojení", LogLevel.WARNING, bchan.mention
            else:
                title, level, detail = (
                    "Voice — přesun",
                    LogLevel.INFO,
                    f"{bchan.mention} → {achan.mention}",
                )

            embed = self._base_embed(title, level)
            embed.add_field(name="Uživatel", value=f"{member.mention} (`{member.id}`)", inline=True)
            embed.add_field(name="Kanál", value=detail, inline=True)
            embed.set_footer(text="Server Log • voice_state_update")
            await self._send(embed)
        except Exception as e:
            logger.debug(f"[ServerLog] on_voice_state_update failed: {e}")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ServerLogCog(bot))
