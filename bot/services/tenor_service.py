# bot/services/tenor_service.py
from __future__ import annotations

import logging
import random
import time
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

# Po 401/403 nemá smysl klíč zkoušet u každé uvítací zprávy znovu: Google
# vrací Forbidden deterministicky, dokud někdo klíč nevymění. Šest hodin je
# kompromis mezi „po opravě se chytne sám" a „nespamuje logy ani API".
_AUTH_DEAD_S = 6 * 3600


class TenorClient:
    """
    Minimal Tenor API v2 client for GIF search.
    Docs: https://tenor.com/gifapi/documentation
    """

    BASE_URL = "https://tenor.googleapis.com/v2"

    def __init__(
        self,
        api_key: str,
        *,
        locale: str = "en_US",
        content_filter: str = "medium",  # off|low|medium|high
        media_types: str = "gif,tinygif",
    ):
        self.api_key = api_key.strip()
        self.locale = locale
        self.content_filter = content_filter
        self.media_types = media_types
        # monotonic čas, do kterého je klíč prohlášený za mrtvý (401/403).
        self._dead_until = 0.0

    @property
    def is_enabled(self) -> bool:
        return bool(self.api_key) and time.monotonic() >= self._dead_until

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.BASE_URL}{path}"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=8) as resp:
                resp.raise_for_status()
                return await resp.json()

    async def search_gifs(
        self,
        query: str,
        *,
        limit: int = 8,
        randomize: bool = True,
    ) -> list[str]:
        """
        Returns a list of GIF URLs (prefer full gif, fallback tinygif).
        """
        if not self.is_enabled:
            return []

        params = {
            "key": self.api_key,
            "q": query,
            "limit": limit,
            "random": "true" if randomize else "false",
            "locale": self.locale,
            "contentfilter": self.content_filter,
            "media_filter": self.media_types,  # comma-separated
        }

        try:
            data = await self._get("/search", params)
        except aiohttp.ClientResponseError as e:
            # Bez `e` v hlášce: aiohttp do ní dává celé URL včetně API klíče
            # a to končilo v docker logs.
            if e.status in (401, 403):
                self._dead_until = time.monotonic() + _AUTH_DEAD_S
                logger.warning(
                    "Tenor API vrací %s — klíč TENOR_API_KEY je neplatný nebo nemá "
                    "povolené Tenor API. GIFy se na 6 h vypínají; oprava = nový klíč "
                    "v Google Cloud Console a restart bota.",
                    e.status,
                )
            else:
                logger.warning("Tenor search failed for '%s': HTTP %s", query, e.status)
            return []
        except Exception as e:
            logger.warning(f"Tenor search failed for '{query}': {type(e).__name__}: {e}")
            return []

        out: list[str] = []
        for item in data.get("results", []):
            media = item.get("media_formats") or {}
            url = None
            if "gif" in media and media["gif"].get("url"):
                url = media["gif"]["url"]
            elif "tinygif" in media and media["tinygif"].get("url"):
                url = media["tinygif"]["url"]
            if url:
                out.append(url)

        if randomize and out:
            random.shuffle(out)
        return out

    async def best_gif(self, query: str) -> str | None:
        hits = await self.search_gifs(query, limit=6, randomize=True)
        return hits[0] if hits else None
