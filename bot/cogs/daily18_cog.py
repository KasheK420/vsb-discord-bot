"""Safely selected, atomically recorded daily posts to 18+ channels."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from pathlib import PurePosixPath
from random import Random
from typing import Any
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.daily18_queries import Daily18Queries
from bot.services.daily18_service import Daily18Service
from bot.services.logging_service import LogLevel
from bot.utils.daily18_components import RATING_FIELD_NAME, Daily18RatingView, replace_rating_field
from bot.utils.daily18_facts import DailyFact, formatuj_fakt
from bot.utils.daily18_logic import ma_se_poslat
from bot.utils.daily18_rating import (
    LEARNABLE_TAGS,
    LEARNING_PRIOR,
    MIN_TAG_DISTINCT_VOTERS,
    QUERY_MULTIPLIER_MAX,
    QUERY_MULTIPLIER_MIN,
    QUERY_SIGNAL_SCALE,
    TAG_AFFINITY_SCALE,
    LearningProfile,
    VoteSummary,
    format_vote_summary,
    je_hlas_zpusobily,
)
from bot.utils.daily18_redgifs import (
    REDGIFS_POLICIES,
    RedgifsMedia,
    SelectionDiagnostics,
    canonical_redgifs_page_url,
)
from bot.utils.daily18_submissions import (
    QueueSource,
    SubmissionCreateStatus,
    SubmissionRecord,
    choose_scheduled_source,
    parse_submission_url,
    validate_note,
)

logger = logging.getLogger(__name__)


def format_diagnostics(diagnostics: SelectionDiagnostics | None) -> str:
    """Return a compact, stable summary of selector rejections for admins."""
    if diagnostics is None:
        return "bez diagnostiky"
    if not diagnostics.rejected:
        return "bez zamítnutých kandidátů"
    reasons = sorted(diagnostics.rejected.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{reason}={count}" for reason, count in reasons)


def _escape_markdown_label(value: str) -> str:
    """Keep an external creator name inside one Discord Markdown link label."""
    return "".join(
        f"\\{character}" if character in _MARKDOWN_LABEL_CHARS else character for character in value
    )


def _redgifs_creator_value(media: RedgifsMedia) -> str | None:
    """Build one bounded creator link from canonical metadata, or omit it safely."""
    if (
        type(media.id) is not str
        or type(media.page_url) is not str
        or type(media.author) is not str
        or not media.author
    ):
        return None
    page_url = canonical_redgifs_page_url(media.id)
    if page_url is None or media.page_url != page_url:
        return None
    author = _escape_markdown_label(media.author)
    creator = f"[{author}]({page_url}) ✅"
    return creator if len(creator) <= DISCORD_FIELD_VALUE_LIMIT else None


def _preview_redgifs_metadata(media: RedgifsMedia) -> tuple[str, str, str] | None:
    """Return complete safe metadata or fail closed before building an explicit preview."""
    page_url = canonical_redgifs_page_url(media.id)
    if page_url is None or media.page_url != page_url:
        return None
    tags = ", ".join(media.tags)
    creator = _redgifs_creator_value(media)
    if not tags or creator is None or len(tags) > DISCORD_FIELD_VALUE_LIMIT:
        return None
    return tags, creator, page_url


def _env_int(jmeno: str, vychozi: int) -> int:
    try:
        return int(os.getenv(jmeno, "") or vychozi)
    except ValueError:
        logger.warning("[Daily18] %s není číslo, beru %s", jmeno, vychozi)
        return vychozi


def _prague_tz() -> tzinfo:
    """Europe/Prague from tzdata; without tzdata (e.g. bare Windows) falls back to UTC."""
    try:
        return ZoneInfo("Europe/Prague")
    except ZoneInfoNotFoundError:
        logger.warning("[Daily18] časová zóna Europe/Prague chybí, plánuji v UTC")
        return UTC


#: ``HODINA`` is always compared in Prague time, not in the container's time zone.
PLANOVACI_TZ = _prague_tz()


def _ted_praha() -> datetime:
    return datetime.now(PLANOVACI_TZ)


HODINA = _env_int("DAILY18_HOUR", 8)
TARGET_GUILD_ID = _env_int("DISCORD_GUILD_ID", 631124326522945546)
KONTROLA_MINUT = 15
CRITICAL_LOG_TIMEOUT_S = 5.0
RATING_COOLDOWN_S = 2.0
RATING_COOLDOWN_CACHE_TTL_S = 60.0
RATING_EDIT_COALESCE_S = 0.05
DISCORD_FIELD_VALUE_LIMIT = 1024
_MARKDOWN_LABEL_CHARS = frozenset("\\`*_~[]()<>#+-!|")
_DISCORD_ATTACHMENT_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
_DAILY18_ATTACHMENT_TYPES = {".gif": "image/gif", ".jpg": "image/jpeg"}


def _daily18_attachment_filename(attachment: object) -> str | None:
    """Return only an existing Daily18 image attachment filename, or fail closed."""
    filename = getattr(attachment, "filename", None)
    content_type = getattr(attachment, "content_type", None)
    if (
        type(filename) is not str
        or type(content_type) is not str
        or not filename
        or filename != filename.strip()
        or any(character in filename for character in "/\\?#")
    ):
        return None
    suffix = next(
        (suffix for suffix in _DAILY18_ATTACHMENT_TYPES if filename.endswith(suffix)), None
    )
    if suffix is None or content_type.casefold() != _DAILY18_ATTACHMENT_TYPES[suffix]:
        return None
    return filename


def _has_daily18_gif_attachment(attachments: Iterable[object]) -> bool:
    for attachment in attachments:
        filename = getattr(attachment, "filename", None)
        content_type = getattr(attachment, "content_type", None)
        if (
            isinstance(filename, str)
            and PurePosixPath(filename).suffix.casefold() == ".gif"
            and content_type == "image/gif"
        ):
            return True
    return False


def _payload_has_daily18_gif(payload: Mapping[str, object]) -> bool:
    file = payload.get("file")
    filename = getattr(file, "filename", None)
    return isinstance(filename, str) and PurePosixPath(filename).suffix.casefold() == ".gif"


def _discord_attachment_path(url: object) -> tuple[str, str, str] | None:
    """Normalize one trusted Discord attachment URL without trusting its signature query."""
    if type(url) is not str:
        return None
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        if (
            parsed.scheme.casefold() != "https"
            or hostname is None
            or parsed.netloc.casefold() != hostname.casefold()
            or hostname.casefold() not in _DISCORD_ATTACHMENT_HOSTS
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            return None
    except ValueError:
        return None
    parts = tuple(unquote(part) for part in parsed.path.split("/"))
    if (
        len(parts) != 5
        or parts[0]
        or parts[1] != "attachments"
        or not all(parts[2:])
        or any("/" in part or "\\" in part for part in parts[2:])
    ):
        return None
    return parts[2], parts[3], parts[4]


def _has_hidden_daily18_gif_embed(embeds: Iterable[object]) -> bool:
    """Recognize one GIF attachment that Discord exposes only through its embed."""
    matches = 0
    for embed in embeds:
        image = getattr(embed, "image", None)
        content_type = getattr(image, "content_type", None)
        path = _discord_attachment_path(getattr(image, "url", None))
        if (
            type(content_type) is str
            and content_type.casefold() == "image/gif"
            and path is not None
            and PurePosixPath(path[2]).suffix.casefold() == ".gif"
        ):
            matches += 1
    return matches == 1


def _rating_attachment_filename(image_url: object, attachments: Sequence[object]) -> str | None:
    """Find exactly one trusted existing Daily18 attachment backing an embed image."""
    if type(image_url) is not str:
        return None
    try:
        parsed = urlsplit(image_url)
    except ValueError:
        return None
    if parsed.scheme.casefold() == "attachment":
        if parsed.path or parsed.query or parsed.fragment or not parsed.netloc:
            return None
        image_filename = unquote(parsed.netloc)
        image_path = None
    else:
        image_filename = None
        image_path = _discord_attachment_path(image_url)
        if image_path is None:
            return None

    matches: list[str] = []
    for attachment in attachments:
        filename = _daily18_attachment_filename(attachment)
        attachment_id = getattr(attachment, "id", None)
        if filename is None or type(attachment_id) is not int or attachment_id < 0:
            continue
        if image_filename is not None:
            if filename == image_filename:
                matches.append(filename)
            continue
        for candidate_url in (
            getattr(attachment, "url", None),
            getattr(attachment, "proxy_url", None),
        ):
            attachment_path = _discord_attachment_path(candidate_url)
            if (
                attachment_path is not None
                and attachment_path[1] == str(attachment_id)
                and attachment_path[2] == filename
                and attachment_path == image_path
            ):
                matches.append(filename)
                break
    return matches[0] if len(matches) == 1 else None


class Krmivo:
    def __init__(self, klic: str, kanal_id: int, druh: str, nadpis: str):
        self.klic = klic
        self.kanal_id = kanal_id
        self.druh = druh
        self.nadpis = nadpis


#: Active rooms. "kluk" and "sranda" were removed - their historical rows stay
#: in the DB (CHECK constraints still allow them), but nothing is sent to them
#: and they are not offered anywhere.
AKTIVNI_FEEDY = ("holka", "anime")


def _krmiva() -> list[Krmivo]:
    return [
        Krmivo(
            "holka",
            _env_int("DAILY18_CHANNEL_GIRL", 840382046983159808),
            "redgifs",
            "💃 Holka dne",
        ),
        Krmivo(
            "anime",
            _env_int("DAILY18_CHANNEL_ANIME", 878010659424583711),
            "anime",
            "🐱 Kočkoholka dne",
        ),
    ]


def _feed_choices() -> list[app_commands.Choice[str]]:
    """Room choices for slash commands; the names are the Czech room names."""
    return [
        app_commands.Choice(name="Holka dne", value="holka"),
        app_commands.Choice(name="Kočkoholka dne", value="anime"),
    ]


@dataclass
class PreparedDailyPost:
    media_key: str | None
    fact: DailyFact | None
    diagnostics: SelectionDiagnostics | None
    anime: dict | None = None
    redgifs: RedgifsMedia | None = None
    submission_attachment: bytes | None = None
    submission_attachment_filename: str | None = None


@dataclass
class _SendCommitState:
    started: bool = False
    message_id: int | None = None
    critical_error: BaseException | None = None
    used_submission: SubmissionRecord | None = None


@dataclass
class _RatingLockEntry:
    lock: asyncio.Lock
    references: int = 0


class Daily18Cog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.service = Daily18Service()
        self._feed_locks = {key: asyncio.Lock() for key in AKTIVNI_FEEDY}
        self._global_post_lock = asyncio.Lock()
        self._commit_blocked: set[str] = set()
        self._last_diagnostics: dict[str, SelectionDiagnostics] = {}
        self._rng = Random()
        self._inflight_posts: set[asyncio.Task] = set()
        self._rating_view = Daily18RatingView(self._handle_rating_vote)
        self._accepting_rating_votes = True
        self._inflight_rating_votes: set[asyncio.Task] = set()
        self._rating_locks: dict[int, _RatingLockEntry] = {}
        self._rating_cooldowns: dict[tuple[int, int], float] = {}
        self._rating_next_cooldown_prune = 0.0
        self._rating_dirty: dict[int, tuple[discord.Message, VoteSummary]] = {}
        self._rating_pending_edits: dict[int, asyncio.Task[None]] = {}
        self._rating_clock = time.monotonic
        self._rating_now = lambda: datetime.now(UTC)
        self._last_retention_cleanup: date | None = None
        self._learning_failure_logged: set[tuple[int, str]] = set()

    async def cog_load(self) -> None:
        await Daily18Queries.ensure_schema(database_service.pool)
        self._accepting_rating_votes = True
        self.bot.add_view(self._rating_view)
        if not self.smycka.is_running():
            self.smycka.start()
        if not self.submission_cleanup_loop.is_running():
            self.submission_cleanup_loop.start()

    async def cog_unload(self) -> None:
        self._rating_view.stop()
        self._accepting_rating_votes = False
        loop_task = self.smycka.get_task()
        self.smycka.cancel()
        if loop_task is not None and loop_task is not asyncio.current_task():
            await asyncio.gather(loop_task, return_exceptions=True)
        cleanup_task = self.submission_cleanup_loop.get_task()
        self.submission_cleanup_loop.cancel()
        if cleanup_task is not None and cleanup_task is not asyncio.current_task():
            await asyncio.gather(cleanup_task, return_exceptions=True)
        while self._inflight_posts:
            await asyncio.gather(*tuple(self._inflight_posts), return_exceptions=True)
        while self._inflight_rating_votes:
            current = asyncio.current_task()
            inflight = tuple(task for task in self._inflight_rating_votes if task is not current)
            if not inflight:
                break
            await asyncio.gather(*inflight, return_exceptions=True)
        while self._rating_pending_edits:
            await asyncio.gather(
                *tuple(self._rating_pending_edits.values()), return_exceptions=True
            )
        self._rating_dirty.clear()
        self._rating_locks.clear()
        self._rating_cooldowns.clear()
        self._rating_next_cooldown_prune = 0.0
        await self.service.close()

    async def _overeny_kanal(self, kanal_id: int) -> discord.TextChannel | None:
        """Return only a currently available text channel marked 18+."""
        kanal = self.bot.get_channel(kanal_id)
        if kanal is None:
            try:
                kanal = await self.bot.fetch_channel(kanal_id)
            except discord.HTTPException as error:
                logger.warning("[Daily18] kanál %s nedostupný: %s", kanal_id, error)
                return None
        if not isinstance(kanal, discord.TextChannel):
            logger.warning("[Daily18] kanál %s není textový", kanal_id)
            return None
        if not kanal.is_nsfw():
            logger.error(
                "[Daily18] ODMÍTNUTO: kanál #%s (%s) není označený jako 18+.",
                kanal.name,
                kanal_id,
            )
            return None
        return kanal

    async def _interaction_target(
        self,
        interaction: Interaction,
        krmivo: Krmivo,
        *,
        require_member: bool = False,
        require_admin: bool = False,
    ) -> discord.TextChannel | None:
        """Recheck mutable interaction scope after every external await boundary."""
        if (
            interaction.guild_id is None
            or int(interaction.guild_id) != TARGET_GUILD_ID
            or interaction.channel_id != krmivo.kanal_id
        ):
            return None
        if require_member and not isinstance(interaction.user, discord.Member):
            return None
        if require_admin and not bool(getattr(interaction.permissions, "manage_guild", False)):
            return None
        kanal = await self._overeny_kanal(krmivo.kanal_id)
        if kanal is None:
            return None
        if int(kanal.guild.id) != TARGET_GUILD_ID:
            return None
        if require_admin and self._cached_target_admin(interaction, krmivo) is None:
            return None
        return kanal

    def _cached_target_admin(
        self,
        interaction: Interaction,
        krmivo: Krmivo,
        *,
        require_channel: bool = True,
    ) -> discord.TextChannel | None:
        """Resolve current target-guild membership and permissions without trusting invoker scope."""
        try:
            if interaction.guild_id is None or int(interaction.guild_id) != TARGET_GUILD_ID:
                return None
            if not bool(getattr(interaction.permissions, "manage_guild", False)):
                return None
            kanal = self.bot.get_channel(krmivo.kanal_id)
            if not isinstance(kanal, discord.TextChannel) or int(kanal.guild.id) != TARGET_GUILD_ID:
                return None
            if require_channel and (
                interaction.channel_id != krmivo.kanal_id or not kanal.is_nsfw()
            ):
                return None
            member = kanal.guild.get_member(int(interaction.user.id))
            if member is None or int(member.id) != int(interaction.user.id):
                return None
            if not bool(getattr(member.guild_permissions, "manage_guild", False)):
                return None
            return kanal
        except (AttributeError, TypeError, ValueError):
            return None

    def _cached_algorithm_target(
        self, interaction: Interaction, krmivo: Krmivo
    ) -> discord.TextChannel | None:
        """Fail closed on the current cached member/channel state without network I/O."""
        try:
            if interaction.guild_id is None or interaction.channel_id != krmivo.kanal_id:
                return None
            kanal = self.bot.get_channel(krmivo.kanal_id)
            if not isinstance(kanal, discord.TextChannel) or not kanal.is_nsfw():
                return None
            if int(kanal.guild.id) != int(interaction.guild_id):
                return None
            member = kanal.guild.get_member(int(interaction.user.id))
            if member is None or int(member.id) != int(interaction.user.id):
                return None
            return kanal if bool(getattr(member.guild_permissions, "manage_guild", False)) else None
        except (AttributeError, TypeError, ValueError):
            return None

    async def _priprav(
        self,
        krmivo: Krmivo,
        media_seen: set[str],
        fact_seen: set[str],
        *,
        profile: LearningProfile | None = None,
    ) -> PreparedDailyPost | None:
        """Select media and a fact without a DB write and without calling Discord."""
        if krmivo.druh == "anime":
            anime = await self.service.anime_obrazek(media_seen, profile=profile, rng=self._rng)
            if anime is None:
                return None
            fact = await self.service.fakt(fact_seen, self._rng)
            return PreparedDailyPost(
                media_key=str(anime["klic"]),
                fact=fact,
                diagnostics=None,
                anime=anime,
            )

        if krmivo.druh == "redgifs":
            policy = REDGIFS_POLICIES[krmivo.klic]
            media, diagnostics = await self.service.redgifs_video(
                policy=policy,
                global_seen=media_seen,
                rng=self._rng,
                profile=profile,
            )
            if media is None:
                return PreparedDailyPost(
                    media_key=None,
                    fact=None,
                    diagnostics=diagnostics,
                )
            fact = await self.service.fakt(fact_seen, self._rng)
            return PreparedDailyPost(
                media_key=media.key,
                fact=fact,
                diagnostics=diagnostics,
                redgifs=media,
            )

        raise ValueError(f"neznámý druh krmiva {krmivo.druh!r}")

    async def _learning_profile(
        self, conn: Any, krmivo: Krmivo, guild_id: int
    ) -> LearningProfile | None:
        """Read bounded adaptation immediately before selection, failing back to base policy."""
        if krmivo.klic not in LEARNABLE_TAGS:
            return None
        try:
            profile = await Daily18Queries.nacti_learning_profile(
                conn, guild_id, krmivo.klic, datetime.now(UTC)
            )
        except Exception as error:
            key = (guild_id, krmivo.klic)
            if key not in self._learning_failure_logged:
                self._learning_failure_logged.add(key)
                logger.error(
                    "[Daily18] learning profile guild=%s feed=%s selhal: %s",
                    guild_id,
                    krmivo.klic,
                    error,
                )
            return LearningProfile.neutral(krmivo.klic, frozen=True, fallback_reason="database")
        if not isinstance(profile, LearningProfile):
            return LearningProfile.neutral(krmivo.klic, frozen=True, fallback_reason="invalid")
        self._learning_failure_logged.discard((guild_id, krmivo.klic))
        return profile

    async def _priprav_navrh(
        self,
        navrh: SubmissionRecord,
        media_seen: set[str],
        fact_seen: set[str],
        max_output_bytes: int,
    ) -> PreparedDailyPost | None:
        """Revalidate one approved queue item without consuming it."""
        overeni = await self.service.over_navrh(
            navrh.source,
            global_seen=media_seen,
            max_output_bytes=max_output_bytes,
        )
        if overeni.validated is None:
            return None
        validni = overeni.validated
        if validni.attachment is None or not validni.attachment_filename:
            return None
        fact = await self.service.fakt(fact_seen, self._rng)
        return PreparedDailyPost(
            media_key=validni.media_key,
            fact=fact,
            diagnostics=None,
            anime=validni.anime,
            redgifs=validni.redgifs,
            submission_attachment=validni.attachment,
            submission_attachment_filename=validni.attachment_filename,
        )

    async def _dalsi_platny_navrh(
        self,
        conn: Any,
        krmivo: Krmivo,
        guild_id: int,
        media_seen: set[str],
        fact_seen: set[str],
        max_output_bytes: int,
    ) -> tuple[PreparedDailyPost | None, SubmissionRecord | None]:
        """Skip stale queue records under the post lock; only success consumes at commit."""
        excluded: list[int] = []
        for _ in range(10):
            navrh = await Daily18Queries.dalsi_schvaleny(
                conn,
                guild_id=guild_id,
                feed=krmivo.klic,
                exclude_ids=excluded,
            )
            if navrh is None:
                return None, None
            prepared = await self._priprav_navrh(
                navrh,
                media_seen,
                fact_seen,
                max_output_bytes,
            )
            if prepared is not None:
                return prepared, navrh
            excluded.append(navrh.id)
            await Daily18Queries.systemove_odmitni(
                conn,
                guild_id=navrh.guild_id,
                submission_id=navrh.id,
                reason="revalidation_failed",
            )
        return None, None

    async def _ozdob(
        self,
        prepared: PreparedDailyPost,
        krmivo: Krmivo,
        poradi: int,
        max_output_bytes: int,
    ) -> dict:
        """Build the payload without a DB write and without sending to Discord."""
        cislo = f" #{poradi}" if poradi else ""

        if prepared.submission_attachment is not None:
            filename = prepared.submission_attachment_filename
            if not filename:
                raise ValueError("validovany navrh nema jmeno prilohy")
            if prepared.anime is not None:
                anime = prepared.anime
                embed = discord.Embed(
                    title=f"{krmivo.nadpis}{cislo}", color=discord.Color.magenta()
                )
                embed.add_field(
                    name="Zdroj",
                    value=f"[{anime['zdroj']} #{anime['id']}]({anime['odkaz']})",
                )
                embed.set_footer(text="Moderovany denni prispevek • /daily18")
            elif prepared.redgifs is not None:
                media = prepared.redgifs
                embed = discord.Embed(
                    title=f"{krmivo.nadpis}{cislo}",
                    url=media.page_url,
                    color=discord.Color.dark_red(),
                )
                embed.add_field(name="Kategorie", value=media.query, inline=True)
                creator = _redgifs_creator_value(media)
                if creator is not None:
                    embed.add_field(name="Tvůrce", value=creator, inline=True)
                embed.set_footer(text="RedGifs • overeny tvurce • /daily18")
            else:
                raise ValueError("validovany navrh nema medium")
            if prepared.fact is not None:
                embed.add_field(
                    name="💡 Věděli jste?", value=formatuj_fakt(prepared.fact), inline=False
                )
            if PurePosixPath(filename).suffix.casefold() != ".gif":
                embed.add_field(
                    name=RATING_FIELD_NAME,
                    value=format_vote_summary(VoteSummary(0, 0)),
                    inline=False,
                )
            embed.set_image(url=f"attachment://{filename}")
            return {
                "embed": embed,
                "file": discord.File(io.BytesIO(prepared.submission_attachment), filename=filename),
            }

        if prepared.anime is not None:
            anime = prepared.anime
            embed = discord.Embed(title=f"{krmivo.nadpis}{cislo}", color=discord.Color.magenta())
            embed.set_image(url=str(anime["soubor"]))
            embed.add_field(
                name="Zdroj",
                value=f"[{anime['zdroj']} #{anime['id']}]({anime['odkaz']})",
            )
            if prepared.fact is not None:
                embed.add_field(
                    name="💡 Věděli jste?",
                    value=formatuj_fakt(prepared.fact),
                    inline=False,
                )
            embed.add_field(
                name=RATING_FIELD_NAME,
                value=format_vote_summary(VoteSummary(0, 0)),
                inline=False,
            )
            embed.set_footer(text="Automatický denní příspěvek • /daily18")
            return {"embed": embed}

        media = prepared.redgifs  # type: ignore[assignment]
        if media is None:
            raise ValueError("prepared post nemá anime ani RedGIFs médium")
        embed = discord.Embed(
            title=f"{krmivo.nadpis}{cislo}",
            url=media.page_url,
            color=discord.Color.dark_red(),
        )
        embed.add_field(name="Kategorie", value=media.query, inline=True)
        creator = _redgifs_creator_value(media)
        if creator is not None:
            embed.add_field(name="Tvůrce", value=creator, inline=True)
        if prepared.fact is not None:
            embed.add_field(
                name="💡 Věděli jste?",
                value=formatuj_fakt(prepared.fact),
                inline=False,
            )
        embed.set_footer(text="RedGifs • ověřený tvůrce • /daily18")

        payload: dict = {"embed": embed}
        mp4 = await self.service.stahni_redgifs(media.video, max_bytes=64 * 1024 * 1024)
        gif = (
            await self.service.video_na_gif(mp4, max_output_bytes=max_output_bytes) if mp4 else None
        )
        if gif:
            filename = f"{krmivo.klic}.gif"
            embed.set_image(url=f"attachment://{filename}")
            payload["file"] = discord.File(io.BytesIO(gif), filename=filename)
        else:
            embed.set_image(url=media.poster)
            embed.description = f"▶️ **[Přehrát video]({media.page_url})**"
            embed.add_field(
                name=RATING_FIELD_NAME,
                value=format_vote_summary(VoteSummary(0, 0)),
                inline=False,
            )
        return payload

    async def _kriticky_commit_log(
        self,
        krmivo: Krmivo,
        message_id: int | None,
        error: BaseException,
    ) -> None:
        logger.critical(
            "[Daily18] neurčitý výsledek send/commit feedu %s, message %s: %s",
            krmivo.klic,
            message_id if message_id is not None else "unknown",
            error,
        )
        if self.embed_logger is None:
            return
        try:
            await asyncio.wait_for(
                self.embed_logger.log_custom(
                    service="Daily 18+",
                    title="Kritické selhání commitu po odeslání",
                    description=(
                        f"Feed `{krmivo.klic}`, Discord message ID "
                        f"`{message_id if message_id is not None else 'neurčené'}`. "
                        "Další odesílání feedu je zablokováno. "
                        f"Chyba: `{error}`"
                    ),
                    level=LogLevel.CRITICAL,
                ),
                timeout=CRITICAL_LOG_TIMEOUT_S,
            )
        except TimeoutError:
            logger.error(
                "[Daily18] kritický mod-log feedu %s překročil timeout",
                krmivo.klic,
            )
        except Exception as log_error:
            logger.error("[Daily18] kritický mod-log selhal: %s", log_error)

    def _zablokuj_po_neurcitem_vysledku(
        self,
        krmivo: Krmivo,
        message_id: int | None,
        error: BaseException,
        state: _SendCommitState,
    ) -> str:
        self._commit_blocked.add(krmivo.klic)
        state.critical_error = error
        return "odeslání nebo DB commit má neurčitý výsledek; feed je zablokovaný"

    async def _send_a_commit(
        self,
        *,
        conn: Any,
        kanal: discord.TextChannel,
        payload: dict,
        krmivo: Krmivo,
        prepared: PreparedDailyPost,
        poradi: int,
        rucne: bool,
        navrh: SubmissionRecord | None,
        state: _SendCommitState,
    ) -> str:
        if prepared.media_key is None:
            raise ValueError("prepared post nemá media key")
        state.started = True
        try:
            message = await kanal.send(**payload)
        except discord.HTTPException as error:
            logger.warning("[Daily18] odeslání %s selhalo: %s", krmivo.klic, error)
            return f"odeslání selhalo: {error}"
        except asyncio.CancelledError as error:
            self._zablokuj_po_neurcitem_vysledku(krmivo, None, error, state)
            raise
        except Exception as error:
            return self._zablokuj_po_neurcitem_vysledku(krmivo, None, error, state)
        finally:
            send_view = payload.get("view")
            if isinstance(send_view, discord.ui.View):
                send_view.stop()

        state.message_id = int(message.id)
        query = prepared.redgifs.query if prepared.redgifs is not None and navrh is None else None
        if prepared.redgifs is not None:
            tags = prepared.redgifs.tags
        elif prepared.anime is not None:
            tags = tuple(
                sorted(
                    {
                        tag.strip().casefold()
                        for tag in str(prepared.anime.get("tagy", "")).split()
                        if tag.strip()
                    }
                )
            )
        else:
            tags = ()
        try:
            await Daily18Queries.zapis_uspesny_post(
                conn,
                feed=krmivo.klic,
                den=_ted_praha().date(),
                automaticky=not rucne,
                poradi=poradi,
                media_key=prepared.media_key,
                fact_key=(prepared.fact.key if prepared.fact else None),
                message_id=state.message_id,
                guild_id=int(kanal.guild.id),
                channel_id=int(kanal.id),
                source_kind=(
                    QueueSource.QUEUE.value if navrh is not None else QueueSource.AUTO.value
                ),
                query=query,
                tags=tags,
                submitter_id=(navrh.submitter_id if navrh is not None else None),
                submission_id=(navrh.id if navrh is not None else None),
            )
        except asyncio.CancelledError as error:
            self._zablokuj_po_neurcitem_vysledku(krmivo, state.message_id, error, state)
            raise
        except Exception as error:
            self._zablokuj_po_neurcitem_vysledku(krmivo, state.message_id, error, state)
            return "odesláno, ale DB commit selhal; feed je zablokovaný"
        state.used_submission = navrh
        return "odesláno"

    async def _notify_submission_used(self, submission: SubmissionRecord) -> None:
        if submission.submitter_id is None:
            return
        try:
            user = self.bot.get_user(submission.submitter_id)
            if user is None:
                user = await self.bot.fetch_user(submission.submitter_id)
            await user.send(
                f"Daily18 návrh #{submission.id} byl právě použit.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.NotFound, discord.HTTPException, AttributeError):
            return

    async def _pockej_na_chraneny_lifecycle(self, lifecycle: asyncio.Task[str]) -> str:
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(lifecycle)
                break
            except asyncio.CancelledError:
                if lifecycle.done():
                    result = lifecycle.result()
                    cancelled = True
                    break
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _posli_pod_zamky(
        self,
        krmivo: Krmivo,
        *,
        rucne: bool,
        source: QueueSource,
        state: _SendCommitState,
        admin_guard: Callable[[], bool] | None,
    ) -> str:
        """Hold selection, send and the post-success commit under one lock."""
        feed_lock = self._feed_locks.get(krmivo.klic)
        if feed_lock is None:
            return "neznámé krmivo"

        async with feed_lock:
            async with self._global_post_lock:
                if admin_guard is not None and not admin_guard():
                    return "oprávnění nebo cílový 18+ scope už nejsou platné"
                pool = database_service.pool
                if pool is None:
                    return "databáze není dostupná"
                if krmivo.klic in self._commit_blocked:
                    return "feed je zablokovaný po selhání DB commitu"

                kanal = await self._overeny_kanal(krmivo.kanal_id)
                if kanal is None or kanal.id != krmivo.kanal_id:
                    return "kanál není dostupný nebo není označený 18+"

                try:
                    async with Daily18Queries.post_lock(pool) as conn:
                        if not rucne:
                            posledni, pauza = await Daily18Queries.stav_na_conn(conn, krmivo.klic)
                            if pauza:
                                return "feed je pozastavený"
                            if not ma_se_poslat(
                                ted=_ted_praha(),
                                hodina=HODINA,
                                posledni=posledni,
                            ):
                                return "automatický příspěvek už dnes není splatný"
                        if krmivo.druh == "redgifs":
                            media_seen = await Daily18Queries.videne_globalne(conn, "redgifs:%")
                        else:
                            media_seen = await Daily18Queries.videne_pro_feed(conn, krmivo.klic)
                        fact_seen = await Daily18Queries.videne_globalne(conn, "wikimedia:%")
                        guild_id = int(kanal.guild.id)
                        if admin_guard is not None and not admin_guard():
                            return "oprávnění nebo cílový 18+ scope už nejsou platné"
                        navrh: SubmissionRecord | None = None
                        prepared: PreparedDailyPost | None = None
                        automatic_diagnostics: SelectionDiagnostics | None = None
                        queue_attempted = False
                        schvaleny = await Daily18Queries.dalsi_schvaleny(
                            conn,
                            guild_id=guild_id,
                            feed=krmivo.klic,
                        )
                        if rucne and source is QueueSource.QUEUE:
                            if schvaleny is not None:
                                queue_attempted = True
                                prepared, navrh = await self._dalsi_platny_navrh(
                                    conn,
                                    krmivo,
                                    guild_id,
                                    media_seen,
                                    fact_seen,
                                    int(kanal.guild.filesize_limit),
                                )
                        elif (
                            not rucne
                            and choose_scheduled_source(
                                await Daily18Queries.posledni_source(
                                    conn,
                                    guild_id=guild_id,
                                    feed=krmivo.klic,
                                ),
                                schvaleny is not None,
                            )
                            is QueueSource.QUEUE
                        ):
                            queue_attempted = True
                            prepared, navrh = await self._dalsi_platny_navrh(
                                conn,
                                krmivo,
                                guild_id,
                                media_seen,
                                fact_seen,
                                int(kanal.guild.filesize_limit),
                            )
                        if prepared is None and not (rucne and source is QueueSource.QUEUE):
                            profile = await self._learning_profile(conn, krmivo, guild_id)
                            if profile is not None and profile.is_active_for(krmivo.klic):
                                prepared = await self._priprav(
                                    krmivo, media_seen, fact_seen, profile=profile
                                )
                            else:
                                prepared = await self._priprav(krmivo, media_seen, fact_seen)
                        if (
                            not rucne
                            and schvaleny is not None
                            and not queue_attempted
                            and (prepared is None or prepared.media_key is None)
                        ):
                            automatic_diagnostics = (
                                prepared.diagnostics if prepared is not None else None
                            )
                            prepared, navrh = await self._dalsi_platny_navrh(
                                conn,
                                krmivo,
                                guild_id,
                                media_seen,
                                fact_seen,
                                int(kanal.guild.filesize_limit),
                            )
                        if automatic_diagnostics is not None:
                            self._last_diagnostics[krmivo.klic] = automatic_diagnostics
                        elif prepared is not None and prepared.diagnostics is not None:
                            self._last_diagnostics[krmivo.klic] = prepared.diagnostics
                        if prepared is None or prepared.media_key is None:
                            return "zdroj nevrátil nic použitelného"

                        poradi = await Daily18Queries.nahled_poradi(conn, krmivo.klic)
                        payload = await self._ozdob(
                            prepared,
                            krmivo,
                            poradi,
                            int(kanal.guild.filesize_limit),
                        )
                        initial_summary = (
                            VoteSummary(0, 0) if _payload_has_daily18_gif(payload) else None
                        )
                        payload["view"] = Daily18RatingView(
                            self._handle_rating_vote, initial_summary
                        )

                        aktualni_kanal = await self._overeny_kanal(krmivo.kanal_id)
                        if aktualni_kanal is None or aktualni_kanal.id != krmivo.kanal_id:
                            return "kanál už není bezpečně označený 18+"
                        if admin_guard is not None and not admin_guard():
                            return "oprávnění nebo cílový 18+ scope už nejsou platné"

                        lifecycle = asyncio.create_task(
                            self._send_a_commit(
                                conn=conn,
                                kanal=aktualni_kanal,
                                payload=payload,
                                krmivo=krmivo,
                                prepared=prepared,
                                poradi=poradi,
                                rucne=rucne,
                                navrh=navrh,
                                state=state,
                            ),
                            name=f"daily18-send-commit-{krmivo.klic}",
                        )
                        return await self._pockej_na_chraneny_lifecycle(lifecycle)
                except Exception as error:
                    if not state.started:
                        logger.error(
                            "[Daily18] DB lifecycle %s selhal: %s",
                            krmivo.klic,
                            error,
                        )
                        return f"databázová operace selhala: {error}"
                    return self._zablokuj_po_neurcitem_vysledku(
                        krmivo, state.message_id, error, state
                    )

            return "odesláno"

    async def _rating_reply(self, interaction: discord.Interaction, content: str) -> None:
        try:
            await interaction.followup.send(content, ephemeral=True)
        except discord.HTTPException as error:
            logger.debug("[Daily18] ephemeral rating odpověď selhala: %s", error)

    def _maybe_drop_rating_lock(self, message_id: int, entry: _RatingLockEntry) -> None:
        if (
            self._rating_locks.get(message_id) is entry
            and entry.references == 0
            and message_id not in self._rating_dirty
            and message_id not in self._rating_pending_edits
        ):
            self._rating_locks.pop(message_id, None)

    @asynccontextmanager
    async def _rating_lock(self, message_id: int) -> AsyncIterator[None]:
        entry = self._rating_locks.get(message_id)
        if entry is None:
            entry = _RatingLockEntry(asyncio.Lock())
            self._rating_locks[message_id] = entry
        entry.references += 1
        acquired = False
        try:
            await entry.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                entry.lock.release()
            entry.references -= 1
            self._maybe_drop_rating_lock(message_id, entry)

    def _consume_rating_cooldown(self, message_id: int, user_id: int, *, now: float) -> bool:
        if now >= self._rating_next_cooldown_prune:
            cutoff = now - RATING_COOLDOWN_CACHE_TTL_S
            self._rating_cooldowns = {
                key: timestamp
                for key, timestamp in self._rating_cooldowns.items()
                if timestamp > cutoff
            }
            self._rating_next_cooldown_prune = now + RATING_COOLDOWN_CACHE_TTL_S
        key = (message_id, user_id)
        last_vote = self._rating_cooldowns.get(key)
        if last_vote is not None and now - last_vote < RATING_COOLDOWN_S:
            return True
        self._rating_cooldowns[key] = now
        return False

    def _schedule_rating_edit(
        self,
        message_id: int,
        message: discord.Message,
        summary: VoteSummary,
    ) -> None:
        self._rating_dirty[message_id] = (message, summary)
        pending = self._rating_pending_edits.get(message_id)
        if pending is None or pending.done():
            self._rating_pending_edits[message_id] = asyncio.create_task(
                self._flush_rating_edit(message_id),
                name=f"daily18-rating-edit-{message_id}",
            )

    async def _flush_rating_edit(self, message_id: int) -> None:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(RATING_EDIT_COALESCE_S)
            async with self._rating_lock(message_id):
                dirty = self._rating_dirty.pop(message_id, None)
                if dirty is None:
                    return
                message, summary = dirty
                if _has_daily18_gif_attachment(
                    message.attachments
                ) or _has_hidden_daily18_gif_embed(message.embeds):
                    updated_view = Daily18RatingView(self._handle_rating_vote, summary)
                    try:
                        await message.edit(view=updated_view)
                    finally:
                        updated_view.stop()
                    return
                if not message.embeds:
                    raise ValueError("Daily18 zpráva nemá embed")
                updated = replace_rating_field(message.embeds[0], summary)
                attachments = list(message.attachments)
                filename = _rating_attachment_filename(updated.image.url, attachments)
                if filename is None:
                    await message.edit(embed=updated)
                else:
                    updated.set_image(url=f"attachment://{filename}")
                    await message.edit(embed=updated, attachments=attachments)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # DB aggregate is authoritative. A later vote/refresh retries the
            # display update without rolling back or fabricating a total.
            logger.error("[Daily18] edit hodnocení message %s selhal: %s", message_id, error)
        finally:
            async with self._rating_lock(message_id):
                if self._rating_pending_edits.get(message_id) is current:
                    self._rating_pending_edits.pop(message_id, None)
                if message_id in self._rating_dirty:
                    self._schedule_rating_edit(message_id, *self._rating_dirty[message_id])

    async def _handle_rating_vote(self, interaction: discord.Interaction, vote: int) -> None:
        """Defer first, then validate scope and serialize DB/display updates."""
        task = asyncio.current_task()
        if task is not None:
            self._inflight_rating_votes.add(task)
        try:
            await interaction.response.defer(ephemeral=True)
            if not self._accepting_rating_votes:
                await self._rating_reply(interaction, "Hodnocení se právě ukončuje.")
                return
            await self._process_rating_vote(interaction, vote)
        finally:
            if task is not None:
                self._inflight_rating_votes.discard(task)

    async def _process_rating_vote(self, interaction: discord.Interaction, vote: int) -> None:
        user = interaction.user
        if bool(getattr(user, "bot", False)):
            await self._rating_reply(interaction, "Bot účty nemohou hlasovat.")
            return
        if interaction.guild_id is None or interaction.channel_id is None:
            await self._rating_reply(interaction, "Hlasovat lze jen na serveru.")
            return
        message = interaction.message
        if message is None:
            await self._rating_reply(interaction, "Tento příspěvek nelze ověřit.")
            return

        pool = database_service.pool
        if pool is None:
            await self._rating_reply(interaction, "Hodnocení teď není dostupné.")
            return
        message_id = int(message.id)
        user_id = int(user.id)
        try:
            post = await Daily18Queries.nacti_post(pool, message_id)
        except Exception as error:
            logger.error("[Daily18] načtení postu pro hlas selhalo: %s", error)
            await self._rating_reply(interaction, "Hodnocení teď není dostupné.")
            return
        if (
            post is None
            or post.guild_id != int(interaction.guild_id)
            or post.channel_id != int(interaction.channel_id)
        ):
            await self._rating_reply(interaction, "Tento příspěvek nemá platné hodnocení.")
            return

        now = self._rating_now()
        if not post.is_voting_open(now):
            await self._rating_reply(interaction, "Hlasování u tohoto příspěvku je uzavřené.")
            return
        cooldown_key = (message_id, user_id)
        clock_now = self._rating_clock()
        if self._consume_rating_cooldown(*cooldown_key, now=clock_now):
            await self._rating_reply(interaction, "Počkej prosím dvě sekundy před dalším hlasem.")
            return

        joined_at = user.joined_at if isinstance(user, discord.Member) else None
        eligible = je_hlas_zpusobily(joined_at, now)
        try:
            async with self._rating_lock(message_id):
                summary = await Daily18Queries.prepni_hlas(
                    pool,
                    message_id=message_id,
                    guild_id=int(interaction.guild_id),
                    channel_id=int(interaction.channel_id),
                    user_id=user_id,
                    vote=vote,
                    eligible=eligible,
                    now=now,
                )
                if summary is None:
                    await self._rating_reply(
                        interaction,
                        "Hlasování je uzavřené nebo příspěvek není platný.",
                    )
                    return
                authoritative = await Daily18Queries.nacti_post(pool, message_id)
                if (
                    authoritative is None
                    or authoritative.guild_id != int(interaction.guild_id)
                    or authoritative.channel_id != int(interaction.channel_id)
                ):
                    await self._rating_reply(
                        interaction,
                        "Hlas je uložen, ale zobrazení teď nelze obnovit.",
                    )
                    return
                self._schedule_rating_edit(message_id, message, authoritative.summary)
        except Exception as error:
            logger.error("[Daily18] hlasovací transakce selhala: %s", error)
            await self._rating_reply(interaction, "Hodnocení teď není dostupné.")
            return
        await self._rating_reply(interaction, "Hlas byl uložen.")

    async def posli(
        self,
        krmivo: Krmivo,
        *,
        rucne: bool = False,
        source: QueueSource = QueueSource.AUTO,
        admin_guard: Callable[[], bool] | None = None,
    ) -> str:
        """Track the whole posting task up to lock release and a bounded critical log."""
        posting_task = asyncio.current_task()
        if posting_task is not None:
            self._inflight_posts.add(posting_task)
        state = _SendCommitState()
        try:
            try:
                result = await self._posli_pod_zamky(
                    krmivo,
                    rucne=rucne,
                    source=source,
                    state=state,
                    admin_guard=admin_guard,
                )
            except asyncio.CancelledError:
                if state.critical_error is not None:
                    await self._kriticky_commit_log(
                        krmivo,
                        state.message_id,
                        state.critical_error,
                    )
                raise
            if state.critical_error is not None:
                await self._kriticky_commit_log(
                    krmivo,
                    state.message_id,
                    state.critical_error,
                )
            if result == "odesláno" and state.used_submission is not None:
                await self._notify_submission_used(state.used_submission)
            return result
        finally:
            if posting_task is not None:
                self._inflight_posts.discard(posting_task)

    def _popis_neuspesneho_vyberu(self, krmivo: Krmivo, vysledek: str) -> str:
        """Add the last selector evidence only to the scheduled selection failure."""
        if vysledek != "zdroj nevrátil nic použitelného":
            return vysledek
        diagnostics = self._last_diagnostics.get(krmivo.klic)
        if diagnostics is None:
            return vysledek
        return f"{vysledek}\nDůvody výběru: {format_diagnostics(diagnostics)}"

    @tasks.loop(minutes=KONTROLA_MINUT)
    async def smycka(self) -> None:
        pool = database_service.pool
        ted = _ted_praha()
        for krmivo in _krmiva():
            try:
                posledni, pauza = await Daily18Queries.stav(pool, krmivo.klic)
                if pauza or not ma_se_poslat(ted=ted, hodina=HODINA, posledni=posledni):
                    continue
                vysledek = await self.posli(krmivo)
                logger.info("[Daily18] %s: %s", krmivo.klic, vysledek)
                if vysledek != "odesláno" and self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Daily 18+",
                        title=f"Denní příspěvek „{krmivo.klic}“ se nepovedl",
                        description=self._popis_neuspesneho_vyberu(krmivo, vysledek),
                        level=LogLevel.WARNING,
                    )
            except Exception as error:
                logger.warning("[Daily18] %s spadlo: %s", krmivo.klic, error)

        try:
            smazano = await Daily18Queries.uklid(pool)
            if smazano:
                logger.info("[Daily18] úklid historie: %d záznamů", smazano)
        except Exception as error:
            logger.debug("[Daily18] úklid selhal: %s", error)

    @smycka.before_loop
    async def _pockej(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def submission_cleanup_loop(self) -> None:
        """Run submission and rating retention once per day from one bot instance."""
        pool = database_service.pool
        now = datetime.now(UTC)
        try:
            async with Daily18Queries.submission_cleanup_lock(pool) as conn:
                if conn is None:
                    return
                deleted_votes = await Daily18Queries.uklid_retenci(pool, now=now)
                result = await Daily18Queries.anonymizuj_navrhy(conn, now=now)
        except Exception as error:
            logger.error("[Daily18] retenční úklid návrhů selhal: %s", error)
            return
        if deleted_votes or any(vars(result).values()):
            logger.info(
                "[Daily18] retenční úklid: votes=%d expired_pending=%d "
                "expired_approved=%d anonymized_rejected=%d anonymized_used=%d unlinked_posts=%d",
                deleted_votes,
                result.expired_pending,
                result.expired_approved,
                result.anonymized_rejected,
                result.anonymized_used,
                result.unlinked_posts,
            )

    @submission_cleanup_loop.before_loop
    async def _pockej_na_submission_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    # The whole group is admin-only (manage_guild); Discord does not even show it
    # to others. The only user command is the standalone /nsfw-submit below.
    daily18 = app_commands.Group(
        name="daily18",
        description="Staff tools for the daily 18+ posts",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @daily18.command(name="status", description="Show Daily18 configuration and state")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        pool = database_service.pool
        embed = discord.Embed(title="🔞 Denní příspěvky", color=discord.Color.blurple())
        embed.add_field(name="Hodina odeslání", value=f"{HODINA}:00 (Europe/Prague)", inline=True)
        embed.add_field(
            name="Skuteční lidé",
            value="RedGifs, jen ✅ ověření tvůrci — bez klíče, bez registrace",
            inline=True,
        )
        for krmivo in _krmiva():
            posledni, pauza = await Daily18Queries.stav(pool, krmivo.klic)
            kanal = self.bot.get_channel(krmivo.kanal_id)
            nsfw = "✅ 18+" if isinstance(kanal, discord.TextChannel) and kanal.is_nsfw() else "❌"
            radky = [
                f"Kanál: <#{krmivo.kanal_id}> {nsfw}",
                f"Naposledy: {posledni or '—'}",
                f"Stav: {'⏸️ pozastaveno' if pauza else '▶️ běží'}",
            ]
            if krmivo.druh == "redgifs":
                policy = REDGIFS_POLICIES[krmivo.klic]
                radky.append("Kategorie: " + ", ".join(rule.query for rule in policy.rules))
                radky.append("Ověření tvůrce: povinné")
            elif krmivo.druh == "anime":
                radky.append("Zdroje: Danbooru `cat_girl`, Konachan/yande.re `nekomimi`")
                radky.append("Povinný kočkoholčí tag a rating explicit/questionable")
            diagnostics = self._last_diagnostics.get(krmivo.klic)
            radky.append("Poslední diagnostika: " + format_diagnostics(diagnostics))
            embed.add_field(name=krmivo.nadpis, value="\n".join(radky), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @daily18.command(name="preview", description="Preview one room's next pick without posting")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(feed="Which Daily18 room to preview")
    @app_commands.choices(feed=_feed_choices())
    async def preview(self, interaction: Interaction, feed: app_commands.Choice[str]) -> None:
        """Run the normal side-effect-free selector only in its target NSFW channel."""
        await interaction.response.defer(ephemeral=True)
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if krmivo is None:
            await interaction.followup.send("Neznámé krmivo.", ephemeral=True)
            return
        if interaction.channel_id != krmivo.kanal_id:
            await interaction.followup.send(
                "Náhled lze spustit jen v cílovém 18+ kanálu tohoto feedu.",
                ephemeral=True,
            )
            return

        kanal = await self._overeny_kanal(krmivo.kanal_id)
        if kanal is None or kanal.id != krmivo.kanal_id:
            await interaction.followup.send(
                "Náhled lze spustit jen v cílovém 18+ kanálu tohoto feedu.",
                ephemeral=True,
            )
            return

        pool = database_service.pool
        if pool is None:
            await interaction.followup.send("Náhled teď není dostupný.", ephemeral=True)
            return
        prepared: PreparedDailyPost | None = None
        try:
            async with self._global_post_lock, Daily18Queries.post_lock(pool) as conn:
                if krmivo.druh == "redgifs":
                    media_seen = await Daily18Queries.videne_globalne(conn, "redgifs:%")
                else:
                    media_seen = await Daily18Queries.videne_pro_feed(conn, krmivo.klic)
                fact_seen = await Daily18Queries.videne_globalne(conn, "wikimedia:%")
                profile = await self._learning_profile(conn, krmivo, int(kanal.guild.id))
                if profile is not None and profile.is_active_for(krmivo.klic):
                    prepared = await self._priprav(krmivo, media_seen, fact_seen, profile=profile)
                else:
                    prepared = await self._priprav(krmivo, media_seen, fact_seen)
        except Exception as error:
            logger.error("[Daily18] preview selection %s selhal: %s", krmivo.klic, error)
            await interaction.followup.send("Náhled teď není dostupný.", ephemeral=True)
            return
        aktualni_kanal = await self._overeny_kanal(krmivo.kanal_id)
        if (
            interaction.channel_id != krmivo.kanal_id
            or aktualni_kanal is None
            or aktualni_kanal.id != krmivo.kanal_id
            or self._cached_target_admin(interaction, krmivo) is None
        ):
            await interaction.followup.send(
                "Náhled lze zobrazit jen v cílovém 18+ kanálu tohoto feedu.",
                ephemeral=True,
            )
            return
        if prepared is None or prepared.media_key is None:
            diagnostics = prepared.diagnostics if prepared is not None else None
            await interaction.followup.send(
                "Zdroj nevrátil nic použitelného. "
                f"Důvody výběru: {format_diagnostics(diagnostics)}",
                ephemeral=True,
            )
            return

        embed = discord.Embed(title=f"🔎 Náhled — {krmivo.nadpis}", color=discord.Color.blurple())
        if prepared.redgifs is not None:
            media = prepared.redgifs
            metadata = _preview_redgifs_metadata(media)
            if metadata is None:
                await interaction.followup.send(
                    "Náhled nelze bezpečně zobrazit kvůli neplatným metadatům zdroje.",
                    ephemeral=True,
                )
                return
            tags, creator, page_url = metadata
            embed.url = page_url
            embed.add_field(name="Kategorie", value=media.query, inline=True)
            embed.add_field(name="Tagy", value=tags, inline=False)
            embed.add_field(name="Tvůrce", value=creator, inline=True)
            embed.add_field(
                name="Diagnostika výběru",
                value=format_diagnostics(prepared.diagnostics),
                inline=False,
            )
        elif prepared.anime is not None:
            anime = prepared.anime
            embed.set_image(url=str(anime["soubor"]))
            embed.add_field(
                name="Zdroj",
                value=f"[{anime['zdroj']} #{anime['id']}]({anime['odkaz']})",
                inline=False,
            )
        else:
            raise ValueError("prepared post nemá anime ani RedGifs médium")
        if prepared.fact is not None:
            embed.add_field(
                name="💡 Věděli jste?",
                value=formatuj_fakt(prepared.fact),
                inline=False,
            )
        embed.set_footer(text="Pouze náhled • bez odeslání a bez změny databáze")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="nsfw-submit",
        description="Suggest one post for a Daily18 room (reviewed by moderators)",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        feed="Target Daily18 room (use the command in that room's channel)",
        url="Exact RedGIFs watch URL (Holka dne) or Danbooru/Konachan/yande.re post URL",
        note="Optional note for moderators (max 300 characters)",
    )
    @app_commands.choices(feed=_feed_choices())
    async def submit(
        self,
        interaction: Interaction,
        feed: app_commands.Choice[str],
        url: str,
        note: str | None = None,
    ) -> None:
        """Validate a canonical live source before storing a pending moderation record."""
        await interaction.response.defer(ephemeral=True)
        if interaction.guild_id is None or bool(getattr(interaction.user, "bot", False)):
            await interaction.followup.send(
                "Návrh může odeslat jen člověk na serveru.", ephemeral=True
            )
            return
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if krmivo is None:
            await interaction.followup.send(
                "Návrh lze odeslat jen v cílovém 18+ kanálu tohoto feedu.", ephemeral=True
            )
            return
        kanal = await self._interaction_target(interaction, krmivo, require_member=True)
        if kanal is None:
            await interaction.followup.send(
                "Návrh lze odeslat jen v cílovém 18+ kanálu tohoto feedu.", ephemeral=True
            )
            return
        try:
            source = parse_submission_url(krmivo.klic, url)
            normalized_note = validate_note(note)
        except ValueError as error:
            await interaction.followup.send(f"Neplatný návrh: {error}", ephemeral=True)
            return
        pool = database_service.pool
        if pool is None:
            await interaction.followup.send("Fronta teď není dostupná.", ephemeral=True)
            return
        async with pool.acquire() as conn:
            if source.source_kind == "redgifs":
                seen = await Daily18Queries.videne_globalne(conn, "redgifs:%")
            else:
                seen = await Daily18Queries.videne_pro_feed(conn, krmivo.klic)
        validation = await self.service.over_navrh(
            source,
            global_seen=seen,
            max_output_bytes=int(kanal.guild.filesize_limit),
        )
        if validation.validated is None:
            await interaction.followup.send(
                "Návrh teď neprošel bezpečnostním ověřením.", ephemeral=True
            )
            return
        kanal = await self._interaction_target(interaction, krmivo, require_member=True)
        if kanal is None:
            await interaction.followup.send(
                "Návrh lze odeslat jen v cílovém 18+ kanálu tohoto feedu.", ephemeral=True
            )
            return
        async with pool.acquire() as conn:
            if source.source_kind == "redgifs":
                refreshed_seen = await Daily18Queries.videne_globalne(conn, "redgifs:%")
            else:
                refreshed_seen = await Daily18Queries.videne_pro_feed(conn, krmivo.klic)
        if validation.validated.media_key in refreshed_seen:
            await interaction.followup.send("Tento zdroj už byl použit.", ephemeral=True)
            return
        result = await Daily18Queries.vytvor_navrh(
            pool,
            guild_id=int(interaction.guild_id),
            submitter_id=int(interaction.user.id),
            source=source,
            tags=validation.validated.tags,
            note=normalized_note,
        )
        messages = {
            SubmissionCreateStatus.CREATED: (
                f"Návrh #{result.submission_id} pro **{krmivo.klic}** čeká ve frontě moderace."
            ),
            SubmissionCreateStatus.DUPLICATE: "Tento zdroj už byl někdy navržen nebo použit.",
            SubmissionCreateStatus.PENDING_LIMIT: "Máš už maximální počet čekajících návrhů.",
            SubmissionCreateStatus.RATE_LIMIT: "Za posledních 24 hodin už máš pět návrhů.",
        }
        await interaction.followup.send(messages[result.status], ephemeral=True)

    @daily18.command(name="queue", description="Show pending submissions for this room's channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(page="Page number, 10 submissions per page (1-100)")
    async def queue(self, interaction: Interaction, page: int = 1) -> None:
        await interaction.response.defer(ephemeral=True)
        if interaction.guild_id is None:
            await interaction.followup.send("Fronta je dostupná jen na serveru.", ephemeral=True)
            return
        krmivo = next((item for item in _krmiva() if item.kanal_id == interaction.channel_id), None)
        if krmivo is None:
            await interaction.followup.send(
                "Frontu lze zobrazit jen v cílovém 18+ kanálu.", ephemeral=True
            )
            return
        if await self._interaction_target(interaction, krmivo, require_admin=True) is None:
            await interaction.followup.send(
                "Frontu lze zobrazit jen v cílovém 18+ kanálu.", ephemeral=True
            )
            return
        page = max(1, min(int(page), 100))
        records = await Daily18Queries.cekajici_navrhy(
            database_service.pool,
            guild_id=int(interaction.guild_id),
            feed=krmivo.klic,
            limit=10,
            offset=(page - 1) * 10,
        )
        if await self._interaction_target(interaction, krmivo, require_admin=True) is None:
            await interaction.followup.send(
                "Frontu lze zobrazit jen v cílovém 18+ kanálu.", ephemeral=True
            )
            return
        if not records:
            await interaction.followup.send("Ve frontě tohoto feedu nic nečeká.", ephemeral=True)
            return
        lines = [f"**Fronta {krmivo.klic} — strana {page}**"]
        for record in records:
            note = discord.utils.escape_mentions(discord.utils.escape_markdown(record.note or "—"))
            tags = ", ".join(discord.utils.escape_markdown(tag) for tag in record.tags) or "—"
            entry = (
                f"`#{record.id}` · feed `{record.feed}` · submitter `{record.submitter_id or 'anonym'}`\n"
                f"<{record.canonical_url}>\nBezpečnostní tagy: {tags}\nPoznámka: {note}"
            )
            if len("\n\n".join((*lines, entry))) > 1900:
                break
            lines.append(entry)
        await interaction.followup.send(
            "\n\n".join(lines),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
            suppress_embeds=True,
        )

    @daily18.command(name="review", description="Approve or reject one pending submission")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(
        submission_id="Submission number shown by /daily18 queue",
        decision="Approve into the posting queue or reject",
        reason="Optional reason (max 300 characters)",
    )
    @app_commands.choices(
        decision=[
            app_commands.Choice(name="approve", value="approve"),
            app_commands.Choice(name="reject", value="reject"),
        ]
    )
    async def review(
        self,
        interaction: Interaction,
        submission_id: int,
        decision: app_commands.Choice[str],
        reason: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if interaction.guild_id is None:
            await interaction.followup.send("Kontrola je dostupná jen na serveru.", ephemeral=True)
            return
        if decision.value not in {"approve", "reject"}:
            await interaction.followup.send("Neplatné rozhodnutí.", ephemeral=True)
            return
        try:
            normalized_reason = validate_note(reason)
        except ValueError as error:
            await interaction.followup.send(f"Neplatný důvod: {error}", ephemeral=True)
            return
        record = await Daily18Queries.nacti_navrh(
            database_service.pool,
            guild_id=int(interaction.guild_id),
            submission_id=int(submission_id),
        )
        if record is None:
            await interaction.followup.send(
                "Takový návrh v tomto serveru neexistuje.", ephemeral=True
            )
            return
        krmivo = next((item for item in _krmiva() if item.klic == record.feed), None)
        kanal = (
            await self._interaction_target(interaction, krmivo, require_admin=True)
            if krmivo is not None
            else None
        )
        if krmivo is None or kanal is None:
            await interaction.followup.send(
                "Kontrola patří do cílového 18+ kanálu návrhu.", ephemeral=True
            )
            return
        decided = await Daily18Queries.rozhodni_navrh(
            database_service.pool,
            guild_id=int(interaction.guild_id),
            submission_id=record.id,
            reviewer_id=int(interaction.user.id),
            approve=decision.value == "approve",
            reason=normalized_reason,
        )
        if decided is None:
            await interaction.followup.send("Návrh už byl mezitím vyřízen.", ephemeral=True)
            return
        approve = decision.value == "approve"
        logger.info(
            "[Daily18] review guild=%s id=%s reviewer=%s decision=%s",
            interaction.guild_id,
            record.id,
            interaction.user.id,
            decision.value,
        )
        await interaction.followup.send(
            f"Návrh #{record.id} byl {'schválen' if approve else 'zamítnut'}.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if decided.submitter_id is not None:
            try:
                user = self.bot.get_user(decided.submitter_id)
                if user is None:
                    user = await self.bot.fetch_user(decided.submitter_id)
                await user.send(
                    f"Daily18 návrh #{decided.id} byl {'schválen' if approve else 'zamítnut'}.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.NotFound, discord.HTTPException, AttributeError):
                pass

    @daily18.command(name="post_now", description="Post to one room immediately (outside schedule)")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(
        feed="Which Daily18 room to post to",
        source="Automatic pick or the next approved submission (default: automatic)",
    )
    @app_commands.choices(feed=_feed_choices())
    @app_commands.choices(
        source=[
            app_commands.Choice(name="automatic", value="automatic"),
            app_commands.Choice(name="queue", value="submission"),
        ]
    )
    async def post_now(
        self,
        interaction: Interaction,
        feed: app_commands.Choice[str],
        source: app_commands.Choice[str] | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if krmivo is None:
            return await interaction.followup.send("Neznámé krmivo.", ephemeral=True)
        if await self._interaction_target(interaction, krmivo, require_admin=True) is None:
            await interaction.followup.send(
                "Příkaz lze spustit jen v cílovém 18+ kanálu VŠB serveru.", ephemeral=True
            )
            return
        requested = (
            QueueSource.QUEUE
            if source is not None and source.value == "submission"
            else QueueSource.AUTO
        )
        vysledek = await self.posli(
            krmivo,
            rucne=True,
            source=requested,
            admin_guard=lambda: self._cached_target_admin(interaction, krmivo) is not None,
        )
        await interaction.followup.send(f"**{krmivo.nadpis}** → {vysledek}", ephemeral=True)

    @daily18.command(name="algorithm", description="Show or freeze learning from reactions")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(
        feed="Which Daily18 room", frozen="Persistently freeze (true) or unfreeze (false) learning"
    )
    @app_commands.choices(feed=_feed_choices())
    async def algorithm(
        self,
        interaction: Interaction,
        feed: app_commands.Choice[str],
        frozen: bool | None = None,
    ) -> None:
        """Expose bounded weights without exposing individual voters."""
        await interaction.response.defer(ephemeral=True)
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if (
            krmivo is None
            or krmivo.klic not in LEARNABLE_TAGS
            or await self._interaction_target(interaction, krmivo, require_member=True) is None
        ):
            await interaction.followup.send(
                "Algoritmus je dostupný jen v cílovém 18+ kanálu feedu.", ephemeral=True
            )
            return
        if self._cached_algorithm_target(interaction, krmivo) is None:
            await interaction.followup.send(
                "Algoritmus je dostupný jen v cílovém 18+ kanálu feedu.", ephemeral=True
            )
            return
        if interaction.guild_id is None:  # unreachable: the target check above needs a guild
            return
        guild_id = int(interaction.guild_id)
        failed = False
        denied = False
        profile: LearningProfile | None = None
        pool = database_service.pool
        if pool is None:
            failed = True
            profile = LearningProfile.neutral(krmivo.klic, frozen=True, fallback_reason="database")
        else:
            try:
                async with self._global_post_lock, Daily18Queries.post_lock(pool) as conn:
                    if self._cached_algorithm_target(interaction, krmivo) is None:
                        denied = True
                    elif frozen is not None:
                        await Daily18Queries.nastav_learning_frozen(
                            conn,
                            guild_id=guild_id,
                            feed=krmivo.klic,
                            frozen=frozen,
                            updated_by=int(interaction.user.id),
                        )
                        logger.info(
                            "[Daily18] learning guild=%s feed=%s actor=%s frozen=%s",
                            guild_id,
                            krmivo.klic,
                            interaction.user.id,
                            frozen,
                        )
                    if not denied:
                        profile = await self._learning_profile(conn, krmivo, guild_id)
            except Exception as error:
                failed = True
                logger.error(
                    "[Daily18] learning read/update guild=%s feed=%s selhal: %s",
                    guild_id,
                    krmivo.klic,
                    error,
                )

        if denied:
            await interaction.followup.send(
                "Algoritmus už není v povoleném 18+ scope.", ephemeral=True
            )
            return
        if profile is None:
            profile = LearningProfile.neutral(krmivo.klic, frozen=True, fallback_reason="invalid")
        policy = REDGIFS_POLICIES.get(krmivo.klic)
        embed = discord.Embed(
            title=f"Daily18 algoritmus — {krmivo.klic}", color=discord.Color.blurple()
        )
        if failed or profile.fallback_reason == "database":
            status = "Neutrální fallback: databáze learningu není dostupná."
        elif profile.fallback_reason == "version_mismatch":
            status = "Neutrální fallback: verze learning profilu není podporovaná."
        elif profile.fallback_reason is not None:
            status = "Neutrální fallback: profil learningu není platný."
        elif profile.frozen:
            status = "Learning je zmrazený; selektor používá přesné základní váhy."
        else:
            status = "Aktivní learning."
        status += f" Verze: {profile.version}; 90denních způsobilých hlasů: {profile.eligible_vote_count}."
        embed.add_field(name="Stav", value=status, inline=False)
        if policy is not None:
            weights = "\n".join(
                f"{rule.query}: {rule.weight:g} → {rule.weight * profile.rule_multiplier(rule.query):.2f}"
                for rule in policy.rules
            )
            embed.add_field(name="Základní → efektivní váhy", value=weights[:1024], inline=False)
        else:
            embed.add_field(
                name="Výběr",
                value=(
                    "Booru kandidáti, kteří prošli filtry (max. 20), se řadí podle součtu "
                    "tagových afinit; náhodně se vybírá mezi těmi do 1.0 od nejlepšího."
                ),
                inline=False,
            )
        affinities = [(tag, value) for tag, value in profile.tag_affinities if value]
        positives = [
            f"+ {tag}: {value:+.2f}"
            for tag, value in sorted(affinities, key=lambda item: (-item[1], item[0]))
            if value > 0
        ][:5]
        negatives = [
            f"- {tag}: {value:+.2f}"
            for tag, value in sorted(affinities, key=lambda item: (item[1], item[0]))
            if value < 0
        ][:5]
        tag_text = "\n".join((*positives, *negatives)) or "Žádná aktivní tagová afinita."
        embed.add_field(
            name=(
                f"Tagové afinity (min. {MIN_TAG_DISTINCT_VOTERS} různí způsobilí voliči, "
                "±2.0 součet)"
            ),
            value=tag_text[:1024],
            inline=False,
        )
        embed.set_footer(
            text=(
                f"Okno 90 dní; min. {MIN_TAG_DISTINCT_VOTERS} různí voliči; "
                f"signal=(like-dislike)/(like+dislike+{LEARNING_PRIOR}); "
                f"query=clamp(1 + {QUERY_SIGNAL_SCALE:.2f}*signal, "
                f"{QUERY_MULTIPLIER_MIN:.2f}, {QUERY_MULTIPLIER_MAX:.2f}); "
                f"tag={TAG_AFFINITY_SCALE:.2f}*signal; součet tagů [-2, 2]"
            )[:2048]
        )
        if self._cached_algorithm_target(interaction, krmivo) is None:
            await interaction.followup.send(
                "Algoritmus už není v povoleném 18+ scope.", ephemeral=True
            )
            return
        await interaction.followup.send(embed=embed, ephemeral=True)

    @daily18.command(name="pause", description="Pause or resume scheduled posts in one room")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(
        feed="Which Daily18 room", paused="True pauses scheduled posts, false resumes them"
    )
    @app_commands.choices(feed=_feed_choices())
    async def pause(
        self,
        interaction: Interaction,
        feed: app_commands.Choice[str],
        paused: bool,
    ) -> None:
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if (
            krmivo is None
            or self._cached_target_admin(interaction, krmivo, require_channel=False) is None
        ):
            await interaction.response.send_message(
                "Pauzu lze měnit jen jako aktuální správce cílového VŠB serveru.",
                ephemeral=True,
            )
            return
        await Daily18Queries.nastav_pauzu(database_service.pool, feed.value, paused)
        await interaction.response.send_message(
            f"**{feed.value}** → {'⏸️ pozastaveno' if paused else '▶️ běží'}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Daily18Cog(bot))
