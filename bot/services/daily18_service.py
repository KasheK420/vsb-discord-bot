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

from bot.utils.daily18_logic import dedup_klic, je_fakt_vhodny, je_pouzitelny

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
    """Shání obrázky a videa pro denní příspěvky. Nikdy nevyhazuje ven."""

    def __init__(self):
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

    # ----------------------------------------------------------------- #
    # Zajímavost k příspěvku
    # ----------------------------------------------------------------- #
    #
    # České API na fakty ani vtipy neexistuje (ověřeno 2026-08-03):
    #
    #   uselessfacts.jsph.pl  umí `en` a `de`; u `language=cs` tiše vrátí
    #                         anglický text a v poli `language` má `en`
    #   v2.jokeapi.dev        česky umí, ale má **dva** české vtipy — na denní
    #                         příspěvek nepoužitelné, opakovalo by se to obden
    #   numbersapi.com        přes https nevrací nic (je jen na http)
    #
    # Fakt se proto bere anglicky a překládá. Překlad je něco jiného než
    # vymýšlení: obsah je skutečný a model jen mění jazyk, což zvládá
    # spolehlivě. Když překlad selže, pošle se anglický originál — pořád je to
    # pravdivá věta, jen v cizím jazyce.

    FAKT_URL = "https://uselessfacts.jsph.pl/api/v2/facts/random?language=en"

    async def fakt(self) -> str | None:
        """Jedna zajímavost česky, nebo ``None``.

        ``None`` znamená, že se řádek se zajímavostí prostě neukáže. Příspěvek
        kvůli tomu nepadá — je to ozdoba, ne obsah.
        """
        # Několik pokusů: API vrací i pochmurná témata (vraždy, nemoci) a ta
        # se pod vtipné porno nehodí. Zajímavost je ozdoba, takže zahodit devět
        # z deseti nic nestojí — a když se netrefí ani jednou, řádek se prostě
        # neukáže.
        text = ""
        for _ in range(5):
            try:
                sess = await self._sess()
                async with sess.get(self.FAKT_URL) as r:
                    if r.status != 200:
                        return None
                    kandidat = (((await r.json(content_type=None)) or {}).get("text") or "").strip()
            except (TimeoutError, aiohttp.ClientError, ValueError) as e:
                logger.debug("[Daily18] fakt se nestáhl: %s", e)
                return None
            if je_fakt_vhodny(kandidat):
                text = kandidat
                break
            logger.debug("[Daily18] zajímavost zahozena jako nevhodná: %r", kandidat[:60])

        if not text:
            return None

        from bot.utils.ai_helper import get_ai_service

        ai = get_ai_service()
        if ai is None:
            return text[:400]
        try:
            cesky = await ai.quick_prompt(
                f"Přelož do češtiny. Vrať jen překlad, nic jiného:\n\n{text}",
                system_prompt=(
                    "Jsi překladatel. Překládáš přesně a přirozenou češtinou. "
                    "Nepřidáváš komentáře ani uvozovky."
                ),
                max_tokens=200,
                temperature=0.2,
                purpose="chat",
                respect_input_language=False,
            )
        except Exception as e:
            logger.debug("[Daily18] překlad faktu selhal: %s", e)
            return text[:400]
        cesky = (cesky or "").strip()
        return (cesky or text)[:400]
