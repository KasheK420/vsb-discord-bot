"""Bezpečně vybírané a atomicky zapisované denní příspěvky do 18+ kanálů."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from random import Random

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.daily18_queries import Daily18Queries
from bot.services.daily18_service import Daily18Service
from bot.services.logging_service import LogLevel
from bot.utils.daily18_components import (
    RATING_FIELD_NAME,
    Daily18RatingView,
    replace_rating_field,
)
from bot.utils.daily18_facts import DailyFact, formatuj_fakt
from bot.utils.daily18_logic import ma_se_poslat
from bot.utils.daily18_rating import VoteSummary, format_vote_summary, je_hlas_zpusobily
from bot.utils.daily18_redgifs import (
    REDGIFS_POLICIES,
    RedgifsMedia,
    SelectionDiagnostics,
    canonical_redgifs_page_url,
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


def _preview_redgifs_metadata(media: RedgifsMedia) -> tuple[str, str, str] | None:
    """Return complete safe metadata or fail closed before building an explicit preview."""
    page_url = canonical_redgifs_page_url(media.id)
    if page_url is None or media.page_url != page_url:
        return None
    tags = ", ".join(media.tags)
    author = _escape_markdown_label(media.author)
    creator = f"[{author}]({page_url}) ✅"
    if not tags or not author or len(tags) > DISCORD_FIELD_VALUE_LIMIT:
        return None
    if len(creator) > DISCORD_FIELD_VALUE_LIMIT:
        return None
    return tags, creator, page_url


def _env_int(jmeno: str, vychozi: int) -> int:
    try:
        return int(os.getenv(jmeno, "") or vychozi)
    except ValueError:
        logger.warning("[Daily18] %s není číslo, beru %s", jmeno, vychozi)
        return vychozi


HODINA = _env_int("DAILY18_HOUR", 8)
KONTROLA_MINUT = 15
CRITICAL_LOG_TIMEOUT_S = 5.0
RATING_COOLDOWN_S = 2.0
RATING_COOLDOWN_CACHE_TTL_S = 60.0
RATING_EDIT_COALESCE_S = 0.05
DISCORD_FIELD_VALUE_LIMIT = 1024
_MARKDOWN_LABEL_CHARS = frozenset("\\`*_~[]()<>#+-!|")


class Krmivo:
    def __init__(self, klic: str, kanal_id: int, druh: str, nadpis: str):
        self.klic = klic
        self.kanal_id = kanal_id
        self.druh = druh
        self.nadpis = nadpis


def _krmiva() -> list[Krmivo]:
    return [
        Krmivo(
            "holka",
            _env_int("DAILY18_CHANNEL_GIRL", 840382046983159808),
            "redgifs",
            "💃 Holka dne",
        ),
        Krmivo(
            "kluk",
            _env_int("DAILY18_CHANNEL_BOY", 883397179887210566),
            "redgifs",
            "🕺 Kluk dne",
        ),
        Krmivo(
            "sranda",
            _env_int("DAILY18_CHANNEL_FUN", 878010477215633478),
            "redgifs",
            "😂 Sranda dne",
        ),
        Krmivo(
            "anime",
            _env_int("DAILY18_CHANNEL_ANIME", 878010659424583711),
            "anime",
            "🐱 Kočkoholka dne",
        ),
    ]


@dataclass
class PreparedDailyPost:
    media_key: str | None
    fact: DailyFact | None
    diagnostics: SelectionDiagnostics | None
    anime: dict | None = None
    redgifs: RedgifsMedia | None = None


@dataclass
class _SendCommitState:
    started: bool = False
    message_id: int | None = None
    critical_error: BaseException | None = None


@dataclass
class _RatingLockEntry:
    lock: asyncio.Lock
    references: int = 0


class Daily18Cog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.service = Daily18Service()
        self._feed_locks = {key: asyncio.Lock() for key in ("holka", "kluk", "sranda", "anime")}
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

    async def cog_load(self):
        await Daily18Queries.ensure_schema(database_service.pool)
        self._accepting_rating_votes = True
        self.bot.add_view(self._rating_view)
        if not self.smycka.is_running():
            self.smycka.start()

    async def cog_unload(self):
        self._rating_view.stop()
        self._accepting_rating_votes = False
        loop_task = self.smycka.get_task()
        self.smycka.cancel()
        if loop_task is not None and loop_task is not asyncio.current_task():
            await asyncio.gather(loop_task, return_exceptions=True)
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
        """Vrátí pouze aktuálně dostupný textový kanál označený 18+."""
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

    async def _priprav(
        self,
        krmivo: Krmivo,
        media_seen: set[str],
        fact_seen: set[str],
    ) -> PreparedDailyPost | None:
        """Vybere médium a fakt bez DB zápisu a bez volání Discordu."""
        if krmivo.druh == "anime":
            anime = await self.service.anime_obrazek(media_seen)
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

    async def _ozdob(
        self,
        prepared: PreparedDailyPost,
        krmivo: Krmivo,
        poradi: int,
        max_output_bytes: int,
    ) -> dict:
        """Sestaví payload bez DB zápisu a bez odeslání na Discord."""
        cislo = f" #{poradi}" if poradi else ""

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

        media = prepared.redgifs
        if media is None:
            raise ValueError("prepared post nemá anime ani RedGIFs médium")
        embed = discord.Embed(
            title=f"{krmivo.nadpis}{cislo}",
            url=media.page_url,
            color=discord.Color.dark_red(),
        )
        embed.add_field(name="Kategorie", value=media.query, inline=True)
        embed.add_field(
            name="Tvůrce",
            value=f"[{media.author}]({media.page_url}) ✅",
            inline=True,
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
        conn,
        kanal: discord.TextChannel,
        payload: dict,
        krmivo: Krmivo,
        prepared: PreparedDailyPost,
        poradi: int,
        rucne: bool,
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
        query = prepared.redgifs.query if prepared.redgifs is not None else None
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
                den=datetime.now().date(),
                automaticky=not rucne,
                poradi=poradi,
                media_key=prepared.media_key,
                fact_key=(prepared.fact.key if prepared.fact else None),
                message_id=state.message_id,
                guild_id=int(kanal.guild.id),
                channel_id=int(kanal.id),
                source_kind=krmivo.druh,
                query=query,
                tags=tags,
            )
        except asyncio.CancelledError as error:
            self._zablokuj_po_neurcitem_vysledku(krmivo, state.message_id, error, state)
            raise
        except Exception as error:
            self._zablokuj_po_neurcitem_vysledku(krmivo, state.message_id, error, state)
            return "odesláno, ale DB commit selhal; feed je zablokovaný"
        return "odesláno"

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
        state: _SendCommitState,
    ) -> str:
        """Drží výběr, send i post-success commit pod jedním zámkem."""
        feed_lock = self._feed_locks.get(krmivo.klic)
        if feed_lock is None:
            return "neznámé krmivo"

        async with feed_lock:
            async with self._global_post_lock:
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
                                ted=datetime.now(),
                                hodina=HODINA,
                                posledni=posledni,
                            ):
                                return "automatický příspěvek už dnes není splatný"
                        if krmivo.druh == "redgifs":
                            media_seen = await Daily18Queries.videne_globalne(conn, "redgifs:%")
                        else:
                            media_seen = await Daily18Queries.videne_pro_feed(conn, krmivo.klic)
                        fact_seen = await Daily18Queries.videne_globalne(conn, "wikimedia:%")
                        prepared = await self._priprav(krmivo, media_seen, fact_seen)
                        if prepared is not None and prepared.diagnostics is not None:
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
                        payload["view"] = Daily18RatingView(self._handle_rating_vote)

                        aktualni_kanal = await self._overeny_kanal(krmivo.kanal_id)
                        if aktualni_kanal is None or aktualni_kanal.id != krmivo.kanal_id:
                            return "kanál už není bezpečně označený 18+"

                        lifecycle = asyncio.create_task(
                            self._send_a_commit(
                                conn=conn,
                                kanal=aktualni_kanal,
                                payload=payload,
                                krmivo=krmivo,
                                prepared=prepared,
                                poradi=poradi,
                                rucne=rucne,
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
                if not message.embeds:
                    raise ValueError("Daily18 zpráva nemá embed")
                updated = replace_rating_field(message.embeds[0], summary)
                await message.edit(embed=updated)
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

    async def posli(self, krmivo: Krmivo, *, rucne: bool = False) -> str:
        """Sleduje celý posting task až po release zámků a bounded critical log."""
        posting_task = asyncio.current_task()
        if posting_task is not None:
            self._inflight_posts.add(posting_task)
        state = _SendCommitState()
        try:
            try:
                result = await self._posli_pod_zamky(
                    krmivo,
                    rucne=rucne,
                    state=state,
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
    async def smycka(self):
        pool = database_service.pool
        ted = datetime.now()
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

        retention_now = datetime.now(UTC)
        if self._last_retention_cleanup != retention_now.date():
            try:
                deleted_votes = await Daily18Queries.uklid_retenci(
                    pool,
                    now=retention_now,
                )
                self._last_retention_cleanup = retention_now.date()
                if deleted_votes:
                    logger.info(
                        "[Daily18] retenční úklid hlasovacích identit: %d záznamů",
                        deleted_votes,
                    )
            except Exception as error:
                logger.error("[Daily18] retenční úklid hlasů selhal: %s", error)

    @smycka.before_loop
    async def _pockej(self):
        await self.bot.wait_until_ready()

    daily18 = app_commands.Group(
        name="daily18",
        description="Daily posts in age-restricted channels",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @daily18.command(name="status", description="Show configuration and state")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        pool = database_service.pool
        embed = discord.Embed(title="🔞 Denní příspěvky", color=discord.Color.blurple())
        embed.add_field(name="Hodina odeslání", value=f"{HODINA}:00", inline=True)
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
            diagnostics = self._last_diagnostics.get(krmivo.klic)
            radky.append("Poslední diagnostika: " + format_diagnostics(diagnostics))
            embed.add_field(name=krmivo.nadpis, value="\n".join(radky), inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @daily18.command(name="preview", description="Preview one feed without posting")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(feed="Which feed to preview")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="sranda", value="sranda"),
            app_commands.Choice(name="anime", value="anime"),
        ]
    )
    async def preview(self, interaction: Interaction, feed: app_commands.Choice[str]):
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

        prepared = await self._priprav(krmivo, set(), set())
        if prepared is None or prepared.media_key is None:
            diagnostics = prepared.diagnostics if prepared is not None else None
            await interaction.followup.send(
                "Zdroj nevrátil nic použitelného. "
                f"Důvody výběru: {format_diagnostics(diagnostics)}",
                ephemeral=True,
            )
            return

        aktualni_kanal = await self._overeny_kanal(krmivo.kanal_id)
        if (
            interaction.channel_id != krmivo.kanal_id
            or aktualni_kanal is None
            or aktualni_kanal.id != krmivo.kanal_id
        ):
            await interaction.followup.send(
                "Náhled lze zobrazit jen v cílovém 18+ kanálu tohoto feedu.",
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

    @daily18.command(name="post_now", description="Post one feed immediately (test)")
    @app_commands.describe(feed="Which feed to post")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="sranda", value="sranda"),
            app_commands.Choice(name="anime", value="anime"),
        ]
    )
    async def post_now(self, interaction: Interaction, feed: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        krmivo = next((item for item in _krmiva() if item.klic == feed.value), None)
        if krmivo is None:
            return await interaction.followup.send("Neznámé krmivo.", ephemeral=True)
        vysledek = await self.posli(krmivo, rucne=True)
        await interaction.followup.send(f"**{krmivo.nadpis}** → {vysledek}", ephemeral=True)

    @daily18.command(name="pause", description="Pause or resume a feed")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="sranda", value="sranda"),
            app_commands.Choice(name="anime", value="anime"),
        ]
    )
    async def pause(
        self,
        interaction: Interaction,
        feed: app_commands.Choice[str],
        paused: bool,
    ):
        await Daily18Queries.nastav_pauzu(database_service.pool, feed.value, paused)
        await interaction.response.send_message(
            f"**{feed.value}** → {'⏸️ pozastaveno' if paused else '▶️ běží'}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Daily18Cog(bot))
