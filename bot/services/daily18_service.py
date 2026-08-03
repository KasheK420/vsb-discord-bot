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
    # Skuteční lidé (Reddit)
    # ----------------------------------------------------------------- #

    async def _reddit_token(self, client_id: str, secret: str) -> str | None:
        """Application-only OAuth. Token platí hodinu, ale nekešujeme ho —
        denní příspěvek si ho vyžádá jednou za den a složitost by se nevrátila."""
        try:
            sess = await self._sess()
            async with sess.post(
                "https://www.reddit.com/api/v1/access_token",
                data={"grant_type": "client_credentials"},
                auth=aiohttp.BasicAuth(client_id, secret),
            ) as r:
                if r.status != 200:
                    logger.warning("[Daily18] Reddit token: HTTP %s", r.status)
                    return None
                return (await r.json()).get("access_token")
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] Reddit token selhal: %s", e)
            return None

    async def reddit_obrazek(
        self,
        *,
        client_id: str,
        secret: str,
        subreddity: list[str],
        uz_videne: set[str],
    ) -> dict[str, Any] | None:
        """Obrázek z kurátorovaného seznamu subredditů.

        Seznam je vždycky vstup, nikdy ne konstanta v kódu: obsah se skutečnými
        lidmi má být jen z míst, která někdo vědomě schválil. Náhodné hledání
        po Redditu by tuhle vlastnost zrušilo.
        """
        if not (client_id and secret and subreddity):
            return None
        token = await self._reddit_token(client_id, secret)
        if not token:
            return None

        sub = random.choice(subreddity)
        try:
            sess = await self._sess()
            async with sess.get(
                f"https://oauth.reddit.com/r/{sub}/top?t=week&limit=60",
                headers={"Authorization": f"Bearer {token}"},
            ) as r:
                if r.status != 200:
                    logger.warning("[Daily18] r/%s: HTTP %s", sub, r.status)
                    return None
                deti = (await r.json()).get("data", {}).get("children", [])
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            logger.warning("[Daily18] Reddit r/%s selhal: %s", sub, e)
            return None

        random.shuffle(deti)
        for dite in deti:
            d = dite.get("data", {})
            url = d.get("url_overridden_by_dest") or d.get("url") or ""
            # `over_18` musí sedět: kdyby subreddit někdo přenastavil nebo se
            # do výběru dostal crosspost odjinud, tohle je jediná kontrola,
            # kterou Reddit nabízí.
            if not d.get("over_18"):
                continue
            if d.get("stickied") or d.get("is_self"):
                continue
            if not url.lower().startswith("https://"):
                continue
            if not url.lower().split("?")[0].endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
                continue
            klic = dedup_klic("reddit", d.get("id"))
            if klic in uz_videne:
                continue
            return {
                "zdroj": "reddit",
                "id": d.get("id"),
                "soubor": url,
                "odkaz": "https://reddit.com" + (d.get("permalink") or ""),
                "sub": sub,
                "klic": klic,
            }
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
        if self.ai_service is None:
            return None
        try:
            text = await self.ai_service.quick_prompt(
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
