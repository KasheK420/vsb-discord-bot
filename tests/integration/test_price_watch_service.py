from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.services.price_watch_service import PriceWatchService
from bot.utils.price_watch import Offer

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_refresh_observes_only_fresh_active_offers_and_keeps_stale_snapshot(clean_db):
    today = date(2026, 10, 29)
    offer = Offer(
        "monster",
        "Ratio",
        Decimal("26.90"),
        Decimal(".5"),
        1,
        today,
        date(2026, 11, 3),
        "not_required",
        "plech",
        "https://www.kupi.cz/sleva/energeticky-napoj-monster-energy",
        "9413950",
        title="Monster",
        variant="assorted",
    )

    async def fetch(url, locality):
        return [offer, offer] if "monster" in url else []

    service = PriceWatchService(clean_db, 1, fetcher=fetch)
    await service.setup()
    now = datetime(2026, 10, 29, 10, tzinfo=ZoneInfo("Europe/Prague"))
    notifications = await service.refresh(now=now)
    assert len(notifications) == 1
    assert notifications[0].recipient_id == 0
    assert await clean_db.fetchval("SELECT count(*) FROM price_daily_prices") == 1
    p = notifications[0].product

    async def broken(url, locality):
        raise RuntimeError("source unavailable")

    service.fetcher = broken
    assert await service.refresh(now=now) == []
    snapshot = await Q.get_snapshot(clean_db, p["id"])
    assert snapshot["error"] and len(snapshot["offers"]) == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_daily_prices") == 1


@pytest.mark.asyncio
async def test_second_digest_can_deliver_offers_omitted_from_first(clean_db):
    from types import SimpleNamespace

    from bot.cogs.price_watch_cog import PriceWatchCog
    from bot.services.price_watch_service import Notification

    await Q.ensure_schema(clean_db)
    product = await Q.add_product(
        clean_db, 1, 0, "Monster", "https://www.kupi.cz/sleva/monster", public=True
    )
    messages = []

    async def send(**kwargs):
        messages.append(kwargs)
        return SimpleNamespace(id=100 + len(messages))

    async def target(_):
        return SimpleNamespace(id=22, send=send)

    async def quip():
        return "Akce."

    cog = PriceWatchCog(SimpleNamespace(config=SimpleNamespace(guild_id=1)))
    cog.service = PriceWatchService(clean_db, 1)
    cog._target = target
    cog._quip = quip
    notes = []
    for i in range(12):
        offer = Offer(
            "monster",
            f"Shop{i}",
            Decimal("26"),
            Decimal(".5"),
            1,
            date(2026, 10, 29),
            date(2026, 11, 3),
            "not_required",
            "plech",
            "https://www.kupi.cz/sleva/monster",
            "9413950",
            variant="assorted",
        )
        notes.append(Notification(product, offer, [], 0, None, "baleni"))
    await cog.deliver(notes)
    await cog.deliver(notes)
    assert len(messages) == 2
    assert (
        await clean_db.fetchval("SELECT count(*) FROM price_deliveries WHERE status='sent'") == 12
    )


@pytest.mark.asyncio
async def test_blocked_private_dm_never_falls_back_to_general(clean_db):
    from types import SimpleNamespace

    import discord

    from bot.cogs.price_watch_cog import PriceWatchCog
    from bot.services.price_watch_service import Notification

    await Q.ensure_schema(clean_db)
    product = await Q.add_product(
        clean_db, 1, 0, "Monster", "https://www.kupi.cz/sleva/monster", public=True
    )
    sub = await Q.subscribe(clean_db, 1, 10, product["id"], {"price_limit": "27"})
    attempted = []

    async def send(**kwargs):
        attempted.append("dm")
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "DM closed")

    async def create_dm():
        return SimpleNamespace(id=22, send=send)

    def forbidden_public(_):
        attempted.append("public")
        return None

    guild = SimpleNamespace(
        get_member=lambda _: SimpleNamespace(create_dm=create_dm), get_channel=forbidden_public
    )
    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1), get_guild=lambda _: guild)
    cog = PriceWatchCog(bot)
    cog.service = PriceWatchService(clean_db, 1)
    offer = Offer(
        "monster",
        "Ratio",
        Decimal("26"),
        Decimal(".5"),
        1,
        date(2026, 10, 29),
        date(2026, 11, 3),
        "not_required",
        "plech",
        "https://www.kupi.cz/sleva/monster",
        "9413950",
        variant="assorted",
    )
    await cog.deliver([Notification(product, offer, [], 10, sub["id"], "baleni")])
    assert attempted == ["dm"]
    record = await clean_db.fetchrow("SELECT recipient_id,status FROM price_deliveries")
    assert record["recipient_id"] == 10 and record["status"] == "failed"
    assert (await Q.subscriptions(clean_db, 1, user_id=10))[0]["last_error"]
