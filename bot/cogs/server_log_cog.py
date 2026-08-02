# bot/cogs/server_log_cog.py
#
# ServerLogCog (W5 — strukturované server logování).
#
# Posílá strukturované embedy do log kanálu o dění na serveru:
#   * on_message_delete / on_message_edit  (kdo, kde, before/after, redakce odkazů)
#   * on_member_join / on_member_remove    (stáří účtu, počet členů)
#   * on_member_update                     (změny rolí, nickname)
#   * on_voice_state_update                (join / leave / move ve voice)
#
# Vše je tolerantní (try/except, neshazuje bota), respektuje lehký rate-limit,
# ignoruje boty a používá tz-aware časy. Kanál se bere z konfigurace
# (`admin_log_channel_id`) nebo z env `SERVER_LOG_CHANNEL_ID` (má přednost).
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

# Detekce odkazů — pro "redakci" (zalomení do code-blocku, ať se needění embedy/pingy).
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_INVITE_RE = re.compile(r"(discord\.gg/\S+|discord(?:app)?\.com/invite/\S+)", re.IGNORECASE)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def redact_links(text: str | None) -> str:
    """Zneškodní odkazy v textu — obalí je do `inline code`, aby Discord
    nedělal embedy ani klikací pozvánky v log kanálu. Vrací bezpečný text."""
    if not text:
        return ""
    text = _INVITE_RE.sub(lambda m: f"`{m.group(0)}`", text)
    text = _URL_RE.sub(lambda m: f"`{m.group(0)}`", text)
    return text


def truncate(text: str | None, limit: int = 1024) -> str:
    """Ořízne text na Discord limit pole embedu (s elipsou)."""
    if not text:
        return "—"
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


# Události, které nejdou do Discordu, se posílají sem — `bot_log_sink` je
# odveze do `bot_logs` a web (`/administrace/logy`) je ukáže. Bez tohohle by
# vypnutý přepínač znamenal, že se událost ztratí úplně: handler se ukončil
# hned na začátku a do databáze nikdy nic nezapsal. Komentář u přepínačů přitom
# sliboval, že „historie je celá na webu" — což bez tohohle nebyla pravda.
_db_only_logger = logging.getLogger("bot.log.web_only")


def _log_db_only(kind: str, **fields) -> None:
    """Zapíše serverovou událost jen do databáze (ne do Discordu)."""
    try:
        parts = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
        _db_only_logger.info("[ServerLog] %s %s", kind, parts)
    except Exception:  # logování nesmí shodit handler události
        pass


def _env_flag(name: str, default: bool = True) -> bool:
    """Přečte boolean přepínač z env (``1/0/true/false/yes/no``)."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "ano")


def account_age_days(created_at: datetime, now: datetime | None = None) -> int:
    """Stáří účtu ve dnech (tz-aware). Pomocná čistá funkce pro logy/testy."""
    now = now or _utcnow()
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return max(0, (now - created_at).days)


def diff_roles(before: list[int], after: list[int]) -> tuple[list[int], list[int]]:
    """Vrátí (přidané_role_ids, odebrané_role_ids) jako čistá funkce."""
    bset, aset = set(before), set(after)
    added = sorted(aset - bset)
    removed = sorted(bset - aset)
    return added, removed


class ServerLogCog(commands.Cog):
    """Strukturované logování serverového dění do log kanálu."""

    # Jednoduchý rate-limit, ať se log kanál nezahltí (např. při hromadných editacích).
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

        # Konfigurovatelné: co všechno logovat (env přepínače, výchozí zapnuto).
        # Výchozí hodnoty se 2026-08 obrátily u dvou nejobjemnějších kategorií.
        # Do Discordu tekl každý smazaný a upravený příspěvek a každý přesun
        # mezi voice kanály — odtud 112 × HTTP 429 za týden, tedy zahozené
        # embedy včetně těch, na kterých záleží. Obojí je navíc citlivé: obsah
        # smazaných zpráv končil v kanálu, kam vidí celý server.
        # Historie je celá na webu (`/administrace/logy`); kdo ji chce i
        # v Discordu, zapne si SERVER_LOG_MESSAGES=1 / SERVER_LOG_VOICE=1.
        self._log_messages = _env_flag("SERVER_LOG_MESSAGES", default=False)
        self._log_members = _env_flag("SERVER_LOG_MEMBERS")
        self._log_roles = _env_flag("SERVER_LOG_ROLES")
        self._log_voice = _env_flag("SERVER_LOG_VOICE", default=False)

    # --------------------------------------------------------------- helpers #
    def _rate_ok(self) -> bool:
        """Lehký posuvný rate-limit, ať nehammerujeme log kanál."""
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
        """Pošle embed do log kanálu. Preferuje EmbedLogger a jeho kategorii
        SERVER (vlákno „Server Events" + dedup + sdílený rate-limit), jinak
        přímý channel.send. Nikdy nevyhazuje."""
        try:
            if not self._rate_ok():
                logger.debug("[ServerLog] rate-limited, embed dropped")
                return
            logger_obj = getattr(self.bot, "embed_logger", None) or self.embed_logger
            if logger_obj is not None and hasattr(logger_obj, "_route"):
                # Routuj přes kategorii SERVER do jejího vlákna (s dedup TTL),
                # ne přes _safe_send, který posílá vždy do root kanálu.
                await logger_obj._route(
                    LogCategory.SERVER,
                    embed,
                    dedup_title=embed.title or "",
                    dedup_fields=[(f.name, f.value) for f in embed.fields],
                )
                return
            if logger_obj is not None:
                # Starší logger bez _route — bezpečný fallback.
                await logger_obj._safe_send(embed)
                return
            chan = await self._resolve_channel()
            if chan is not None:
                # allowed_mentions=none → log nikdy nikoho nepingne (i mimo embed).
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
            # Prázdné smazání (jen embed/příloha, žádný text a žádné přílohy) přeskoč.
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
            # Ignoruj falešné edity (embed unfurl bez změny obsahu).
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
        """Hromadné smazání (purge / mod nástroj) — jeden souhrnný embed,
        ať se log kanál nezahltí jednotlivými ``on_message_delete``."""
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
            # Spočítej jen ne-botí zprávy do náhledu, ale celkový počet ukaž celý.
            human = [m for m in messages if not self._is_bot_author(m)]
            embed = self._base_embed("Hromadné smazání zpráv", LogLevel.WARNING)
            embed.add_field(name="Kanál", value=getattr(channel, "mention", "—"), inline=True)
            embed.add_field(name="Počet zpráv", value=str(len(messages)), inline=True)
            # Náhled posledních pár smazaných zpráv (ořezaný).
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

            # Nickname (součást "members")
            if self._log_members and before.nick != after.nick:
                changes = True
                embed.add_field(
                    name="Přezdívka",
                    value=f"`{before.nick or '—'}` → `{after.nick or '—'}`",
                    inline=False,
                )

            # Role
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
                return  # nic zajímavého (např. status/aktivita) — nelogujeme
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
                return  # mute/deaf/stream toggle — nelogujeme (šum)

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
