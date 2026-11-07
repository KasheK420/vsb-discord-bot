"""One Discord command creates an active watch using real PostgreSQL.

Kupi HTTP and Discord transport are synthetic; SQL, source validation, rule
evaluation, command permissions and the normal periodic refresh are real.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bot.cogs.price_watch_cog import PriceWatchCog
from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.services.price_watch_service import PriceWatchService, encode, parse_rule
from bot.utils.price_watch import Offer, comparison_key

pytestmark = pytest.mark.integration
URL = "https://www.kupi.cz/sleva/limonada-test"
MONSTER = "https://www.kupi.cz/sleva/energeticky-napoj-monster-energy"


async def harness(pool, *, admin=True, vip=False, offers=None, settings=None):
    today = datetime.now(ZoneInfo("Europe/Prague")).date()
    offer = Offer(
        "limonada-test",
        "Test shop",
        Decimal("25"),
        Decimal("2"),
        1,
        today,
        today + timedelta(days=5),
        "not_required",
        "lahev",
        URL,
        "9413950",
        title="Test limonáda",
        variant="original",
    )
    fetcher = AsyncMock(return_value=[offer] if offers is None else offers)
    config = SimpleNamespace(guild_id=1, admin_role_id=100, developer_role_id=101, vip_role_id=20)
    member = SimpleNamespace(
        id=42,
        roles=[SimpleNamespace(id=20)] if vip else [],
        guild_permissions=SimpleNamespace(administrator=admin, manage_guild=False),
    )
    interaction = SimpleNamespace(
        guild_id=1,
        user=member,
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    cog = PriceWatchCog(SimpleNamespace(config=config))
    cog.service = PriceWatchService(pool, 1, fetcher=fetcher, settings=lambda: settings or {})
    await cog.service.setup()
    return SimpleNamespace(cog=cog, interaction=interaction, fetcher=fetcher, offer=offer)


async def add(h, **kwargs):
    await PriceWatchCog.pridat.callback(h.cog, h.interaction, URL, **kwargs)


@pytest.mark.asyncio
async def test_url_and_limits_create_active_watch_snapshot_and_initial_embed(clean_db):
    h = await harness(clean_db)
    await add(h, limit=27, pokles_procent=30, reference="kupi")
    subscriptions = await Q.subscriptions(clean_db, 1, user_id=42)
    assert len(subscriptions) == 1
    sub = subscriptions[0]
    assert parse_rule(sub["rule"]).price_limit == Decimal("27")
    assert parse_rule(sub["rule"]).drop_percent == Decimal("30")
    snapshot = await Q.get_snapshot(clean_db, sub["product_id"])
    assert snapshot["checked_at"] and len(snapshot["offers"]) == 1
    h.fetcher.assert_awaited_once_with(URL, "9413950")
    message = h.interaction.followup.send.call_args.kwargs
    assert message["ephemeral"] is True
    assert message["embed"].title == "Hlídač běží"
    assert "25,00 Kč" in message["embed"].fields[0].value
    assert "DM" in message["embed"].description
    assert message["allowed_mentions"].everyone is False
    # Registration preview does not consume the future DM notification claim.
    assert await clean_db.fetchval("SELECT count(*) FROM price_deliveries") == 0
    notes = await h.cog.service.refresh()
    assert len(notes) == 1 and notes[0].recipient_id == 42


@pytest.mark.asyncio
async def test_percentage_can_match_above_absolute_price_limit(clean_db):
    h = await harness(clean_db)
    h.fetcher.return_value = [
        replace(
            h.offer,
            price_czk=Decimal("40"),
            original_price_czk=Decimal("80"),
            reference_source="kupi",
        )
    ]
    await add(h, limit=27, pokles_procent=40, reference="kupi")
    embed = h.interaction.followup.send.call_args.kwargs["embed"]
    assert len(embed.fields) == 1 and "40,00 Kč" in embed.fields[0].value
    assert "50" in embed.fields[0].value


@pytest.mark.asyncio
async def test_url_only_starts_default_percentage_watch_even_without_current_offers(clean_db):
    h = await harness(clean_db, offers=[])
    await add(h)
    sub = (await Q.subscriptions(clean_db, 1, user_id=42))[0]
    rule = parse_rule(sub["rule"])
    assert rule.kupi_drop_percent == Decimal("30")
    assert rule.history_drop_percent == Decimal("20")
    embed = h.interaction.followup.send.call_args.kwargs["embed"]
    assert "žádná nabídka" in embed.description.lower()
    assert "30" in embed.description and "20" in embed.description


@pytest.mark.asyncio
async def test_private_builtin_reuses_product_with_independent_user_rule(clean_db):
    h = await harness(clean_db, offers=[])
    await PriceWatchCog.pridat.callback(h.cog, h.interaction, MONSTER, limit=24)
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 2
    sub = (await Q.subscriptions(clean_db, 1, user_id=42))[0]
    product = await Q.product(clean_db, 1, 42, sub["product_id"])
    assert product["owner_id"] == 0 and product["public"]
    assert parse_rule(sub["rule"]).price_limit == Decimal("24")
    assert h.cog.service.public_rule(product, h.cog.service.settings()).price_limit == Decimal("27")


@pytest.mark.asyncio
async def test_admin_public_watch_has_public_rule_and_no_dm_subscription(clean_db):
    h = await harness(clean_db)
    await add(h, limit=15, jednotka="litr", verejne=True)
    product = next(p for p in await Q.products(clean_db, 1) if p["url"] == URL)
    assert product["public"] and parse_rule(product["rule"]).unit == "litr"
    assert await Q.subscriptions(clean_db, 1, user_id=42) == []
    embed = h.interaction.followup.send.call_args.kwargs["embed"]
    assert "631134273662877696" in embed.description
    notes = await h.cog.service.refresh()
    assert len(notes) == 1 and notes[0].recipient_id == 0


@pytest.mark.parametrize("admin,vip,public", [(False, False, False), (False, True, True)])
@pytest.mark.asyncio
async def test_permissions_reject_before_source_and_writes(clean_db, admin, vip, public):
    h = await harness(clean_db, admin=admin, vip=vip)
    with pytest.raises(ValueError):
        await add(h, limit=27, verejne=public)
    h.fetcher.assert_not_awaited()
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 2


@pytest.mark.asyncio
async def test_vip_can_start_private_watch(clean_db):
    h = await harness(clean_db, admin=False, vip=True)
    await add(h, limit=27)
    assert len(await Q.subscriptions(clean_db, 1, user_id=42)) == 1


@pytest.mark.parametrize(
    "options",
    [
        {"limit": -1},
        {"limit": float("inf")},
        {"pokles_procent": 20},
        {"pokles_procent": 100, "reference": "kupi"},
        {"limit": 27, "jednotka": "invalid"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_rules_do_not_fetch_or_create(clean_db, options):
    h = await harness(clean_db)
    with pytest.raises(ValueError):
        await add(h, **options)
    h.fetcher.assert_not_awaited()
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_source_failure_leaves_no_custom_product_or_subscription(clean_db):
    h = await harness(clean_db)
    h.fetcher.side_effect = RuntimeError("synthetic source failure")
    with pytest.raises(ValueError, match="Kupi"):
        await add(h, limit=27)
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 2
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_failed_repeat_keeps_existing_limits_and_successful_snapshot(clean_db):
    h = await harness(clean_db)
    await add(h, limit=27)
    sub = (await Q.subscriptions(clean_db, 1, user_id=42))[0]
    snapshot = await Q.get_snapshot(clean_db, sub["product_id"])
    h.fetcher.side_effect = TimeoutError("synthetic Kupi timeout")
    with pytest.raises(ValueError, match="nebyl změněn"):
        await add(h, limit=20)
    retained = (await Q.subscriptions(clean_db, 1, user_id=42))[0]
    assert retained["id"] == sub["id"] and retained["rule"] == sub["rule"]
    assert await Q.get_snapshot(clean_db, sub["product_id"]) == snapshot


@pytest.mark.asyncio
async def test_invalid_source_url_rejected_without_fetch_or_registration(clean_db):
    h = await harness(clean_db)
    with pytest.raises(ValueError):
        await PriceWatchCog.pridat.callback(
            h.cog, h.interaction, "https://example.org/item", limit=27
        )
    h.fetcher.assert_not_awaited()
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 2


@pytest.mark.asyncio
async def test_first_preview_uses_existing_observed_history(clean_db):
    h = await harness(clean_db)
    current = replace(h.offer, valid_from=h.offer.valid_from - timedelta(days=9))
    h.fetcher.return_value = [current]
    await add(h, limit=10)
    sub = (await Q.subscriptions(clean_db, 1, user_id=42))[0]
    previous = replace(current, price_czk=Decimal("50"))
    for days in range(1, 8):
        await Q.observe(
            clean_db,
            sub["product_id"],
            comparison_key(previous),
            current.valid_to - timedelta(days=5 + days),
            previous.price_czk,
            encode(previous),
        )
    await add(h, pokles_procent=40, reference="historie")
    embed = h.interaction.followup.send.call_args.kwargs["embed"]
    assert len(embed.fields) == 1
    assert "50.0 %" in embed.fields[0].value and "mediánu" in embed.fields[0].value


@pytest.mark.asyncio
async def test_public_builtin_rule_change_redirects_to_settings_before_fetch(clean_db):
    h = await harness(clean_db)
    with pytest.raises(ValueError, match="/prices-admin settings"):
        await PriceWatchCog.pridat.callback(h.cog, h.interaction, MONSTER, limit=22, verejne=True)
    h.fetcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_monitor_cannot_claim_new_watch_is_running(clean_db):
    h = await harness(clean_db, settings={"enabled": False})
    with pytest.raises(ValueError, match="vypnut"):
        await add(h, limit=27)
    h.fetcher.assert_not_awaited()
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_repeated_command_updates_rule_in_place(clean_db):
    h = await harness(clean_db)
    await add(h, limit=27)
    await add(h, limit=23)
    subs = await Q.subscriptions(clean_db, 1, user_id=42)
    assert len(subs) == 1 and parse_rule(subs[0]["rule"]).price_limit == Decimal("23")
    assert await clean_db.fetchval("SELECT count(*) FROM price_products") == 3


@pytest.mark.asyncio
async def test_initial_confirmation_stays_within_discord_embed_limit(clean_db):
    h = await harness(clean_db)
    h.fetcher.return_value = [
        replace(h.offer, shop=f"Shop {i}", title="Long product " * 20, conditions="x" * 900)
        for i in range(20)
    ]
    await add(h, limit=27, pokles_procent=30, reference="oboji")
    embed = h.interaction.followup.send.call_args.kwargs["embed"]
    assert len(embed) <= 6000
    assert 0 < len(embed.fields) <= 8
    assert "20" in embed.description and "/prices overview" in embed.footer.text
