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
import logging
import random
from typing import Any

import aiohttp

from bot.utils.daily18_logic import dedup_klic, je_pouzitelny

logger = logging.getLogger(__name__)

#: Booru weby chtějí vidět, kdo se ptá. Bez rozumného User-Agent některé
#: odpovídají 403 a jiné rate-limitují mnohem dřív.
USER_AGENT = "VSBDiscordBot/1.0 (Discord bot pro VSB-TUO server)"

HTTP_TIMEOUT_S = 20

#: Kolikrát zkusit jiný příspěvek, než to na dané kolo vzdáme.
#:
#: Důvodů k zahození je víc (chybí soubor, zakázaný tag, už jsme ho posílali)
#: a každý sám o sobě je vzácný, dohromady ale ne. Deset pokusů je pod
#: rozlišovací schopností rate limitu a stačí i na sérii smůly.
POKUSU = 10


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
ZDROJE = [
    BooruZdroj(
        "danbooru",
        "https://danbooru.donmai.us/posts.json?tags=rating%3Aexplicit&limit=40&page={page}",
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
        "https://konachan.com/post.json?tags=rating%3Aexplicit&limit=40&page={page}",
        {"id": "id", "tagy": "tags", "rating": "rating", "soubor": "file_url"},
        "https://konachan.com/post/show/{id}",
    ),
    BooruZdroj(
        "yandere",
        "https://yande.re/post.json?tags=rating%3Aexplicit&limit=40&page={page}",
        {"id": "id", "tagy": "tags", "rating": "rating", "soubor": "file_url"},
        "https://yande.re/post/show/{id}",
    ),
]


class Daily18Service:
    """Shání obrázky a vtipy pro denní příspěvky. Nikdy nevyhazuje ven."""

    def __init__(self, ai_service=None):
        self.ai_service = ai_service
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

    async def anime_obrazek(self, uz_videne: set[str]) -> dict[str, Any] | None:
        """Jeden použitelný anime obrázek, nebo ``None``.

        ``None`` znamená „dnes nic" a je to legitimní výsledek. Radši nic než
        něco neprověřeného — v tomhle kanálu je mlčení levnější než omyl.
        """
        poradi = ZDROJE[:]
        random.shuffle(poradi)

        for zdroj in poradi:
            polozky = await self._stahni_stranku(zdroj)
            random.shuffle(polozky)
            for syrovy in polozky[:POKUSU]:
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
                )
                if duvod:
                    logger.debug("[Daily18] %s/%s zahozen: %s", p["zdroj"], p["id"], duvod)
                    continue
                p["klic"] = klic
                return p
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

    async def _redgifs_token(self) -> str | None:
        """Dočasný token. Žádná registrace ani klíč — stačí si o něj říct."""
        try:
            sess = await self._sess()
            async with sess.get("https://api.redgifs.com/v2/auth/temporary") as r:
                if r.status != 200:
                    logger.warning("[Daily18] RedGifs token: HTTP %s", r.status)
                    return None
                return (await r.json()).get("token")
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] RedGifs token selhal: %s", e)
            return None

    async def redgifs_video(
        self,
        *,
        tagy: list[str],
        uz_videne: set[str],
        jen_overene: bool = True,
    ) -> dict[str, Any] | None:
        """Jedno video z RedGifs podle zadaných kategorií.

        ``jen_overene`` je ve výchozím stavu zapnuté a mělo by zůstat: je to
        jediná kontrola, která u skutečných lidí něco znamená. Ověřených je
        v každé kategorii zhruba čtvrtina až polovina výsledků (naměřeno
        2026-08-03), takže to na denní příspěvek bohatě stačí.

        Seznam kategorií je vstup, ne konstanta v kódu — co se posílá do
        veřejné místnosti, má vybrat člověk.
        """
        if not tagy:
            return None
        token = await self._redgifs_token()
        if not token:
            return None

        tag = random.choice(tagy)
        try:
            sess = await self._sess()
            async with sess.get(
                "https://api.redgifs.com/v2/gifs/search",
                params={
                    # `type=g` je povinný, jinak se zbytek parametrů zahodí.
                    "type": "g",
                    "order": "trending",
                    "count": "80",
                    "page": str(random.randint(1, 5)),
                    "tags": tag,
                },
                headers={"Authorization": f"Bearer {token}"},
            ) as r:
                if r.status != 200:
                    logger.warning("[Daily18] RedGifs %r: HTTP %s", tag, r.status)
                    return None
                polozky = (await r.json()).get("gifs") or []
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] RedGifs %r selhal: %s", tag, e)
            return None

        random.shuffle(polozky)
        for g in polozky:
            if jen_overene and not g.get("verified"):
                continue
            if not g.get("published"):
                continue
            klic = dedup_klic("redgifs", g.get("id"))
            if klic in uz_videne:
                continue
            urls = g.get("urls") or {}
            video = urls.get("hd") or urls.get("sd")
            nahled = urls.get("poster") or urls.get("thumbnail")
            if not video or not str(video).startswith("https://"):
                continue
            return {
                "zdroj": "redgifs",
                "id": g.get("id"),
                "video": video,
                # `sd` je mobilní verze — menší soubor, když se HD nevejde.
                "video_sd": urls.get("sd"),
                "nahled": nahled,
                "autor": g.get("userName") or "?",
                "tag": tag,
                "tagy": g.get("tags") or [],
                "odkaz": f"https://www.redgifs.com/watch/{g.get('id')}",
                "klic": klic,
            }

        logger.info("[Daily18] RedGifs %r: nic nového mezi ověřenými", tag)
        return None

    async def stahni_video(self, p: dict[str, Any], limit_mb: float) -> bytes | None:
        """Stáhne video, aby šlo poslat jako příloha. ``None`` = nepovedlo se.

        Příloha se posílá kvůli vzhledu: odkaz na `.mp4` v textu Discord sice
        přehraje, ale zpráva pak vypadá jako holý odkaz. Nahrané video se
        vykreslí jako přehrávač a dá se k němu přidat embed s popisem, takže
        výsledek vypadá stejně jako u anime.
        --
        Velikost se ověřuje předem přes HEAD a při překročení se sáhne po
        mobilní verzi. Videa jsou od 4 do 50 MB (naměřeno) a stahovat padesát
        megabajtů kvůli tomu, aby se pak upload odmítl, nemá smysl.

        Když cokoli selže, vrací ``None`` a volající pošle jen odkaz — to je
        pořád lepší než nic.
        """
        limit_b = int(limit_mb * 1024 * 1024)
        sess = await self._sess()

        for url in (p.get("video"), p.get("video_sd")):
            if not url:
                continue
            try:
                async with sess.head(url) as r:
                    velikost = int(r.headers.get("Content-Length") or 0)
                if velikost and velikost > limit_b:
                    logger.info(
                        "[Daily18] %s má %.1f MB (limit %.0f) — zkouším menší verzi",
                        url.rsplit("/", 1)[-1],
                        velikost / 1048576,
                        limit_mb,
                    )
                    continue
                async with sess.get(url) as r:
                    if r.status != 200:
                        continue
                    # Po kusech, ne `content.read(n)`: ta metoda vrací **až** n
                    # bajtů, ne přesně n — vrátí, co má zrovna v bufferu. Při
                    # prvním pokusu takhle z pětimegového videa přišlo 20 kB
                    # a Discord by dostal useknutý soubor, který se netváří
                    # jako chyba, jen se nepřehraje.
                    kusy = bytearray()
                    async for kus in r.content.iter_chunked(64 * 1024):
                        kusy.extend(kus)
                        if len(kusy) > limit_b:
                            break
                if len(kusy) > limit_b:
                    logger.info("[Daily18] video přes limit i po stažení, zkouším menší")
                    continue
                return bytes(kusy)
            except (TimeoutError, aiohttp.ClientError, ValueError) as e:
                logger.warning("[Daily18] stažení videa selhalo: %s", e)
                continue
        return None

    # ----------------------------------------------------------------- #
    # Vtip dne
    # ----------------------------------------------------------------- #

    async def vtip(self) -> str | None:
        """Sexuální vtip česky přes Groq.

        Scraping se sem nehodí: české vtipy tohohle druhu nikde ve strojově
        čitelné podobě nejsou a překlad z angličtiny zní jako překlad
        z angličtiny. Model, který už platíme, je levnější i lepší.
        """
        # AI se shání až tady, ne při vytvoření služby.
        #
        # Cogy se načítají dřív, než doběhne inicializace AI, takže hodnota
        # zapamatovaná v konstruktoru je spolehlivě `None` — což se navenek
        # projeví jako „zdroj nevrátil nic použitelného" a vypadá to jako
        # výpadek Groqu, ne jako chyba zapojení. (Přesně tak to 2026-08-03
        # spadlo hned při prvním ostrém běhu.)
        ai = self.ai_service
        if ai is None:
            from bot.utils.ai_helper import get_ai_service

            ai = get_ai_service()
        if ai is None:
            logger.warning("[Daily18] vtip: AI služba není dostupná")
            return None
        try:
            text = await ai.quick_prompt(
                (
                    "Vymysli jeden krátký sprostý vtip česky. Má být vulgární a "
                    "sexuální, protože jde do místnosti pro dospělé, ale nesmí "
                    "být o dětech, o skutečných lidech ani o žádné konkrétní "
                    "menšině. Vrať jen ten vtip, nic víc, bez uvozovek a bez "
                    "úvodu."
                ),
                system_prompt=(
                    "Jsi bavič v soukromém Discordu pro vysokoškoláky. Píšeš "
                    "přirozenou hovorovou češtinou, ne překladem z angličtiny."
                ),
                max_tokens=220,
                temperature=1.0,
                purpose="chat",
                use_cache=False,
            )
        except Exception as e:
            logger.warning("[Daily18] vtip se nepovedl: %s", e)
            return None
        text = (text or "").strip()
        return text[:1500] or None
