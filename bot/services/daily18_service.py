# bot/services/daily18_service.py
#
# Zdroje obsahu pro denní příspěvky do 18+ místností.
#
# Tenhle soubor jen shání data. **Rozhodování o tom, co smí ven, tady není** —
# je v `bot/utils/daily18_logic.py`, protože to je jediná část, která se dá
# otestovat bez sítě, a taky jediná, u které by chyba měla skutečné následky.
# Služba filtr volá, ale nezná jeho pravidla a nemůže je obejít.
#
# Co bylo změřeno 2026-08-03 na produkčním serveru
# ------------------------------------------------
# Většina návodů na „free NSFW API" odkazuje na služby, které už nejedou.
# Ověřeno curl dotazem z HomePL:
#
#   danbooru.donmai.us   200, bez klíče, vrací kompletní tagy   ← hlavní zdroj
#   konachan.com         200, bez klíče                         ← záloha
#   yande.re             200, bez klíče                         ← záloha
#   rule34.xxx           „Missing authentication" — nutný klíč
#   gelbooru.com         401 — nutný klíč
#   waifu.pics           doména nerozřešitelná
#   waifu.im             Cloudflare 403 (JS challenge)
#   nekos.life           500
#
# Proto tři booru zdroje a rotace mezi nimi: když jeden vypadne nebo zpřísní
# podmínky (což se očividně děje), zbydou dva.
#
# Danbooru má ještě jednu vlastnost, kvůli které je první v pořadí: nepřihlášeným
# zamlčuje `file_url` asi u 4 % příspěvků (naměřeno na vzorku 300). To není
# chyba, jen to znamená, že se občas musí zkusit další příspěvek — viz `POKUSU`.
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


#: Booru weby chtějí vidět, kdo se ptá. Bez rozumného User-Agent některé
#: odpovídají 403 a jiné rate-limitují mnohem dřív.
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
    """Resolver, který konektoru vrátí pouze předem ověřené veřejné IP."""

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


#: Kolikrát zkusit jiný příspěvek, než to na dané kolo vzdáme.
#:
#: Důvodů k zahození je víc (chybí soubor, zakázaný tag, už jsme ho posílali)
#: a každý sám o sobě je vzácný, dohromady ale ne. Deset pokusů je pod
#: rozlišovací schopností rate limitu a stačí i na sérii smůly.
POKUSU = 10

#: Kolik prošlých kandidátů nejvýš posbírat pro výběr podle naučených afinit.
#: Každá stránka má 40 položek; posuzuje se jich nejvýš ``ANIME_KONTROLA``.
ANIME_MAX_KANDIDATU = 20
ANIME_KONTROLA = 40


class BooruZdroj:
    """Jeden booru web. Rozdíly mezi nimi jsou jen v URL a jménech polí."""

    def __init__(self, jmeno: str, url: str, mapovani: dict[str, str], web: str):
        self.jmeno = jmeno
        self.url = url
        self.mapovani = mapovani
        self.web = web

    def prelozit(self, syrovy: dict[str, Any]) -> dict[str, Any]:
        """Odpověď webu → jednotný tvar, kterému rozumí zbytek bota."""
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


#: Pořadí je záměrné: Danbooru první, protože jeho moderace je z těch tří
#: nejpřísnější a tagy nejúplnější — a na tazích celý filtr stojí.
#:
#: „Kočkoholka dne" opravdu chce kočkoholky: Danbooru nepřihlášeným povolí
#: jen dva tagy, proto `rating:explicit cat_girl`; Konachan a yande.re tag
#: `cat_girl` nemají a používají `nekomimi`. Po stažení se to ještě jednou
#: ověřuje přes ``KOCKOHOLKA_TAGY`` (viz ``je_pouzitelny``).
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
    """Normalizované booru tagy — stejný tvar, jaký se ukládá k postu do DB."""
    return tuple(sorted({tag.strip().casefold() for tag in str(tag_string or "").split() if tag}))


def anime_skore(kandidat: Mapping[str, Any], profile: LearningProfile | None) -> float:
    """Součet naučených afinit allowlistovaných tagů; bez aktivního profilu 0."""
    if profile is None or not profile.is_active_for("anime"):
        return 0.0
    return profile.tag_bonus(anime_tagy(kandidat.get("tagy")))


def vyber_anime_kandidata(
    kandidati: list[dict[str, Any]],
    profile: LearningProfile | None,
    rng: random.Random,
) -> dict[str, Any]:
    """Náhodně mezi kandidáty do 1.0 od nejlepšího skóre (vzor z RedGIFs)."""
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
    """Shání obrázky a videa pro denní příspěvky. Nikdy nevyhazuje ven."""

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
        """Jedna náhodná stránka z jednoho webu. Prázdný seznam při jakékoli potíži."""
        # Náhodná stránka, ne první: jinak by kanál dostával pořád to samé
        # dokola, protože booru řadí od nejnovějšího a za den přibude pár
        # desítek příspěvků.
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
        """Jeden použitelný anime obrázek (kočkoholka), nebo ``None``.

        ``None`` znamená „dnes nic" a je to legitimní výsledek. Radši nic než
        něco neprověřeného — v tomhle kanálu je mlčení levnější než omyl.

        Z první stránky, která něco použitelného vrátí, se posbírá až
        ``ANIME_MAX_KANDIDATU`` prošlých kandidátů. Každý dostane skóre jako
        součet naučených tagových afinit (``profile.tag_bonus``) a vybere se
        náhodně mezi těmi, kdo jsou do 1.0 od nejlepšího — stejný vzor jako
        u RedGIFs. Bez aktivního profilu je skóre všude 0, tedy čistě náhodný
        výběr. Afinita jen řadí kandidáty, kteří už prošli všemi filtry.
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
    # Skuteční lidé (RedGifs)
    # ----------------------------------------------------------------- #
    #
    # Proč ne Reddit, ke kterému to původně mířilo
    # --------------------------------------------
    # Reddit od 2026 pouští k API přes ruční schvalování (Responsible Builder
    # Policy): registrace aplikace sama o sobě přístup nedává, jedna appka na
    # účet, žádná lhůta na vyřízení a osobní projekty jsou podle jejich vlastní
    # dokumentace nejčastěji zamítaná kategorie. Bez schválení vrací
    # `oauth.reddit.com` i obyčejné `.json` endpointy 403 (ověřeno 2026-08-03).
    #
    # RedGifs je pro tenhle účel lepší i nezávisle na tom, že Reddit nejde:
    # NSFW subreddity na něj stejně jen odkazují, takže je to původní zdroj,
    # a hlavně u každého příspěvku hlásí `verified` — odznak, na který RedGifs
    # vyžaduje ověření totožnosti tvůrce. To je jediný signál souhlasu, který
    # je u obsahu se skutečnými lidmi vůbec k dispozici, a Reddit nic
    # srovnatelného nenabízí.
    #
    # Past, na kterou se dá naletět: `/v2/gifs/search` **ignoruje** parametry,
    # když v dotazu chybí `type=g`. Bez něj vrací generický trending feed a
    # vypadá to, jako by filtrování neexistovalo — dotazy `tags=Gay` a
    # `tags=Lesbian` vrátí bajt po bajtu totéž. S `type=g` funguje normálně.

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
        """Dočasný token. Žádná registrace ani klíč — stačí si o něj říct."""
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
    # Zajímavost k příspěvku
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
    # Proč vůbec převádět, když máme video
    # ------------------------------------
    # Discord **nedovolí botovi vložit video do embedu**. Není to o hledání
    # správného pole — server ho zahodí: embed odeslaný s vyplněným `video`
    # se vrátí zpátky jen s `title`, `color` a `type` (ověřeno 2026-08-03).
    #
    # Cesty jsou tedy jen dvě: buď Discordí vlastní embed z odkazu (video hraje,
    # ale nejde do něj nic dopsat), nebo vlastní embed s **obrázkem** — a GIF je
    # obrázek, který se hýbe. Odtud tenhle převod.
    #
    # Platí se za to kvalitou: GIF má 256 barev, žádný zvuk a jen prvních pár
    # vteřin. Za to se dá do rámečku s číslem, kategorií, tvůrcem a zajímavostí.

    #: Postupně horší nastavení. Zkouší se odshora, dokud se výsledek nevejde.
    #:
    #: Naměřeno na skutečném třináctimegovém videu: 6 s / 400 px / 12 fps dá
    #: 9,5 MB, 6 s / 320 px / 10 fps dá 5,2 MB. Delší GIF nemá smysl — deset
    #: vteřin už bylo přes 15 MB a pro pointu stačí začátek.
    GIF_VARIANTY = (
        (6, 400, 12),
        (6, 320, 10),
        (4, 280, 10),
    )

    #: Strop pro hotový GIF. Server unese 100 MB, ale desetimegový GIF se na
    #: mobilu načítá nepříjemně dlouho a kvalitu už to nevrátí.
    GIF_MAX_MB = 9.0

    async def _resolve_redgifs_target(self, url: str) -> _ResolvedRedgifsTarget | None:
        """Časově omezeně ověří URL a vrátí IP určené pro stejný request."""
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
        """Kompatibilní boolean brána pro samostatné validační callery."""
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
        """Stáhne omezené RedGIFs video bez automatických redirectů."""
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
        """Stáhne soubor do paměti. ``None``, když se to nepovede nebo je moc velký.

        Čte se po kusech, ne přes ``content.read(n)``: ta metoda vrací **až** n
        bajtů, ne přesně n, a při prvním pokusu takhle z devatenáctimegového
        videa přišlo 20 kB. Nic nespadlo, jen by se výsledek nedal přehrát.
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
        """Jedno kolo převodu. Blokující — volá se přes vlákno."""
        import subprocess

        class _ImageioFfmpeg(Protocol):
            def get_ffmpeg_exe(self) -> str: ...

        imageio_ffmpeg = cast(_ImageioFfmpeg, import_module("imageio_ffmpeg"))

        gif = mp4.with_suffix(f".{sirka}.gif")
        # Dvouprůchodová paleta: bez `palettegen`/`paletteuse` vypadá GIF
        # z barevného videa jako z devadesátek. Stojí to jeden průchod navíc,
        # což u dvou příspěvků denně nikoho netrápí.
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
        """Video → animovaný GIF, nebo ``None``.

        Zkouší postupně horší nastavení, dokud se výsledek nevejde do
        ``GIF_MAX_MB``. Když se nevejde ani to nejmenší, vrací ``None`` a
        volající pošle statický náhled — pořád je to hezký embed, jen se nehýbe.

        ffmpeg je blokující proces, takže běží ve vlákně. Bez toho by se na dobu
        převodu zastavil celý bot včetně moderace.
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
