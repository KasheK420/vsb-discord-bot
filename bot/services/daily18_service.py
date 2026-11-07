# bot/services/daily18_service.py
#
# Content sources for the daily posts in the 18+ rooms.
#
# This file only fetches data. **Deciding what may go out does not happen
# here**: it lives in `bot/utils/daily18_logic.py`, because that is the only part
# that can be tested without the network, and also the only one where a bug
# would have real consequences. The service calls the filter, but does not know
# its rules and cannot bypass them.
#
# What was measured on 2026-08-03 on the production server
# --------------------------------------------------------
# Most guides to "free NSFW APIs" point to services that no longer work.
# Verified with curl from the production host:
#
#   danbooru.donmai.us   200, no key, returns complete tags     ← main source
#   konachan.com         200, no key                            ← fallback
#   yande.re             200, no key                            ← fallback
#   rule34.xxx           "Missing authentication": key required
#   gelbooru.com         401: key required
#   waifu.pics           domain does not resolve
#   waifu.im             Cloudflare 403 (JS challenge)
#   nekos.life           500
#
# Hence three booru sources and rotation between them: when one goes down or
# tightens its terms (which evidently happens), two remain.
#
# Danbooru has one more property that matters for its place in the order: for
# anonymous users it hides `file_url` on about 4 % of posts (measured on a
# sample of 300). That is not a bug, it just means another post sometimes has to
# be tried; see `POKUSU`.
from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import socket
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp.abc import ResolveResult

from bot.utils.daily18_facts import DailyFact, vyber_wikimedia_fakt
from bot.utils.daily18_logic import dedup_klic, je_pouzitelny
from bot.utils.daily18_rating import LearningProfile
from bot.utils.daily18_redgifs import (
    REDGIFS_POLICIES,
    RedgifsFeedPolicy,
    RedgifsMedia,
    SelectionDiagnostics,
    is_allowed_redgifs_media_url,
    posud_kandidata,
    serad_pravidla,
    vyber_kandidata,
)
from bot.utils.daily18_submissions import (
    SubmissionSource,
    SubmissionValidation,
    ValidatedSubmission,
)

logger = logging.getLogger(__name__)


#: Booru sites want to see who is asking. Without a sensible User-Agent some
#: answer 403 and others rate-limit much sooner.
USER_AGENT = "VSBDiscordBot/1.0 (https://vsb-discord.cz; Discord bot pro VSB-TUO)"

HTTP_TIMEOUT_S = 20
REDGIFS_DNS_TIMEOUT_S = 3.0
SUBMISSION_INPUT_MAX_BYTES = 64 * 1024 * 1024

_SUBMISSION_MEDIA_HOSTS = {
    "danbooru": ("cdn.donmai.us",),
    "konachan": ("konachan.com",),
    "yandere": ("yande.re",),
}


@dataclass(frozen=True)
class _ResolvedRedgifsTarget:
    hostname: str
    port: int
    addresses: tuple[tuple[int, str], ...]


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolver that returns only pre-validated public IPs to the connector."""

    def __init__(self, target: _ResolvedRedgifsTarget):
        self._target = target

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[ResolveResult]:
        if host.casefold().rstrip(".") != self._target.hostname:
            raise OSError("pinned resolver odmítl jiný hostname")
        return [
            ResolveResult(
                hostname=host,
                host=address,
                port=port or self._target.port,
                family=address_family,
                proto=socket.IPPROTO_TCP,
                flags=socket.AI_NUMERICHOST,
            )
            for address_family, address in self._target.addresses
        ]

    async def close(self) -> None:
        return None


#: How many times to try another post before giving up for this round.
#:
#: There are several reasons to discard one (missing file, forbidden tag, already
#: sent) and each is rare on its own, but not combined. Ten attempts stay below
#: what the rate limit notices and are enough even for a streak of bad luck.
POKUSU = 10

#: Maximum number of accepted candidates to collect for selection by learned
#: affinities. Each page has 40 items; at most ``ANIME_KONTROLA`` are evaluated.
ANIME_MAX_KANDIDATU = 20
ANIME_KONTROLA = 40


class BooruZdroj:
    """One booru site. They differ only in URLs and field names."""

    def __init__(self, jmeno: str, url: str, mapovani: dict[str, str], web: str):
        self.jmeno = jmeno
        self.url = url
        self.mapovani = mapovani
        self.web = web

    def prelozit(self, syrovy: dict[str, Any]) -> dict[str, Any]:
        """Site response → a uniform shape the rest of the bot understands."""
        m = self.mapovani
        return {
            "zdroj": self.jmeno,
            "id": syrovy.get(m["id"]),
            "tagy": syrovy.get(m["tagy"]) or "",
            "rating": syrovy.get(m["rating"]),
            "soubor": syrovy.get(m["soubor"]),
            "banned": bool(syrovy.get(m.get("banned", "___"), False)),
            "deleted": bool(syrovy.get(m.get("deleted", "___"), False)),
            "odkaz": self.web.format(id=syrovy.get(m["id"])),
        }


#: The order is deliberate: Danbooru first, because its moderation is the
#: strictest of the three and its tags the most complete, and the whole filter
#: rests on tags.
#:
#: "Kočkoholka dne" (catgirl of the day) really wants catgirls: Danbooru allows
#: anonymous users only two tags, hence `rating:explicit cat_girl`; Konachan and
#: yande.re lack the `cat_girl` tag and use `nekomimi`. After download it is
#: checked once more via ``KOCKOHOLKA_TAGY`` (see ``je_pouzitelny``).
ZDROJE = [
    BooruZdroj(
        "danbooru",
        "https://danbooru.donmai.us/posts.json?tags=rating%3Aexplicit+cat_girl&limit=40&page={page}",
        {
            "id": "id",
            "tagy": "tag_string",
            "rating": "rating",
            "soubor": "file_url",
            "banned": "is_banned",
            "deleted": "is_deleted",
        },
        "https://danbooru.donmai.us/posts/{id}",
    ),
    BooruZdroj(
        "konachan",
        "https://konachan.com/post.json?tags=rating%3Aexplicit+nekomimi&limit=40&page={page}",
        {"id": "id", "tagy": "tags", "rating": "rating", "soubor": "file_url"},
        "https://konachan.com/post/show/{id}",
    ),
    BooruZdroj(
        "yandere",
        "https://yande.re/post.json?tags=rating%3Aexplicit+nekomimi&limit=40&page={page}",
        {"id": "id", "tagy": "tags", "rating": "rating", "soubor": "file_url"},
        "https://yande.re/post/show/{id}",
    ),
]


def anime_tagy(tag_string: object) -> tuple[str, ...]:
    """Normalized booru tags, in the same shape stored with the post in the DB."""
    return tuple(sorted({tag.strip().casefold() for tag in str(tag_string or "").split() if tag}))


def anime_skore(kandidat: Mapping[str, Any], profile: LearningProfile | None) -> float:
    """Sum of learned affinities of allowlisted tags; 0 without an active profile."""
    if profile is None or not profile.is_active_for("anime"):
        return 0.0
    return profile.tag_bonus(anime_tagy(kandidat.get("tagy")))


def vyber_anime_kandidata(
    kandidati: list[dict[str, Any]],
    profile: LearningProfile | None,
    rng: random.Random,
) -> dict[str, Any]:
    """Random pick among candidates within 1.0 of the best score (RedGIFs pattern)."""
    if not kandidati:
        raise ValueError("výběr anime kandidáta potřebuje aspoň jednoho kandidáta")
    skore = [anime_skore(kandidat, profile) for kandidat in kandidati]
    nejlepsi = max(skore)
    nejlepsi_kandidati = [
        kandidat
        for kandidat, hodnota in zip(kandidati, skore, strict=True)
        if hodnota >= nejlepsi - 1.0
    ]
    return rng.choice(nejlepsi_kandidati)


class Daily18Service:
    """Fetches images and videos for the daily posts. Never raises."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S),
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    # ----------------------------------------------------------------- #
    # Anime (booru)
    # ----------------------------------------------------------------- #

    async def _stahni_stranku(self, zdroj: BooruZdroj) -> list[dict[str, Any]]:
        """One random page from one site. Empty list on any problem."""
        # A random page, not the first: otherwise the channel would get the same
        # thing over and over, because booru sorts newest first and only a few
        # dozen posts are added per day.
        page = random.randint(1, 25)
        try:
            sess = await self._sess()
            async with sess.get(zdroj.url.format(page=page)) as r:
                if r.status != 200:
                    logger.warning("[Daily18] %s vrátil %s", zdroj.jmeno, r.status)
                    return []
                data = await r.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] %s nedostupný: %s", zdroj.jmeno, e)
            return []
        return data if isinstance(data, list) else []

    async def anime_obrazek(
        self,
        uz_videne: set[str],
        *,
        profile: LearningProfile | None = None,
        rng: random.Random | None = None,
    ) -> dict[str, Any] | None:
        """One usable anime image (catgirl), or ``None``.

        ``None`` means "nothing today" and is a legitimate result. Better nothing
        than something unvetted: in this channel silence is cheaper than a mistake.

        From the first page that returns anything usable, up to
        ``ANIME_MAX_KANDIDATU`` accepted candidates are collected. Each gets a
        score equal to the sum of learned tag affinities (``profile.tag_bonus``)
        and the pick is random among those within 1.0 of the best, the same
        pattern as for RedGIFs. Without an active profile every score is 0, i.e.
        a purely random pick. Affinity only ranks candidates that already passed
        every filter.
        """
        nahoda = rng if rng is not None else random.Random()
        poradi = ZDROJE[:]
        nahoda.shuffle(poradi)

        for zdroj in poradi:
            polozky = await self._stahni_stranku(zdroj)
            nahoda.shuffle(polozky)
            kandidati: list[dict[str, Any]] = []
            for syrovy in polozky[:ANIME_KONTROLA]:
                if not isinstance(syrovy, dict):
                    continue
                p = zdroj.prelozit(syrovy)
                klic = dedup_klic(p["zdroj"], p["id"])
                if klic in uz_videne:
                    continue
                duvod = je_pouzitelny(
                    tag_string=p["tagy"],
                    rating=p["rating"],
                    file_url=p["soubor"],
                    banned=p["banned"],
                    deleted=p["deleted"],
                    vyzaduj_kockoholku=True,
                )
                if duvod:
                    logger.debug("[Daily18] %s/%s zahozen: %s", p["zdroj"], p["id"], duvod)
                    continue
                p["klic"] = klic
                kandidati.append(p)
                if len(kandidati) >= ANIME_MAX_KANDIDATU:
                    break
            if kandidati:
                return vyber_anime_kandidata(kandidati, profile, nahoda)
            await asyncio.sleep(0.3)

        logger.warning("[Daily18] žádný použitelný anime obrázek — dnes se nic nepošle")
        return None

    # ----------------------------------------------------------------- #
    # Real people (RedGifs)
    # ----------------------------------------------------------------- #
    #
    # Why not Reddit, which was the original target
    # ---------------------------------------------
    # Since 2026 Reddit grants API access only through manual approval
    # (Responsible Builder Policy): registering an app does not grant access by
    # itself, one app per account, no deadline for a decision, and per their own
    # documentation personal projects are the most frequently rejected category.
    # Without approval, `oauth.reddit.com` and even plain `.json` endpoints
    # return 403 (verified 2026-08-03).
    #
    # RedGifs is better for this purpose regardless of Reddit being unavailable:
    # NSFW subreddits just link to it anyway, so it is the original source, and
    # above all it reports `verified` for each post, a badge for which RedGifs
    # requires verification of the creator's identity. That is the only consent
    # signal available at all for content with real people, and Reddit offers
    # nothing comparable.
    #
    # A trap that is easy to fall into: `/v2/gifs/search` **ignores** parameters
    # when `type=g` is missing from the query. Without it, it returns a generic
    # trending feed and it looks as if filtering did not exist: the queries
    # `tags=Gay` and `tags=Lesbian` return byte-for-byte the same thing. With
    # `type=g` it works normally.

    async def _exact_redgifs(self, source: SubmissionSource) -> dict[str, Any] | None:
        token = await self._redgifs_token()
        if not token:
            return None
        try:
            sess = await self._sess()
            async with sess.get(
                f"https://api.redgifs.com/v2/gifs/{source.source_id}",
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status != 200:
                    return None
                payload = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        raw = payload.get("gif")
        if not isinstance(raw, dict) or str(raw.get("id") or "") != source.source_id:
            return None
        return raw

    async def _exact_anime(self, source: SubmissionSource) -> dict[str, Any] | None:
        providers = {item.jmeno: item for item in ZDROJE}
        provider = providers.get(source.source_kind)
        if provider is None:
            return None
        if source.source_kind == "danbooru":
            url = f"https://danbooru.donmai.us/posts/{source.source_id}.json"
            params = None
        elif source.source_kind == "konachan":
            url = "https://konachan.com/post.json"
            params = {"tags": f"id:{source.source_id}"}
        else:
            url = "https://yande.re/post.json"
            params = {"tags": f"id:{source.source_id}"}
        try:
            sess = await self._sess()
            async with sess.get(url, params=params, headers={"User-Agent": USER_AGENT}) as response:
                if response.status != 200:
                    return None
                payload = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return None
        if isinstance(payload, dict):
            raw = payload
        elif isinstance(payload, list) and payload:
            raw = payload[0]
        else:
            raw = None
        if not isinstance(raw, dict):
            return None
        translated = provider.prelozit(raw)
        if str(translated["id"]) != source.source_id:
            return None
        return translated

    async def over_navrh(
        self,
        source: SubmissionSource,
        *,
        global_seen: set[str],
        max_output_bytes: int,
    ) -> SubmissionValidation:
        """Refetch and validate one submitted identity using all current hard gates."""
        if source.media_key in global_seen:
            return SubmissionValidation(None, "already_seen")
        if source.source_kind == "redgifs":
            raw = await self._exact_redgifs(source)
            if raw is None:
                return SubmissionValidation(None, "source_unavailable")
            policy = REDGIFS_POLICIES.get(source.feed)
            if policy is None:
                return SubmissionValidation(None, "feed_mismatch")
            decisions = [posud_kandidata(raw, policy, rule, global_seen) for rule in policy.rules]
            accepted = next(
                (decision.media for decision in decisions if decision.media is not None), None
            )
            if accepted is None:
                reason = next(
                    (
                        decision.reason
                        for decision in decisions
                        if decision.reason not in {None, "rule_mismatch"}
                    ),
                    "rule_mismatch",
                )
                return SubmissionValidation(None, reason)
            mp4 = await self.stahni_redgifs(
                accepted.video,
                max_bytes=SUBMISSION_INPUT_MAX_BYTES,
            )
            if mp4 is None:
                return SubmissionValidation(None, "media_unavailable")
            rendered = await self.video_na_gif(mp4, max_output_bytes=max_output_bytes)
            if rendered is None or len(rendered) >= max_output_bytes:
                return SubmissionValidation(None, "output_too_large")
            return SubmissionValidation(
                ValidatedSubmission(
                    source=source,
                    media_key=accepted.key,
                    tags=accepted.tags,
                    redgifs=accepted,
                    attachment=rendered,
                    attachment_filename=f"submission-{source.source_id}.gif",
                ),
                None,
            )

        anime = await self._exact_anime(source)
        if anime is None:
            return SubmissionValidation(None, "source_unavailable")
        rating = anime.get("rating")
        if not isinstance(rating, str) or rating not in {"s", "q", "e"}:
            return SubmissionValidation(None, "unsafe_anime")
        reason = je_pouzitelny(
            tag_string=str(anime["tagy"]),
            rating=rating,
            file_url=anime["soubor"],
            banned=bool(anime["banned"]),
            deleted=bool(anime["deleted"]),
            vyzaduj_kockoholku=True,
        )
        if reason is not None:
            return SubmissionValidation(None, "unsafe_anime")
        media_key = dedup_klic(str(anime["zdroj"]), anime["id"])
        if media_key != source.media_key or media_key in global_seen:
            return SubmissionValidation(None, "identity_mismatch")
        body = await self.stahni_submission_media(
            str(anime["soubor"]),
            source_kind=source.source_kind,
            max_bytes=min(SUBMISSION_INPUT_MAX_BYTES, max_output_bytes),
        )
        if body is None:
            return SubmissionValidation(None, "media_unavailable")
        anime["klic"] = media_key
        tags = anime_tagy(anime["tagy"])
        return SubmissionValidation(
            ValidatedSubmission(
                source=source,
                media_key=media_key,
                tags=tags,
                anime=anime,
                attachment=body,
                attachment_filename=f"submission-{source.source_id}.jpg",
            ),
            None,
        )

    async def _redgifs_token(self) -> str | None:
        """Temporary token. No registration or key needed; just ask for one."""
        try:
            sess = await self._sess()
            async with sess.get("https://api.redgifs.com/v2/auth/temporary") as r:
                if r.status != 200:
                    logger.warning("[Daily18] RedGifs token: HTTP %s", r.status)
                    return None
                payload = await r.json()
                if not isinstance(payload, Mapping):
                    logger.warning("[Daily18] RedGifs token: neplatna JSON odpoved")
                    return None
                token = payload.get("token")
                return token if isinstance(token, str) and token else None
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] RedGifs token selhal: %s", e)
            return None

    async def redgifs_video(
        self,
        *,
        policy: RedgifsFeedPolicy,
        global_seen: set[str],
        rng: random.Random,
        profile: LearningProfile | None = None,
    ) -> tuple[RedgifsMedia | None, SelectionDiagnostics]:
        """Fetch a policy feed without making content decisions locally."""
        diagnostics = SelectionDiagnostics()
        token = await self._redgifs_token()
        if not token:
            diagnostics.reject("token_failure")
            return None, diagnostics

        raw_ids: set[str] = set()
        for rule in serad_pravidla(policy, rng, profile=profile):
            pages = [1, 2, 3]
            rng.shuffle(pages)
            for page in pages:
                params = {
                    "type": "g",
                    "order": "trending",
                    "count": "80",
                    "page": str(page),
                    "tags": rule.query,
                }
                try:
                    sess = await self._sess()
                    async with sess.get(
                        "https://api.redgifs.com/v2/gifs/search",
                        params=params,
                        headers={"Authorization": f"Bearer {token}"},
                    ) as response:
                        if response.status != 200:
                            diagnostics.reject(f"http_{response.status}")
                            logger.warning(
                                "[Daily18] RedGifs %r: HTTP %s", rule.query, response.status
                            )
                            return None, diagnostics
                        payload = await response.json()
                except TimeoutError:
                    diagnostics.reject("timeout")
                    logger.warning("[Daily18] RedGifs %r: timeout", rule.query)
                    return None, diagnostics
                except (aiohttp.ClientError, ValueError) as error:
                    diagnostics.reject("invalid_json")
                    logger.warning("[Daily18] RedGifs %r selhal: %s", rule.query, error)
                    return None, diagnostics

                if not isinstance(payload, dict) or not isinstance(payload.get("gifs"), list):
                    diagnostics.reject("invalid_json")
                    logger.warning("[Daily18] RedGifs %r returned invalid data", rule.query)
                    return None, diagnostics

                unique_items = []
                for raw in payload["gifs"]:
                    if not isinstance(raw, dict):
                        diagnostics.reject("invalid_item")
                        continue
                    ident = str(raw.get("id") or "").strip()
                    if ident and ident in raw_ids:
                        diagnostics.reject("duplicate_id")
                        continue
                    if ident:
                        raw_ids.add(ident)
                    unique_items.append(raw)

                media, page_diagnostics = vyber_kandidata(
                    unique_items, policy, rule, global_seen, rng, profile=profile
                )
                diagnostics.rejected.update(page_diagnostics.rejected)
                diagnostics.query = rule.query
                if media is not None:
                    diagnostics.selected_id = media.id
                    return media, diagnostics

        logger.info("[Daily18] RedGifs %r: no eligible result", policy.key)
        return None, diagnostics

    # ----------------------------------------------------------------- #
    # Fun fact for the post
    # ----------------------------------------------------------------- #
    #
    async def fakt(
        self,
        uz_videne: set[str],
        rng: random.Random,
        *,
        today: date | None = None,
    ) -> DailyFact | None:
        """Return one safe Czech Wikimedia event, or ``None`` without a fallback source."""
        day = today or datetime.now(ZoneInfo("Europe/Prague")).date()
        url = f"https://cs.wikipedia.org/api/rest_v1/feed/onthisday/events/{day:%m}/{day:%d}"
        try:
            sess = await self._sess()
            async with sess.get(url, headers={"User-Agent": USER_AGENT}) as response:
                if response.status != 200:
                    logger.debug("[Daily18] Wikimedia fakt: HTTP %s", response.status)
                    return None
                payload = await response.json()
        except (TimeoutError, aiohttp.ClientError, ValueError) as error:
            logger.debug("[Daily18] Wikimedia fakt se nestáhl: %s", error)
            return None

        if not isinstance(payload, dict):
            logger.debug("[Daily18] Wikimedia fakt vrátil neplatný JSON")
            return None
        return vyber_wikimedia_fakt(payload, uz_videne, rng)

    # ----------------------------------------------------------------- #
    # Video → GIF
    # ----------------------------------------------------------------- #
    #
    # Why convert at all when we have a video
    # ---------------------------------------
    # Discord **does not let a bot put a video into an embed**. It is not about
    # finding the right field: the server drops it. An embed sent with `video`
    # filled in comes back with only `title`, `color` and `type` (verified
    # 2026-08-03).
    #
    # So there are only two options: either Discord's own embed from a link (the
    # video plays, but nothing can be added to it), or a custom embed with an
    # **image**, and a GIF is an image that moves. Hence this conversion.
    #
    # The price is quality: a GIF has 256 colors, no sound and only the first few
    # seconds. In exchange it fits into a frame with a number, category, creator
    # and fun fact.

    #: Progressively worse settings. Tried from the top until the result fits.
    #:
    #: Measured on a real 13 MB video: 6 s / 400 px / 12 fps gives 9.5 MB,
    #: 6 s / 320 px / 10 fps gives 5.2 MB. A longer GIF makes no sense: ten
    #: seconds was already over 15 MB, and the start is enough for the point.
    GIF_VARIANTY = (
        (6, 400, 12),
        (6, 320, 10),
        (4, 280, 10),
    )

    #: Cap for the finished GIF. The server accepts 100 MB, but a 10 MB GIF loads
    #: unpleasantly slowly on mobile, and the size does not buy back quality.
    GIF_MAX_MB = 9.0

    async def _resolve_redgifs_target(self, url: str) -> _ResolvedRedgifsTarget | None:
        """Validate the URL with a timeout and return the IPs pinned for that request."""
        if not is_allowed_redgifs_media_url(url):
            return None
        hostname = urlparse(url).hostname
        if hostname is None:
            return None
        hostname = hostname.casefold().rstrip(".")
        try:
            addresses = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    hostname,
                    443,
                    family=socket.AF_UNSPEC,
                    type=socket.SOCK_STREAM,
                    proto=socket.IPPROTO_TCP,
                ),
                timeout=REDGIFS_DNS_TIMEOUT_S,
            )
        except TimeoutError:
            logger.warning("[Daily18] DNS pro RedGIFs médium překročilo timeout")
            return None
        except OSError as error:
            logger.warning("[Daily18] DNS pro RedGIFs médium selhalo: %s", error)
            return None
        if not addresses:
            return None
        try:
            pinned = tuple(
                dict.fromkeys(
                    (address[0], str(ipaddress.ip_address(address[4][0]))) for address in addresses
                )
            )
        except ValueError:
            return None
        if not pinned or not all(
            ipaddress.ip_address(address).is_global for _family, address in pinned
        ):
            return None
        return _ResolvedRedgifsTarget(hostname, 443, pinned)

    async def _redgifs_url_is_safe(self, url: str) -> bool:
        """Backward-compatible boolean gate for standalone validation callers."""
        return await self._resolve_redgifs_target(url) is not None

    @staticmethod
    def _submission_media_url_allowed(url: str, source_kind: str) -> bool:
        allowed = _SUBMISSION_MEDIA_HOSTS.get(source_kind)
        if allowed is None:
            return False
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            return False
        if parsed.scheme != "https" or not hostname or port is not None:
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        hostname = hostname.casefold().rstrip(".")
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            return False
        return any(hostname == root or hostname.endswith(f".{root}") for root in allowed)

    async def _resolve_submission_target(
        self,
        url: str,
        source_kind: str,
    ) -> _ResolvedRedgifsTarget | None:
        if not self._submission_media_url_allowed(url, source_kind):
            return None
        hostname = urlparse(url).hostname
        if hostname is None:
            return None
        hostname = hostname.casefold().rstrip(".")
        try:
            addresses = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    hostname,
                    443,
                    family=socket.AF_UNSPEC,
                    type=socket.SOCK_STREAM,
                    proto=socket.IPPROTO_TCP,
                ),
                timeout=REDGIFS_DNS_TIMEOUT_S,
            )
        except (TimeoutError, OSError):
            return None
        try:
            pinned = tuple(
                dict.fromkeys(
                    (address[0], str(ipaddress.ip_address(address[4][0]))) for address in addresses
                )
            )
        except ValueError:
            return None
        if not pinned or not all(
            ipaddress.ip_address(address).is_global for _family, address in pinned
        ):
            return None
        return _ResolvedRedgifsTarget(hostname, 443, pinned)

    @asynccontextmanager
    async def _submission_session(
        self,
        url: str,
        source_kind: str,
        timeout: aiohttp.ClientTimeout,
    ) -> AsyncIterator[aiohttp.ClientSession | None]:
        target = await self._resolve_submission_target(url, source_kind)
        if target is None:
            yield None
            return
        connector = aiohttp.TCPConnector(resolver=_PinnedResolver(target), use_dns_cache=False)
        async with aiohttp.ClientSession(
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            connector=connector,
        ) as session:
            yield session

    async def stahni_submission_media(
        self,
        url: str,
        *,
        source_kind: str,
        max_bytes: int,
    ) -> bytes | None:
        """Download an allowlisted booru image with pinned DNS and per-hop validation."""
        if max_bytes <= 0:
            return None
        current = url
        timeout = aiohttp.ClientTimeout(connect=5, total=HTTP_TIMEOUT_S)
        try:
            for _hop in range(4):
                async with self._submission_session(current, source_kind, timeout) as session:
                    if session is None:
                        return None
                    async with session.get(current, allow_redirects=False) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                return None
                            current = urljoin(current, location)
                            continue
                        if response.status != 200:
                            return None
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";", 1)[0]
                            .strip()
                            .casefold()
                        )
                        if not content_type.startswith("image/"):
                            return None
                        raw_length = response.headers.get("Content-Length")
                        if raw_length and (int(raw_length) < 0 or int(raw_length) > max_bytes):
                            return None
                        chunks = bytearray()
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            chunks.extend(chunk)
                            if len(chunks) > max_bytes:
                                return None
                        return bytes(chunks)
            return None
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
            return None

    @asynccontextmanager
    async def _redgifs_session(
        self, url: str, timeout: aiohttp.ClientTimeout
    ) -> AsyncIterator[aiohttp.ClientSession | None]:
        target = await self._resolve_redgifs_target(url)
        if target is None:
            yield None
            return
        connector = aiohttp.TCPConnector(
            resolver=_PinnedResolver(target),
            use_dns_cache=False,
        )
        async with aiohttp.ClientSession(
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            connector=connector,
        ) as session:
            yield session

    async def stahni_redgifs(self, url: str, *, max_bytes: int) -> bytes | None:
        """Download a size-limited RedGIFs video without automatic redirects."""
        if max_bytes <= 0:
            return None
        current = url
        timeout = aiohttp.ClientTimeout(connect=5, total=HTTP_TIMEOUT_S)
        try:
            for _hop in range(4):
                async with self._redgifs_session(current, timeout) as sess:
                    if sess is None:
                        logger.warning("[Daily18] odmítnuta URL RedGIFs média: %s", current)
                        return None
                    async with sess.get(
                        current,
                        allow_redirects=False,
                        headers={"Accept": "video/mp4"},
                    ) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                return None
                            current = urljoin(current, location)
                            continue
                        if response.status != 200:
                            return None
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";", 1)[0]
                            .strip()
                            .casefold()
                        )
                        if content_type != "video/mp4":
                            logger.warning("[Daily18] RedGIFs médium má MIME %r", content_type)
                            return None
                        raw_length = response.headers.get("Content-Length")
                        if raw_length:
                            length = int(raw_length)
                            if length < 0 or length > max_bytes:
                                return None
                        chunks = bytearray()
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            chunks.extend(chunk)
                            if len(chunks) > max_bytes:
                                return None
                        return bytes(chunks)
            logger.warning("[Daily18] příliš mnoho redirectů RedGIFs média")
            return None
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as error:
            logger.warning("[Daily18] stažení RedGIFs média selhalo: %s", error)
            return None

    async def stahni(self, url: str, limit_mb: float = 40.0) -> bytes | None:
        """Download a file into memory. ``None`` if it fails or is too large.

        It is read in chunks, not via ``content.read(n)``: that method returns
        **up to** n bytes, not exactly n, and on the first attempt a 19 MB video
        came back as 20 kB that way. Nothing crashed, the result just would not
        play.
        """
        limit_b = int(limit_mb * 1024 * 1024)
        try:
            sess = await self._sess()
            async with sess.head(url) as r:
                velikost = int(r.headers.get("Content-Length") or 0)
            if velikost and velikost > limit_b:
                logger.info("[Daily18] %.1f MB je nad limit %.0f MB", velikost / 1048576, limit_mb)
                return None
            async with sess.get(url) as r:
                if r.status != 200:
                    return None
                kusy = bytearray()
                async for kus in r.content.iter_chunked(64 * 1024):
                    kusy.extend(kus)
                    if len(kusy) > limit_b:
                        return None
            return bytes(kusy)
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] stažení selhalo: %s", e)
            return None

    def _preved(
        self,
        mp4: Path,
        vteriny: int,
        sirka: int,
        fps: int,
        max_output_bytes: int,
    ) -> bytes | None:
        """One conversion round. Blocking; called via a thread."""
        import subprocess

        class _ImageioFfmpeg(Protocol):
            def get_ffmpeg_exe(self) -> str: ...

        imageio_ffmpeg = cast(_ImageioFfmpeg, import_module("imageio_ffmpeg"))

        gif = mp4.with_suffix(f".{sirka}.gif")
        # Two-pass palette: without `palettegen`/`paletteuse` a GIF from a color
        # video looks like it is from the nineties. It costs one extra pass,
        # which nobody minds at two posts a day.
        filtr = (
            f"fps={fps},scale={sirka}:-1:flags=lanczos,"
            "split[a][b];[a]palettegen[p];[b][p]paletteuse"
        )
        try:
            subprocess.run(
                [
                    imageio_ffmpeg.get_ffmpeg_exe(),
                    "-y",
                    "-t",
                    str(vteriny),
                    "-i",
                    str(mp4),
                    "-vf",
                    filtr,
                    "-loop",
                    "0",
                    "-fs",
                    str(max_output_bytes),
                    str(gif),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=45,
            )
        except Exception as e:
            logger.warning("[Daily18] ffmpeg selhal (%ss/%spx): %s", vteriny, sirka, e)
            return None
        if not gif.exists():
            return None
        try:
            if gif.stat().st_size >= max_output_bytes:
                return None
            return gif.read_bytes()
        finally:
            gif.unlink(missing_ok=True)

    async def video_na_gif(self, mp4_data: bytes, *, max_output_bytes: int) -> bytes | None:
        """Video → animated GIF, or ``None``.

        Tries progressively worse settings until the result fits into
        ``GIF_MAX_MB``. If even the smallest does not fit, returns ``None`` and
        the caller sends a static preview: still a nice embed, it just does not
        move.

        ffmpeg is a blocking process, so it runs in a thread. Otherwise the whole
        bot, moderation included, would stall for the duration of the conversion.
        """
        import tempfile

        output_limit = min(max_output_bytes, int(self.GIF_MAX_MB * 1024 * 1024))
        if output_limit <= 0:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "v.mp4"
            mp4.write_bytes(mp4_data)
            for vteriny, sirka, fps in self.GIF_VARIANTY:
                data = await asyncio.to_thread(
                    self._preved,
                    mp4,
                    vteriny,
                    sirka,
                    fps,
                    output_limit,
                )
                if data is None:
                    continue
                mb = len(data) / 1048576
                if len(data) < output_limit:
                    logger.info("[Daily18] GIF %.1f MB (%ss/%spx/%sfps)", mb, vteriny, sirka, fps)
                    return data
                logger.info("[Daily18] GIF %.1f MB je moc, zkouším menší", mb)
        return None
