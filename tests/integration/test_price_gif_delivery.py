"""Price GIF delivery through real PostgreSQL claims and synthetic Discord targets.

Only the GIF client's network boundary is replaced. The cog, digest builder,
price GIF helper, service, and SQL delivery state transitions run unchanged.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.cogs.price_watch_cog import PriceWatchCog
from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.services.gif_service import GifClient
from bot.services.price_watch_service import Notification, PriceWatchService
from bot.utils.price_watch import Offer

pytestmark = pytest.mark.integration

GUILD_ID = 1
PUBLIC_CHANNEL_ID = 222
DM_CHANNEL_ID = 333
RECIPIENT_ID = 42


async def _harness(pool, monkeypatch, outcome="approved"):
    messages = []
    lookups = []

    async def curated_gif(self, candidates):
        lookups.append(tuple(candidates))
        if outcome == "empty":
            return None
        if outcome == "error":
            raise RuntimeError("synthetic provider failure")
        if outcome == "timeout":
            raise TimeoutError("synthetic provider timeout")
        if outcome == "unapproved":
            return "https://media.tenor.com/UNAPPROVED_PRICE_GIF/tenor.gif"
        return candidates[0]

    # raising=False lets this regression demonstrate the missing integration
    # before curated_gif is added, without replacing the price GIF helper.
    monkeypatch.setattr(GifClient, "curated_gif", curated_gif, raising=False)

    def channel(channel_id):
        async def send(**kwargs):
            message_id = 1000 + len(messages)
            messages.append(SimpleNamespace(channel_id=channel_id, id=message_id, **kwargs))
            return SimpleNamespace(id=message_id)

        return SimpleNamespace(id=channel_id, send=send)

    public_channel = channel(PUBLIC_CHANNEL_ID)
    dm_channel = channel(DM_CHANNEL_ID)

    async def create_dm():
        return dm_channel

    guild = SimpleNamespace(
        get_channel=lambda channel_id: public_channel if channel_id == PUBLIC_CHANNEL_ID else None,
        get_member=lambda user_id: (
            SimpleNamespace(create_dm=create_dm) if user_id == RECIPIENT_ID else None
        ),
    )
    bot = SimpleNamespace(
        config=SimpleNamespace(guild_id=GUILD_ID, klipy_api_key="synthetic-test-key"),
        get_guild=lambda guild_id: guild if guild_id == GUILD_ID else None,
    )
    cog = PriceWatchCog(bot)
    cog.service = PriceWatchService(
        pool, GUILD_ID, settings=lambda: {"channel_id": PUBLIC_CHANNEL_ID}
    )
    await cog.service.setup()

    async def quip():
        return "Akce."

    monkeypatch.setattr(cog, "_quip", quip)
    products = {row["title"].lower(): row for row in await Q.products(pool, GUILD_ID)}
    return SimpleNamespace(cog=cog, messages=messages, lookups=lookups, products=products)


async def _note(harness, family="monster", recipient_id=0, *, shop="Ratio"):
    product = harness.products[family]
    subscription_id = None
    if recipient_id:
        subscription = await Q.subscribe(
            harness.cog.service.pool,
            GUILD_ID,
            recipient_id,
            product["id"],
            {"price_limit": "27", "unit": "baleni"},
        )
        subscription_id = subscription["id"]
    offer = Offer(
        family,
        shop,
        Decimal("26") if family == "monster" else Decimal("18"),
        Decimal(".5") if family == "monster" else Decimal("2"),
        1,
        date(2026, 10, 29),
        date(2026, 11, 3),
        "not_required",
        "plech" if family == "monster" else "lahev",
        product["url"],
        "9413950",
        title=product["title"],
        variant="assorted" if family == "monster" else "original",
    )
    return Notification(
        product,
        offer,
        [],
        recipient_id,
        subscription_id,
        "baleni" if family == "monster" else "litr",
    )


def _approved_pool(family):
    from bot.utils.price_gifs import KOFOLA_GIFS, MONSTER_GIFS

    return MONSTER_GIFS if family == "monster" else KOFOLA_GIFS


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["monster", "kofola"])
@pytest.mark.parametrize("recipient_id", [0, RECIPIENT_ID], ids=["public", "dm"])
async def test_price_delivery_sends_one_approved_thumbnail(
    clean_db, monkeypatch, family, recipient_id
):
    harness = await _harness(clean_db, monkeypatch)
    note = await _note(harness, family, recipient_id)

    await harness.cog.deliver([note])

    assert len(harness.messages) == 1
    assert len(harness.lookups) == 1
    assert harness.lookups[0] == _approved_pool(family)
    message = harness.messages[0]
    assert message.channel_id == (DM_CHANNEL_ID if recipient_id else PUBLIC_CHANNEL_ID)
    payload = message.embed.to_dict()
    assert payload["thumbnail"]["url"] in _approved_pool(family)
    assert "image" not in payload
    assert not hasattr(message, "embeds")
    assert len(payload["fields"]) == 1
    delivery = await clean_db.fetchrow("SELECT * FROM price_deliveries")
    assert delivery["status"] == "sent"
    assert delivery["recipient_id"] == recipient_id
    assert delivery["message_id"] == message.id
    if recipient_id:
        subscription = (await Q.subscriptions(clean_db, GUILD_ID, user_id=recipient_id))[0]
        assert subscription["last_error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["empty", "error", "timeout", "unapproved"])
@pytest.mark.parametrize("recipient_id", [0, RECIPIENT_ID], ids=["public", "dm"])
async def test_price_gif_failure_still_sends_and_finishes_delivery(
    clean_db, monkeypatch, outcome, recipient_id
):
    harness = await _harness(clean_db, monkeypatch, outcome)
    note = await _note(harness, recipient_id=recipient_id)

    await harness.cog.deliver([note])

    assert len(harness.lookups) == 1
    assert len(harness.messages) == 1
    payload = harness.messages[0].embed.to_dict()
    assert "thumbnail" not in payload
    assert "image" not in payload
    assert len(payload["fields"]) == 1
    delivery = await clean_db.fetchrow("SELECT status,message_id FROM price_deliveries")
    assert delivery["status"] == "sent"
    assert delivery["message_id"] == harness.messages[0].id


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_status", ["sending", "sent", "uncertain"])
async def test_price_gif_is_not_requested_without_a_successful_claim(
    clean_db, monkeypatch, existing_status
):
    harness = await _harness(clean_db, monkeypatch)
    note = await _note(harness)
    claim = await harness.cog.service.claim(note, PUBLIC_CHANNEL_ID)
    assert claim is not None
    if existing_status != "sending":
        await Q.finish(clean_db, claim["id"], existing_status)

    await harness.cog.deliver([note])

    assert harness.lookups == []
    assert harness.messages == []
    assert await clean_db.fetchval("SELECT status FROM price_deliveries") == existing_status


@pytest.mark.asyncio
async def test_price_gif_ignores_products_omitted_by_digest_capacity(clean_db, monkeypatch):
    harness = await _harness(clean_db, monkeypatch)
    monster_notes = [await _note(harness, shop=f"Shop{i}") for i in range(8)]
    omitted_kofola = await _note(harness, "kofola")

    await harness.cog.deliver([*monster_notes, omitted_kofola])

    assert harness.lookups == [_approved_pool("monster")]
    assert len(harness.messages) == 1
    payload = harness.messages[0].embed.to_dict()
    assert payload["thumbnail"]["url"] in _approved_pool("monster")
    assert len(payload["fields"]) == 8
    assert await clean_db.fetchval("SELECT count(*) FROM price_deliveries") == 8
    assert (
        await clean_db.fetchval(
            "SELECT count(*) FROM price_deliveries WHERE product_id=$1",
            omitted_kofola.product["id"],
        )
        == 0
    )


@pytest.mark.asyncio
async def test_price_gif_ignores_a_candidate_whose_claim_was_rejected(clean_db, monkeypatch):
    harness = await _harness(clean_db, monkeypatch)
    rejected_monster = await _note(harness)
    kofola = await _note(harness, "kofola")
    claim = await harness.cog.service.claim(rejected_monster, PUBLIC_CHANNEL_ID)
    assert claim is not None

    await harness.cog.deliver([rejected_monster, kofola])

    assert harness.lookups == [_approved_pool("kofola")]
    assert len(harness.messages) == 1
    payload = harness.messages[0].embed.to_dict()
    assert payload["thumbnail"]["url"] in _approved_pool("kofola")
    assert len(payload["fields"]) == 1
    assert payload["fields"][0]["name"] == f"Nabídka #{kofola.product['id']}"
    records = await clean_db.fetch("SELECT product_id,status FROM price_deliveries ORDER BY id")
    assert [(record["product_id"], record["status"]) for record in records] == [
        (rejected_monster.product["id"], "sending"),
        (kofola.product["id"], "sent"),
    ]
