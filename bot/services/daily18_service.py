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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aiohttp

from bot.utils.daily18_logic import dedup_klic, je_fakt_vhodny, je_pouzitelny
from bot.utils.daily18_redgifs import (
    RedgifsFeedPolicy,
    RedgifsMedia,
    SelectionDiagnostics,
    serad_pravidla,
    vyber_kandidata,
)

logger = logging.getLogger(__name__)


def _vypada_cesky(text: str) -> bool:
    """Hrubá kontrola, jestli překlad opravdu proběhl.

    Model občas vrátí anglický originál beze změny a tvrdí, že přeložil. Česká
    diakritika je nejlevnější způsob, jak to poznat — věta bez jediného
    háčku a čárky česky skoro nikdy není. Falešný poplach nic nestojí: pošle
    se originál, který je taky pravdivý.
    """
    return any(z in text.lower() for z in "áčďéěíňóřšťúůýž")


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
    ) -> tuple[RedgifsMedia | None, SelectionDiagnostics]:
        """Fetch a policy feed without making content decisions locally."""
        diagnostics = SelectionDiagnostics()
        token = await self._redgifs_token()
        if not token:
            diagnostics.reject("token_failure")
            return None, diagnostics

        raw_ids: set[str] = set()
        for rule in serad_pravidla(policy, rng):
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
                    unique_items, policy, rule, global_seen, rng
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
        if not cesky or not _vypada_cesky(cesky):
            # Model občas vrátí originál beze změny. Anglický fakt je pořád
            # pravdivý, takže se pošle — ale ať je v logu vidět, že jeden
            # kanál bude mít češtinu a druhý ne, a není to náhoda.
            logger.info("[Daily18] překlad se nepovedl, posílám anglicky: %r", text[:60])
            return text[:400]
        return cesky[:400]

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

    def _preved(self, mp4: Path, vteriny: int, sirka: int, fps: int) -> bytes | None:
        """Jedno kolo převodu. Blokující — volá se přes vlákno."""
        import subprocess

        import imageio_ffmpeg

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
                    str(gif),
                ],
                capture_output=True,
                check=True,
                timeout=120,
            )
        except Exception as e:
            logger.warning("[Daily18] ffmpeg selhal (%ss/%spx): %s", vteriny, sirka, e)
            return None
        if not gif.exists():
            return None
        data = gif.read_bytes()
        gif.unlink(missing_ok=True)
        return data

    async def video_na_gif(self, mp4_data: bytes) -> bytes | None:
        """Video → animovaný GIF, nebo ``None``.

        Zkouší postupně horší nastavení, dokud se výsledek nevejde do
        ``GIF_MAX_MB``. Když se nevejde ani to nejmenší, vrací ``None`` a
        volající pošle statický náhled — pořád je to hezký embed, jen se nehýbe.

        ffmpeg je blokující proces, takže běží ve vlákně. Bez toho by se na dobu
        převodu zastavil celý bot včetně moderace.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            mp4 = Path(tmp) / "v.mp4"
            mp4.write_bytes(mp4_data)
            for vteriny, sirka, fps in self.GIF_VARIANTY:
                data = await asyncio.to_thread(self._preved, mp4, vteriny, sirka, fps)
                if data is None:
                    continue
                mb = len(data) / 1048576
                if mb <= self.GIF_MAX_MB:
                    logger.info("[Daily18] GIF %.1f MB (%ss/%spx/%sfps)", mb, vteriny, sirka, fps)
                    return data
                logger.info("[Daily18] GIF %.1f MB je moc, zkouším menší", mb)
        return None
