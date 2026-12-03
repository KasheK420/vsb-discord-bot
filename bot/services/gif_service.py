"""GIF search client (KLIPY, Tenor v2 compatible) and curated-GIF checks."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger(__name__)

# After a 401/403 there is no point retrying the key on every welcome message: the
# server returns Forbidden deterministically until someone replaces the key. Six hours
# is a compromise between "recovers by itself after a fix" and "does not spam logs or the API".
_AUTH_DEAD_S = 6 * 3600


def _curated_media_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.netloc == "static.klipy.com"
            and parsed.path.startswith("/ii/")
            and parsed.path.endswith(".gif")
            and not parsed.query
            and not parsed.fragment
            and not any(ord(char) <= 32 for char in url)
        )
    except ValueError:
        return False


class GifClient:
    """
    Minimal GIF search client for KLIPY (Tenor v2 compatible API).

    KLIPY is a drop-in replacement for Tenor: same endpoints, parameters and response
    shape (results[].media_formats.gif/tinygif.url), verified against the
    live API on 2026-07-30. Docs: https://docs.klipy.com, https://klipy.com/migrate
    """

    BASE_URL = "https://api.klipy.com/v2"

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
        # Monotonic time until which the key is considered dead (401/403).
        self._dead_until = 0.0

    @property
    def is_enabled(self) -> bool:
        return bool(self.api_key) and time.monotonic() >= self._dead_until

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.BASE_URL}{path}"
        async with (
            aiohttp.ClientSession() as session,
            session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=8)) as resp,
        ):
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
            # No `e` in the message: aiohttp puts the full URL, including the API key,
            # into it, and that ended up in docker logs.
            if e.status in (401, 403):
                self._dead_until = time.monotonic() + _AUTH_DEAD_S
                logger.warning(
                    "KLIPY API vrací %s — klíč KLIPY_API_KEY je neplatný. GIFy se "
                    "na 6 h vypínají; oprava = platný klíč v Partner Panelu "
                    "klipy.com a restart bota.",
                    e.status,
                )
            else:
                logger.warning("GIF search failed for '%s': HTTP %s", query, e.status)
            return []
        except Exception as e:
            logger.warning("GIF search failed for '%s': %s", query, type(e).__name__)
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

    async def curated_gif(self, candidates: tuple[str, ...]) -> str | None:
        """Random approved media via this service, or no image if unavailable.

        The caller supplies a reviewed pool, not arbitrary search results.
        Check the public CDN without key-bearing query parameters or redirects;
        never download/rehost the GIF. A failure does not block the message.
        """
        if not self.is_enabled:
            return None
        pool = tuple(url for url in candidates if _curated_media_url(url))
        if not pool:
            return None
        url = random.choice(pool)
        try:
            async with asyncio.timeout(2.5):
                async with (
                    aiohttp.ClientSession() as session,
                    session.head(
                        url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=2.5)
                    ) as response,
                ):
                    mime = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if response.status == 200 and mime == "image/gif":
                        return url
        except Exception as error:
            logger.debug("Curated GIF unavailable: %s", type(error).__name__)
        return None


#: Backward compatibility for older imports; new code uses GifClient.
TenorClient = GifClient
