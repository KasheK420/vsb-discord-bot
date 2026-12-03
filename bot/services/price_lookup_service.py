"""Read public built-in prices without creating watches or claiming deliveries."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.database.queries.price_watch_queries import Row
from bot.services.price_source import PriceSourceError
from bot.services.price_watch_service import (
    BUILTINS,
    PRAGUE,
    PriceWatchService,
    decode_offer,
    encode,
)
from bot.utils.price_watch import Offer, offer_key

logger = logging.getLogger(__name__)
BUILTIN_URLS = {title.casefold(): url for title, url in BUILTINS}
LOOKUP_TIMEOUT_SECONDS = 30
FAILURE_BACKOFF_SECONDS = 60


@dataclass(frozen=True)
class PriceLookup:
    product: Row
    offers: list[Offer]
    checked_at: datetime | None
    available: bool
    stale: bool


def _active(offers: list[Offer], today: date) -> list[Offer]:
    return list(
        {
            offer_key(offer): offer
            for offer in offers
            if offer.valid_from <= today <= offer.valid_to
            and offer.price_czk.is_finite()
            and offer.price_czk > 0
        }.values()
    )


class PriceLookupService:
    """Cached, rate-limited read access to the built-in Monster/Kofola offers."""

    def __init__(self, price_service: PriceWatchService) -> None:
        self.price_service = price_service
        self._locks = {key: asyncio.Lock() for key in BUILTIN_URLS}
        self._retry_at: dict[str, float] = {}

    async def lookup(self, key: str, *, now: datetime | None = None) -> PriceLookup:
        if key not in BUILTIN_URLS:
            raise ValueError("Neznámý vestavěný produkt.")
        async with self._locks[key]:
            cfg = self.price_service.settings()
            if not cfg["enabled"]:
                raise ValueError("Hlídače jsou vypnuté.")
            locality = str(cfg["locality"])
            pool = self.price_service.pool
            row = await pool.fetchrow(
                """SELECT id,guild_id,owner_id,title,url,public,enabled FROM price_products
                WHERE guild_id=$1 AND owner_id=0 AND public AND enabled AND url=$2""",
                self.price_service.guild_id,
                BUILTIN_URLS[key],
            )
            if row is None:
                raise ValueError("Vestavěný veřejný produkt není dostupný.")
            product = dict(row)
            current = now or datetime.now(PRAGUE)
            if current.tzinfo is None:
                current = current.replace(tzinfo=PRAGUE)
            today = current.astimezone(PRAGUE).date()
            snapshot = await Q.get_snapshot(pool, product["id"])
            checked_at = snapshot["checked_at"] if snapshot else None
            cached: list[Offer] = []
            valid_cache = False
            if snapshot and checked_at is not None:
                try:
                    decoded = [decode_offer(value) for value in snapshot["offers"]]
                    cached = _active(
                        [offer for offer in decoded if offer.locality == locality], today
                    )
                    # Empty snapshots have no locality metadata; retain their
                    # existing TTL until the normal source refresh.
                    valid_cache = all(offer.locality == locality for offer in decoded)
                except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    logger.warning("Price lookup cache invalid: %s", type(exc).__name__)
            if (
                valid_cache
                and snapshot is not None
                and checked_at is not None
                and not snapshot["error"]
                and current - checked_at < timedelta(hours=cfg["interval_hours"])
            ):
                return PriceLookup(product, cached, checked_at, available=True, stale=False)
            if monotonic() < self._retry_at.get(key, 0):
                return PriceLookup(product, cached, checked_at, available=False, stale=True)
            fetcher = self.price_service.fetcher
            if fetcher is None:
                from bot.services.price_source import fetch_offers

                fetcher = fetch_offers
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT_SECONDS):
                    offers = await fetcher(product["url"], locality)
                    if any(offer.locality != locality for offer in offers):
                        raise PriceSourceError("Price source returned a different locality")
                    offers = list({offer_key(offer): offer for offer in offers}.values())
                await Q.snapshot(pool, product["id"], encode(offers))
            except Exception as exc:
                self._retry_at[key] = monotonic() + FAILURE_BACKOFF_SECONDS
                logger.warning("Price lookup source failed: %s", type(exc).__name__)
                await Q.source_error(pool, product["id"], type(exc).__name__)
                return PriceLookup(product, cached, checked_at, available=False, stale=True)
            self._retry_at.pop(key, None)
            # Q.snapshot uses PostgreSQL's clock. Report that real source-check
            # timestamp, including when a caller supplies a test or display clock.
            saved = await Q.get_snapshot(pool, product["id"])
            checked_at = saved["checked_at"] if saved else None
            return PriceLookup(
                product, _active(offers, today), checked_at, available=True, stale=False
            )
