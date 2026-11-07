import asyncio

import asyncpg  # type: ignore[import-untyped]
import pytest

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q

pytestmark = pytest.mark.integration

URL = "https://www.kupi.cz/sleva/test-product"
OFFERS = [{"price_czk": "25.90", "shop": "Test shop"}]


@pytest.mark.asyncio
async def test_private_creation_commits_active_watch_and_checked_snapshot(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "Test product", URL, {"price_limit": "27"}, OFFERS
    )

    assert product["owner_id"] == 10 and product["enabled"] and not product["public"]
    assert product["rule"] == {}
    assert subscription is not None and subscription["enabled"]
    assert subscription["product_id"] == product["id"]
    assert subscription["rule"] == {"price_limit": "27"}
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["offers"] == OFFERS
    assert snapshot["checked_at"] is not None and snapshot["error"] is None


@pytest.mark.asyncio
async def test_private_watch_prefers_public_url_and_preserves_global_rule(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    own = await Q.add_product(clean_db, 1, 10, "Own product", URL)
    public = await Q.add_product(
        clean_db, 1, 0, "Builtin", URL, public=True, rule={"price_limit": "20"}
    )
    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "Submitted title", URL, {"price_limit": "30"}, OFFERS
    )

    assert product["id"] == public["id"] != own["id"]
    assert product["rule"] == {"price_limit": "20"}
    assert subscription is not None and subscription["rule"] == {"price_limit": "30"}
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 2


@pytest.mark.asyncio
async def test_repeated_private_submission_reactivates_one_subscription(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    first, subscription = await Q.create_watch(
        clean_db, 1, 10, "Original title", URL, {"price_limit": "30"}, OFFERS
    )
    assert subscription is not None
    await Q.cancel(clean_db, 1, 10, subscription["id"])
    await Q.delivery_error(clean_db, subscription["id"], "DM closed")
    await Q.source_error(clean_db, first["id"], "Old source failure")

    product, updated = await Q.create_watch(
        clean_db, 1, 10, "Submitted title", URL, {"price_limit": "24"}, []
    )

    assert product["id"] == first["id"]
    assert updated is not None and updated["id"] == subscription["id"]
    assert updated["enabled"] and updated["last_error"] is None
    assert updated["rule"] == {"price_limit": "24"}
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 1
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["offers"] == [] and snapshot["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_watches", [0, 4])
async def test_repeat_keeps_active_private_watch_when_public_product_appears(
    clean_db: asyncpg.Pool, other_watches: int
) -> None:
    await Q.ensure_schema(clean_db)
    private, first_subscription = await Q.create_watch(
        clean_db, 1, 10, "My product", URL, {"price_limit": "30"}, OFFERS
    )
    public, _ = await Q.create_watch(
        clean_db, 1, 11, "Public product", URL, {"price_limit": "20"}, OFFERS, public=True
    )
    assert private["id"] != public["id"]
    for i in range(other_watches):
        product = await Q.add_product(clean_db, 1, 0, "Other", f"{URL}-{i}", public=True)
        await Q.subscribe(clean_db, 1, 10, product["id"], {})

    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "My product", URL, {"price_limit": "27"}, OFFERS
    )

    assert product["id"] == private["id"]
    assert subscription is not None and first_subscription is not None
    assert subscription["id"] == first_subscription["id"]
    assert subscription["rule"] == {"price_limit": "27"}
    assert (
        await clean_db.fetchval("SELECT count(*) FROM price_subscriptions WHERE enabled")
        == 1 + other_watches
    )
    assert (
        await clean_db.fetchval(
            """SELECT count(*) FROM price_subscriptions s JOIN price_products p ON p.id=s.product_id
        WHERE s.user_id=10 AND s.enabled AND p.url=$1""",
            URL,
        )
        == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("public", [False, True])
async def test_foreign_private_product_is_never_reused_or_promoted(
    clean_db: asyncpg.Pool, public: bool
) -> None:
    await Q.ensure_schema(clean_db)
    foreign = await Q.add_product(clean_db, 1, 11, "Private product", URL)
    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "My product", URL, {"price_limit": "27"}, OFFERS, public=public
    )

    assert product["id"] != foreign["id"] and product["owner_id"] == 10
    assert product["public"] is public
    assert (subscription is None) is public
    saved_foreign = await Q.product(clean_db, 1, 11, foreign["id"])
    assert saved_foreign is not None and not saved_foreign["public"]
    assert saved_foreign["rule"] == {}


@pytest.mark.asyncio
async def test_public_creation_promotes_own_product_without_creating_dm_watch(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    own = await Q.add_product(clean_db, 1, 10, "Own product", URL)
    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "Submitted title", URL, {"price_limit": "27"}, OFFERS, public=True
    )

    assert product["id"] == own["id"] and product["public"]
    assert product["rule"] == {"price_limit": "27"}
    assert subscription is None
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 1
    assert (await Q.get_snapshot(clean_db, product["id"])) is not None


@pytest.mark.asyncio
async def test_public_submission_updates_existing_custom_public_rule(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    existing = await Q.add_product(
        clean_db, 1, 11, "Public product", URL, public=True, rule={"price_limit": "20"}
    )
    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "Submitted title", URL, {"price_limit": "27"}, OFFERS, public=True
    )

    assert product["id"] == existing["id"] and product["owner_id"] == 11
    assert product["rule"] == {"price_limit": "27"}
    assert subscription is None
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 1


@pytest.mark.asyncio
async def test_public_submission_refuses_builtin_rule_changes(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    builtin = await Q.add_product(
        clean_db, 1, 0, "Builtin", URL, public=True, rule={"price_limit": "20"}
    )
    await Q.snapshot(clean_db, builtin["id"], [{"price_czk": "19"}])
    with pytest.raises(ValueError, match="/prices-admin settings"):
        await Q.create_watch(
            clean_db, 1, 10, "Submitted title", URL, {"price_limit": "27"}, OFFERS, public=True
        )

    saved = await Q.product(clean_db, 1, 10, builtin["id"])
    assert saved is not None and saved["rule"] == {"price_limit": "20"}
    snapshot = await Q.get_snapshot(clean_db, builtin["id"])
    assert snapshot is not None and snapshot["offers"] == [{"price_czk": "19"}]
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_concurrent_private_submissions_create_one_product_and_subscription(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    results = await asyncio.gather(
        *(Q.create_watch(clean_db, 1, 10, "Product", URL, {}, OFFERS) for _ in range(8))
    )

    assert len({product["id"] for product, _ in results}) == 1
    assert len({sub["id"] for _, sub in results if sub is not None}) == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions WHERE enabled") == 1


@pytest.mark.asyncio
async def test_concurrent_public_submissions_share_one_product_across_owners(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    results = await asyncio.gather(
        *(
            Q.create_watch(clean_db, 1, user, "Product", URL, {}, OFFERS, public=True)
            for user in range(10, 18)
        )
    )

    assert len({product["id"] for product, _ in results}) == 1
    assert all(subscription is None for _, subscription in results)
    assert await clean_db.fetchval("SELECT count(*) FROM price_products WHERE public") == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_private_watch_limit_rolls_back_new_product(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    for i in range(5):
        product = await Q.add_product(clean_db, 1, 0, "Public", f"{URL}-{i}", public=True)
        await Q.subscribe(clean_db, 1, 10, product["id"], {})

    with pytest.raises(ValueError, match="5"):
        await Q.create_watch(clean_db, 1, 10, "Excess", URL, {}, OFFERS)

    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 5
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 5
    assert await clean_db.fetchval("SELECT count(*) FROM price_snapshots") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("public", [False, True])
async def test_creation_respects_own_custom_product_limit(
    clean_db: asyncpg.Pool, public: bool
) -> None:
    await Q.ensure_schema(clean_db)
    for i in range(5):
        await Q.add_product(clean_db, 1, 10, "Own", f"{URL}-{i}")

    with pytest.raises(ValueError, match="5"):
        await Q.create_watch(clean_db, 1, 10, "Excess", URL, {}, OFFERS, public=public)

    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 5
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_guild_product_limit_is_atomic_at_fiftieth_product(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    for i in range(49):
        await Q.add_product(clean_db, 1, 0, "Public", f"{URL}-{i}", public=True)

    results = await asyncio.gather(
        Q.create_watch(clean_db, 1, 10, "Last slot", f"{URL}-a", {}, OFFERS),
        Q.create_watch(clean_db, 1, 11, "Last slot", f"{URL}-b", {}, OFFERS),
        return_exceptions=True,
    )

    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert sum(isinstance(result, tuple) for result in results) == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 50
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_snapshots") == 1


@pytest.mark.asyncio
async def test_snapshot_failure_rolls_back_product_and_subscription(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    await clean_db.execute(
        """CREATE FUNCTION reject_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'snapshot rejected'; END $$;
        CREATE TRIGGER reject_snapshot BEFORE INSERT OR UPDATE ON price_snapshots
        FOR EACH ROW EXECUTE FUNCTION reject_snapshot();"""
    )
    with pytest.raises(asyncpg.RaiseError, match="snapshot rejected"):
        await Q.create_watch(clean_db, 1, 10, "Product", URL, {}, OFFERS)

    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 0
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0
    assert await clean_db.fetchval("SELECT count(*) FROM price_snapshots") == 0


@pytest.mark.asyncio
async def test_promote_refuses_duplicate_public_url(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    await Q.add_product(clean_db, 1, 11, "Public", URL, public=True)
    private = await Q.add_product(clean_db, 1, 10, "Private", URL)

    with pytest.raises(ValueError):
        await Q.promote(clean_db, 1, private["id"], True, {"price_limit": "30"})

    saved = await Q.product(clean_db, 1, 10, private["id"])
    assert saved is not None and not saved["public"] and saved["rule"] == {}
    assert await clean_db.fetchval("SELECT count(*) FROM price_products WHERE public") == 1


@pytest.mark.asyncio
async def test_concurrent_promotions_leave_only_one_public_product(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    first = await Q.add_product(clean_db, 1, 10, "Private A", URL)
    second = await Q.add_product(clean_db, 1, 11, "Private B", URL)
    results = await asyncio.gather(
        Q.promote(clean_db, 1, first["id"], True, {}),
        Q.promote(clean_db, 1, second["id"], True, {}),
        return_exceptions=True,
    )

    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_products WHERE public") == 1


@pytest.mark.asyncio
async def test_public_creation_and_promotion_share_duplicate_guard(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    private = await Q.add_product(clean_db, 1, 11, "Private", URL)
    results = await asyncio.gather(
        Q.create_watch(clean_db, 1, 10, "Public", URL, {}, OFFERS, public=True),
        Q.promote(clean_db, 1, private["id"], True, {}),
        return_exceptions=True,
    )

    assert not any(
        isinstance(result, Exception) and not isinstance(result, ValueError) for result in results
    )
    assert await clean_db.fetchval("SELECT count(*) FROM price_products WHERE public") == 1


@pytest.mark.asyncio
async def test_snapshot_failure_rolls_back_existing_public_rule_update(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    product = await Q.add_product(
        clean_db, 1, 11, "Public", URL, public=True, rule={"price_limit": "20"}
    )
    await Q.snapshot(clean_db, product["id"], [{"price_czk": "19"}])
    await clean_db.execute(
        """CREATE FUNCTION reject_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'snapshot rejected'; END $$;
        CREATE TRIGGER reject_snapshot BEFORE INSERT OR UPDATE ON price_snapshots
        FOR EACH ROW EXECUTE FUNCTION reject_snapshot();"""
    )

    with pytest.raises(asyncpg.RaiseError, match="snapshot rejected"):
        await Q.create_watch(
            clean_db, 1, 10, "Public", URL, {"price_limit": "27"}, OFFERS, public=True
        )

    saved = await Q.product(clean_db, 1, 10, product["id"])
    assert saved is not None and saved["rule"] == {"price_limit": "20"}
    snapshot = await Q.get_snapshot(clean_db, product["id"])
    assert snapshot is not None and snapshot["offers"] == [{"price_czk": "19"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("public", [False, True])
async def test_existing_product_can_be_updated_at_full_limits(
    clean_db: asyncpg.Pool, public: bool
) -> None:
    await Q.ensure_schema(clean_db)
    own = await Q.add_product(clean_db, 1, 10, "Own product", URL)
    for i in range(49):
        product = await Q.add_product(clean_db, 1, 0, "Public", f"{URL}-{i}", public=True)
        if i < 4:
            await Q.subscribe(clean_db, 1, 10, product["id"], {})
    await Q.subscribe(clean_db, 1, 10, own["id"], {})

    product, subscription = await Q.create_watch(
        clean_db, 1, 10, "Own product", URL, {"price_limit": "27"}, OFFERS, public=public
    )

    assert product["id"] == own["id"]
    assert product["public"] is public
    assert (subscription is None) is public
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 50
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions WHERE enabled") == 5


@pytest.mark.asyncio
async def test_creation_and_subscribe_share_personal_fifth_slot_lock(
    clean_db: asyncpg.Pool,
) -> None:
    await Q.ensure_schema(clean_db)
    for i in range(4):
        product = await Q.add_product(clean_db, 1, 0, "Public", f"{URL}-{i}", public=True)
        await Q.subscribe(clean_db, 1, 10, product["id"], {})
    other = await Q.add_product(clean_db, 1, 0, "Public", f"{URL}-other", public=True)

    results = await asyncio.gather(
        Q.create_watch(clean_db, 1, 10, "New private", URL, {}, OFFERS),
        Q.subscribe(clean_db, 1, 10, other["id"], {}),
        return_exceptions=True,
    )

    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions WHERE enabled") == 5
    orphan_count = await clean_db.fetchval(
        """SELECT count(*) FROM price_products p WHERE p.owner_id=10 AND NOT EXISTS
        (SELECT 1 FROM price_subscriptions s WHERE s.product_id=p.id AND s.enabled)"""
    )
    assert orphan_count == 0


@pytest.mark.asyncio
async def test_same_url_is_independent_between_guilds(clean_db: asyncpg.Pool) -> None:
    await Q.ensure_schema(clean_db)
    first, _ = await Q.create_watch(clean_db, 1, 10, "First guild", URL, {}, OFFERS, public=True)
    second, _ = await Q.create_watch(clean_db, 2, 10, "Second guild", URL, {}, [], public=True)

    assert first["id"] != second["id"]
    first_snapshot = await Q.get_snapshot(clean_db, first["id"])
    second_snapshot = await Q.get_snapshot(clean_db, second["id"])
    assert first_snapshot is not None and first_snapshot["offers"] == OFFERS
    assert second_snapshot is not None and second_snapshot["offers"] == []
