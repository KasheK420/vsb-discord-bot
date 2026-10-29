import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from socket import AF_INET, SOCK_STREAM, socket
from zoneinfo import ZoneInfo

import aiohttp
import asyncpg  # type: ignore[import-untyped]
import pytest
import pytest_asyncio
from aiohttp import web

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.services import price_lookup_service as lookup
from bot.services.price_watch_service import PriceWatchService, decode_offer, encode
from bot.utils.price_watch import Offer

pytestmark = pytest.mark.integration
PRAGUE = ZoneInfo("Europe/Prague")
MONSTER_URL = "https://www.kupi.cz/sleva/energeticky-napoj-monster-energy"
KOFOLA_URL = "https://www.kupi.cz/sleva/kofola"


def active_offer(now: datetime, *, url: str = MONSTER_URL) -> Offer:
    today = now.astimezone(PRAGUE).date()
    return Offer(
        "monster" if url == MONSTER_URL else "kofola",
        "Synthetic shop",
        Decimal("26.90"),
        Decimal("0.5"),
        1,
        today - timedelta(days=1),
        today + timedelta(days=3),
        "not_required",
        "Synthetic public offer",
        url,
        "9413950",
        title="Monster" if url == MONSTER_URL else "Kofola",
        variant="assorted",
    )


@dataclass
class SyntheticSource:
    offers: list[Offer] = field(default_factory=list)
    requests: list[tuple[str, str]] = field(default_factory=list)
    status: int = 200
    endpoint: str = ""
    delay: float = 0

    async def handler(self, request: web.Request) -> web.Response:
        self.requests.append((request.query["url"], request.query["locality"]))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status != 200:
            return web.Response(status=self.status, text="PRIVATE-EXCEPTION-BODY")
        return web.json_response(encode(self.offers))

    async def fetch(self, url: str, locality: str) -> list[Offer]:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session,
            session.get(self.endpoint, params={"url": url, "locality": locality}) as response,
        ):
            response.raise_for_status()
            return [decode_offer(item) for item in await response.json()]


@pytest_asyncio.fixture
async def source() -> AsyncIterator[SyntheticSource]:
    """Real loopback HTTP; no calls to Kupi, Discord, or a provider."""
    result = SyntheticSource()
    app = web.Application()
    app.router.add_get("/offers", result.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    with socket(AF_INET, SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        result.endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}/offers"
        await web.SockSite(runner, listener).start()
        try:
            yield result
        finally:
            await runner.cleanup()


async def seed(
    pool: asyncpg.Pool, source: SyntheticSource
) -> tuple[PriceWatchService, dict, datetime]:
    service = PriceWatchService(pool, 1, fetcher=source.fetch)
    await service.setup()
    product = next(p for p in await Q.products(pool, 1) if p["url"] == MONSTER_URL)
    return service, product, await pool.fetchval("SELECT now()")


@pytest.mark.asyncio
async def test_recent_successful_empty_snapshot_is_available_without_source_request(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    await Q.snapshot(clean_db, product["id"], [])

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert result.available and not result.stale
    assert result.offers == []
    assert result.product["id"] == product["id"]
    assert result.checked_at is not None
    assert source.requests == []


@pytest.mark.asyncio
async def test_cached_offers_are_deduplicated_and_rechecked_for_prague_date(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    # At 00:30 Prague the UTC day still differs. Recheck validity in local time.
    local_now = now.astimezone(PRAGUE).replace(hour=0, minute=30, second=0, microsecond=0)
    active = active_offer(local_now)
    expired = replace(active, shop="Expired", valid_to=local_now.date() - timedelta(days=1))
    future = replace(active, shop="Future", valid_from=local_now.date() + timedelta(days=1))
    invalid_price = replace(active, shop="Invalid price", price_czk=Decimal("0"))
    await Q.snapshot(
        clean_db, product["id"], encode([active, active, expired, future, invalid_price])
    )
    await clean_db.execute(
        "UPDATE price_snapshots SET checked_at=$2 WHERE product_id=$1",
        product["id"],
        local_now,
    )

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=local_now)

    assert [offer.shop for offer in result.offers] == ["Synthetic shop"]
    assert result.offers[0].price_czk == Decimal("26.90")
    assert result.checked_at == local_now
    assert result.available and not result.stale
    assert source.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "expired", "error"])
@pytest.mark.parametrize("key,url", [("monster", MONSTER_URL), ("kofola", KOFOLA_URL)])
async def test_lookup_refreshes_only_requested_builtin_without_delivery_or_history(
    clean_db: asyncpg.Pool, source: SyntheticSource, state: str, key: str, url: str
) -> None:
    price_service, _, now = await seed(clean_db, source)
    products = await Q.products(clean_db, 1)
    product = next(p for p in products if p["url"] == url)
    other = next(p for p in products if p["url"] != url)
    await Q.snapshot(clean_db, other["id"], [])
    other_snapshot = await Q.get_snapshot(clean_db, other["id"])
    private = await Q.add_product(clean_db, 1, 42, "Private", url)
    await Q.snapshot(clean_db, private["id"], encode([replace(active_offer(now), shop="Private")]))
    private_snapshot = await Q.get_snapshot(clean_db, private["id"])
    if state != "missing":
        await Q.snapshot(clean_db, product["id"], [])
        if state == "expired":
            await clean_db.execute(
                "UPDATE price_snapshots SET checked_at=$2 WHERE product_id=$1",
                product["id"],
                now - timedelta(hours=6),
            )
        else:
            await Q.source_error(clean_db, product["id"], "OldSourceError")
    offer = active_offer(now, url=url)
    source.offers = [
        offer,
        offer,
        replace(offer, shop="Expired", valid_to=now.date() - timedelta(days=2)),
    ]

    result = await lookup.PriceLookupService(price_service).lookup(key, now=now)

    assert result.product["id"] == product["id"]
    assert result.product["owner_id"] == 0 and result.product["public"]
    assert len(result.offers) == 1 and result.offers[0].price_czk == Decimal("26.90")
    assert result.offers[0].source_url == url
    assert result.available and not result.stale
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["error"] is None
    assert result.checked_at == snapshot["checked_at"]
    assert result.checked_at is not None and result.checked_at.tzinfo is not None
    assert len(snapshot["offers"]) == 2  # successful full source snapshot; filter only for display
    assert source.requests == [(url, "9413950")]
    assert await Q.get_snapshot(clean_db, other["id"]) == other_snapshot
    assert await Q.get_snapshot(clean_db, private["id"]) == private_snapshot
    for table in ("price_subscriptions", "price_daily_prices", "price_deliveries"):
        assert await clean_db.fetchval(f"SELECT count(*) FROM {table}") == 0


@pytest.mark.asyncio
async def test_successful_empty_source_is_available_and_cached(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    service = lookup.PriceLookupService(price_service)

    first = await service.lookup("monster", now=now)
    second = await service.lookup("monster", now=now)

    assert first.available and second.available and not first.stale and not second.stale
    assert first.offers == second.offers == []
    assert first.checked_at == second.checked_at and first.checked_at is not None
    assert source.requests == [(MONSTER_URL, "9413950")]
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["offers"] == [] and snapshot["error"] is None


@pytest.mark.asyncio
async def test_source_failure_preserves_snapshot_and_reports_only_active_stale_offers(
    clean_db: asyncpg.Pool, source: SyntheticSource, caplog: pytest.LogCaptureFixture
) -> None:
    price_service, product, now = await seed(clean_db, source)
    active = active_offer(now)
    expired = replace(active, shop="Expired", valid_to=now.date() - timedelta(days=2))
    await Q.snapshot(clean_db, product["id"], encode([active, expired]))
    checked_at = now - timedelta(hours=7)
    await clean_db.execute(
        "UPDATE price_snapshots SET checked_at=$2 WHERE product_id=$1", product["id"], checked_at
    )
    before = await Q.get_snapshot(clean_db, product["id"])
    source.status = 503

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert not result.available and result.stale
    assert len(result.offers) == 1 and result.offers[0].shop == "Synthetic shop"
    assert result.checked_at == checked_at
    after = await Q.get_snapshot(clean_db, product["id"])
    assert after is not None and before is not None
    assert after["checked_at"] == before["checked_at"] and after["offers"] == before["offers"]
    assert after["error"] == "ClientResponseError"
    assert "ClientResponseError" in caplog.text
    assert "PRIVATE-EXCEPTION-BODY" not in caplog.text and source.endpoint not in caplog.text


@pytest.mark.asyncio
async def test_first_source_failure_has_no_success_timestamp_or_available_empty_result(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    source.status = 503

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert not result.available and result.stale and result.offers == []
    assert result.checked_at is None
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["checked_at"] is None
    assert snapshot["offers"] == [] and snapshot["error"] == "ClientResponseError"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "Monster", "unknown", "monster energy", MONSTER_URL])
async def test_invalid_key_never_creates_a_product_or_contacts_source(
    clean_db: asyncpg.Pool, source: SyntheticSource, key: str
) -> None:
    await Q.ensure_schema(clean_db)
    service = lookup.PriceLookupService(PriceWatchService(clean_db, 1, fetcher=source.fetch))

    with pytest.raises(ValueError):
        await service.lookup(key)

    assert source.requests == []
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing", "private", "custom_public", "hidden", "disabled", "guild", "url"]
)
async def test_ineligible_products_never_leak_or_get_reseeded(
    clean_db: asyncpg.Pool, source: SyntheticSource, case: str
) -> None:
    await Q.ensure_schema(clean_db)
    if case != "missing":
        product = await Q.add_product(
            clean_db,
            2 if case == "guild" else 1,
            42 if case in {"private", "custom_public"} else 0,
            "Private or ineligible",
            f"{MONSTER_URL}/" if case == "url" else MONSTER_URL,
            public=case not in {"private", "hidden"},
        )
        if case == "disabled":
            await clean_db.execute(
                "UPDATE price_products SET enabled=false WHERE id=$1", product["id"]
            )
        await Q.snapshot(clean_db, product["id"], [{"private": "do not expose"}])
    service = lookup.PriceLookupService(PriceWatchService(clean_db, 1, fetcher=source.fetch))

    with pytest.raises(ValueError):
        await service.lookup("monster")

    assert source.requests == []
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == (case != "missing")
    assert await clean_db.fetchval("SELECT count(*) FROM price_deliveries") == 0


@pytest.mark.asyncio
async def test_disabled_setting_prevents_source_or_snapshot_mutation(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    price_service.settings_provider = lambda: {"enabled": False}

    with pytest.raises(ValueError):
        await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert source.requests == []
    assert await Q.get_snapshot(clean_db, product["id"]) is None


@pytest.mark.asyncio
async def test_concurrent_lookup_shares_one_successful_source_read(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, _, now = await seed(clean_db, source)
    source.offers = [active_offer(now)]
    source.delay = 0.02
    service = lookup.PriceLookupService(price_service)

    results = await asyncio.gather(*(service.lookup("monster", now=now) for _ in range(8)))

    assert all(
        result.available and not result.stale and len(result.offers) == 1 for result in results
    )
    assert len({result.checked_at for result in results}) == 1
    assert source.requests == [(MONSTER_URL, "9413950")]


@pytest.mark.asyncio
async def test_failure_backoff_coalesces_waiters_then_retries_after_monotonic_deadline(
    clean_db: asyncpg.Pool, source: SyntheticSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    price_service, _, now = await seed(clean_db, source)
    clock = [1000.0]
    monkeypatch.setattr(lookup, "monotonic", lambda: clock[0])
    source.status = 503
    source.delay = 0.02
    service = lookup.PriceLookupService(price_service)

    failed = await asyncio.gather(*(service.lookup("monster", now=now) for _ in range(8)))

    assert all(
        not result.available and result.stale and result.checked_at is None for result in failed
    )
    assert source.requests == [(MONSTER_URL, "9413950")]
    clock[0] += 59.9
    # Wall-clock changes must not bypass the source failure backoff.
    blocked = await service.lookup("monster", now=now + timedelta(hours=12))
    assert not blocked.available and len(source.requests) == 1
    clock[0] += 0.2
    source.status = 200
    source.offers = [active_offer(now)]
    recovered = await service.lookup("monster", now=now)
    assert recovered.available and not recovered.stale and len(recovered.offers) == 1
    assert recovered.checked_at is not None
    assert len(source.requests) == 2


@pytest.mark.asyncio
async def test_cancellation_propagates_without_creating_an_error_snapshot(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)

    async def cancelled(url: str, locality: str) -> list[Offer]:
        raise asyncio.CancelledError

    price_service.fetcher = cancelled
    service = lookup.PriceLookupService(price_service)
    with pytest.raises(asyncio.CancelledError):
        await service.lookup("monster", now=now)
    assert await Q.get_snapshot(clean_db, product["id"]) is None
    price_service.fetcher = source.fetch
    assert (await service.lookup("monster", now=now)).available


@pytest.mark.asyncio
async def test_injected_fetcher_is_bounded_and_timed_out_as_unavailable(
    clean_db: asyncpg.Pool, source: SyntheticSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    price_service, product, now = await seed(clean_db, source)

    async def stalled(url: str, locality: str) -> list[Offer]:
        await asyncio.Event().wait()
        return []

    price_service.fetcher = stalled
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_SECONDS", 0.01)
    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)
    assert not result.available and result.stale
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["error"] == "TimeoutError"


@pytest.mark.asyncio
@pytest.mark.parametrize("interval,expected_requests", [(1, 1), (24, 0)])
async def test_cache_age_uses_configured_refresh_interval(
    clean_db: asyncpg.Pool, source: SyntheticSource, interval: int, expected_requests: int
) -> None:
    price_service, product, now = await seed(clean_db, source)
    price_service.settings_provider = lambda: {"interval_hours": interval}
    await Q.snapshot(clean_db, product["id"], [])
    await clean_db.execute(
        "UPDATE price_snapshots SET checked_at=$2 WHERE product_id=$1",
        product["id"],
        now - timedelta(hours=2),
    )

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert result.available and not result.stale
    assert len(source.requests) == expected_requests


@pytest.mark.asyncio
async def test_failure_backoff_for_one_builtin_does_not_block_other_builtin(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, _, now = await seed(clean_db, source)
    service = lookup.PriceLookupService(price_service)
    source.status = 503
    assert not (await service.lookup("monster", now=now)).available
    source.status = 200
    source.offers = [active_offer(now, url=KOFOLA_URL)]

    kofola = await service.lookup("kofola", now=now)
    monster = await service.lookup("monster", now=now)

    assert kofola.available and len(kofola.offers) == 1
    assert not monster.available and monster.offers == []
    assert source.requests == [(MONSTER_URL, "9413950"), (KOFOLA_URL, "9413950")]


@pytest.mark.asyncio
async def test_lookup_uses_existing_default_source_when_fetcher_is_not_injected(
    clean_db: asyncpg.Pool, source: SyntheticSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.services import price_source

    price_service, _, now = await seed(clean_db, source)
    price_service.fetcher = None
    monkeypatch.setattr(price_source, "fetch_offers", source.fetch)
    source.offers = [active_offer(now)]

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert result.available and len(result.offers) == 1
    assert source.requests == [(MONSTER_URL, "9413950")]


@pytest.mark.asyncio
async def test_exception_message_is_absent_from_logs_and_persisted_error(
    clean_db: asyncpg.Pool, source: SyntheticSource, caplog: pytest.LogCaptureFixture
) -> None:
    price_service, product, now = await seed(clean_db, source)

    async def sensitive_failure(url: str, locality: str) -> list[Offer]:
        raise RuntimeError("PRIVATE-SOURCE-RESPONSE-MUST-NOT-LEAK")

    price_service.fetcher = sensitive_failure
    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert not result.available
    assert "PRIVATE-SOURCE-RESPONSE-MUST-NOT-LEAK" not in caplog.text
    assert "RuntimeError" in caplog.text
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["error"] == "RuntimeError"


@pytest.mark.asyncio
async def test_locality_change_refreshes_recent_nonempty_snapshot(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    old_offer = active_offer(now)
    await Q.snapshot(clean_db, product["id"], encode([old_offer]))
    price_service.settings_provider = lambda: {"locality": "9413951"}
    source.offers = [replace(old_offer, locality="9413951", shop="New locality")]

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert result.available and not result.stale
    assert [(offer.shop, offer.locality) for offer in result.offers] == [
        ("New locality", "9413951")
    ]
    assert source.requests == [(MONSTER_URL, "9413951")]
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["offers"][0]["locality"] == "9413951"


@pytest.mark.asyncio
async def test_wrong_locality_cached_offers_are_absent_from_failure_and_backoff_fallback(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    old_offer = active_offer(now)
    current_offer = replace(old_offer, locality="9413951", shop="Current locality")
    await Q.snapshot(clean_db, product["id"], encode([old_offer, current_offer]))
    before = await Q.get_snapshot(clean_db, product["id"])
    price_service.settings_provider = lambda: {"locality": "9413951"}
    source.status = 503
    service = lookup.PriceLookupService(price_service)

    first = await service.lookup("monster", now=now)
    second = await service.lookup("monster", now=now)

    for result in (first, second):
        assert not result.available and result.stale
        assert [(offer.shop, offer.locality) for offer in result.offers] == [
            ("Current locality", "9413951")
        ]
    assert source.requests == [(MONSTER_URL, "9413951")]
    after = await Q.get_snapshot(clean_db, product["id"])
    assert before is not None and after is not None
    assert after["offers"] == before["offers"] and after["checked_at"] == before["checked_at"]
    assert after["error"] == "ClientResponseError"


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_success", [False, True])
async def test_source_response_with_any_wrong_locality_is_rejected_without_overwriting_success(
    clean_db: asyncpg.Pool, source: SyntheticSource, prior_success: bool
) -> None:
    price_service, product, now = await seed(clean_db, source)
    offer = active_offer(now)
    if prior_success:
        await Q.snapshot(clean_db, product["id"], encode([replace(offer, shop="Prior success")]))
        await clean_db.execute(
            "UPDATE price_snapshots SET checked_at=$2 WHERE product_id=$1",
            product["id"],
            now - timedelta(hours=7),
        )
    before = await Q.get_snapshot(clean_db, product["id"])
    source.offers = [offer, replace(offer, locality="9413999", shop="Wrong locality")]

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert not result.available and result.stale
    assert [offer.shop for offer in result.offers] == (["Prior success"] if prior_success else [])
    after = await Q.get_snapshot(clean_db, product["id"])
    assert after is not None and after["error"] == "PriceSourceError"
    if before is None:
        assert after["offers"] == [] and after["checked_at"] is None
    else:
        assert after["offers"] == before["offers"] and after["checked_at"] == before["checked_at"]
    assert source.requests == [(MONSTER_URL, "9413950")]


@pytest.mark.asyncio
async def test_recent_empty_snapshot_keeps_ttl_when_locality_metadata_is_unavailable(
    clean_db: asyncpg.Pool, source: SyntheticSource
) -> None:
    price_service, product, now = await seed(clean_db, source)
    await Q.snapshot(clean_db, product["id"], [])
    price_service.settings_provider = lambda: {"locality": "9413951"}

    result = await lookup.PriceLookupService(price_service).lookup("monster", now=now)

    assert result.available and not result.stale and result.offers == []
    assert source.requests == []
