"""User-approved drink GIFs only; never let a fresh search inject unrelated media."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterable
from typing import Protocol
from urllib.parse import urlsplit

import discord

from bot.services.price_watch_service import Notification

MONSTER_GIFS = (
    "https://static.klipy.com/ii/935d7ab9d8c6202580a668421940ec81/d0/73/TIzAoxQS.gif",
    "https://static.klipy.com/ii/4493325008d34b7bf8cd6813cd5c1619/7b/f9/CkyiazNOhJ6c07VAU.gif",
    "https://static.klipy.com/ii/d6b0ce929193df3c242ac34b5654d2ce/24/3b/DB8gbA3g.gif",
)
KOFOLA_GIFS = (
    "https://static.klipy.com/ii/40242aa776a8322b6e7934df737fa2a6/01/42/auHvcOdw.gif",
    "https://static.klipy.com/ii/4e7bea9f7a3371424e6c16ebc93252fe/98/80/TnOBA6DAOwqfg.gif",
)
GIF_LOOKUP_TIMEOUT_S = 3.0


class CuratedGifClient(Protocol):
    async def curated_gif(self, candidates: tuple[str, ...]) -> str | None: ...


async def add_price_gif(
    embed: discord.Embed, notes: Iterable[Notification], client: CuratedGifClient
) -> None:
    """Best-effort one thumbnail, based only on the offers actually being sent."""
    brands = set()
    for note in notes:
        parsed_url = urlsplit(note.offer.source_url)
        if parsed_url.hostname != "www.kupi.cz" or not parsed_url.path.startswith("/sleva/"):
            continue
        slug = parsed_url.path.removeprefix("/sleva/")
        if "monster-energy" in slug:
            brands.add("monster")
        elif slug == "kofola" or slug.startswith("kofola-"):
            brands.add("kofola")
    if not brands:
        return
    brand = random.choice(sorted(brands))
    candidates = MONSTER_GIFS if brand == "monster" else KOFOLA_GIFS
    try:
        url = await asyncio.wait_for(client.curated_gif(candidates), timeout=GIF_LOOKUP_TIMEOUT_S)
        if url in candidates:
            embed.set_thumbnail(url=url)
    except Exception:
        # No image is still a successful price notification; propagate cancellation.
        return
