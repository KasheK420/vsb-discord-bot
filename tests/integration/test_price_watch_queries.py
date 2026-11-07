import asyncio

import pytest

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_custom_visibility_and_limits_are_atomic(clean_db):
    pool = clean_db
    await Q.ensure_schema(pool)
    p = await Q.add_product(pool, 1, 10, "Monster", "https://www.kupi.cz/sleva/monster")
    assert await Q.products(pool, 1, 11) == []
    assert (await Q.products(pool, 1, 10))[0]["id"] == p["id"]
    assert await Q.product(pool, 1, 11, p["id"]) is None
    for i in range(4):
        await Q.add_product(pool, 1, 10, "Item", f"https://www.kupi.cz/sleva/item-{i}")
    with pytest.raises(ValueError, match="5"):
        await Q.add_product(pool, 1, 10, "Excess", "https://www.kupi.cz/sleva/excess")


@pytest.mark.asyncio
async def test_delivery_claim_suppresses_restart_price_bounce_and_foreign_user(clean_db):
    pool = clean_db
    await Q.ensure_schema(pool)
    p = await Q.add_product(pool, 1, 0, "Monster", "https://www.kupi.cz/sleva/monster", public=True)

    async def claim(price, key):
        return await Q.claim(pool, 1, p["id"], 10, "campaign", key, price, {})

    a, b = await asyncio.gather(claim("26", "offer26"), claim("26", "offer26"))
    assert sum(v is not None for v in (a, b)) == 1
    first = a or b
    await Q.finish(pool, first["id"], "sent", message_id=123)
    assert await claim("27", "offer27") is None
    assert await claim("26", "offer26") is None
    assert await claim("25", "offer25") is not None
    subscription = await Q.subscribe(pool, 1, 10, p["id"], {"price_limit": "27"})
    assert not await Q.cancel(pool, 1, 11, subscription["id"])
    assert await Q.cancel(pool, 1, 10, subscription["id"])


@pytest.mark.asyncio
async def test_failed_source_keeps_success_snapshot_and_uncertain_is_not_retried(clean_db):
    pool = clean_db
    await Q.ensure_schema(pool)
    p = await Q.add_product(pool, 1, 0, "Monster", "https://www.kupi.cz/sleva/monster", public=True)
    await Q.snapshot(pool, p["id"], [{"price_czk": "26"}])
    await Q.source_error(pool, p["id"], "Unavailable")
    snapshot = await Q.get_snapshot(pool, p["id"])
    assert snapshot["offers"] == [{"price_czk": "26"}]
    assert snapshot["error"] == "Unavailable"
    delivery = await Q.claim(pool, 1, p["id"], 0, "campaign", "offer", "26", {})
    await pool.execute(
        "UPDATE price_deliveries SET claimed_at=now()-interval '3 minutes' WHERE id=$1",
        delivery["id"],
    )
    assert await Q.claim(pool, 1, p["id"], 0, "campaign", "lower", "25", {}) is None
    assert (
        await pool.fetchval("SELECT status FROM price_deliveries WHERE id=$1", delivery["id"])
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_retry_updates_channel_payload_and_recovery_rotates(clean_db):
    pool = clean_db
    await Q.ensure_schema(pool)
    p = await Q.add_product(pool, 1, 0, "Monster", "https://www.kupi.cz/sleva/monster", public=True)
    first = await Q.claim(pool, 1, p["id"], 0, "campaign", "offer", "26", {"channel_id": 1})
    await Q.finish(pool, first["id"], "failed")
    retried = await Q.claim(pool, 1, p["id"], 0, "campaign", "offer", "26", {"channel_id": 2})
    assert retried["payload"]["channel_id"] == 2
    await Q.finish(pool, first["id"], "uncertain")
    await Q.reviewed(pool, first["id"], "Marker nenalezen; ruční ověření.")
    assert (await Q.uncertain(pool, 1))[0]["error"] == "Marker nenalezen; ruční ověření."
