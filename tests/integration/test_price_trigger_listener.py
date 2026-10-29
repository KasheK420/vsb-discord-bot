"""Keyword price replies in synthetic Discord channels, backed by real PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import discord
import pytest

from bot.cogs.price_watch_cog import PriceWatchCog
from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.services.gif_service import GifClient
from bot.services.price_watch_service import PriceWatchService, encode
from bot.utils.price_gifs import KOFOLA_GIFS, MONSTER_GIFS
from bot.utils.price_watch import Offer

pytestmark = pytest.mark.integration


async def harness(pool, monkeypatch, *, channel_id=55, parent_id=None, settings=None):
    today = datetime.now(ZoneInfo("Europe/Prague")).date()
    config = SimpleNamespace(guild_id=1, honeypot_channel_id=999, klipy_api_key="test-only-switch")
    permissions = SimpleNamespace(
        view_channel=True,
        send_messages=True,
        send_messages_in_threads=True,
        embed_links=True,
        read_message_history=True,
    )
    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=9))
    channel = SimpleNamespace(
        id=channel_id,
        parent_id=parent_id,
        archived=False,
        locked=False,
        permissions_for=lambda member: permissions,
    )
    messages = []

    async def reply(**kwargs):
        messages.append(SimpleNamespace(channel_id=channel.id, **kwargs))
        return SimpleNamespace(id=1000 + len(messages))

    message = SimpleNamespace(
        id=100,
        content="někdo monster?",
        guild=guild,
        channel=channel,
        author=SimpleNamespace(id=42, bot=False),
        webhook_id=None,
        type=discord.MessageType.default,
        reply=reply,
    )
    channel.send = reply
    message.to_reference = lambda **kwargs: discord.MessageReference(
        message_id=message.id, channel_id=channel.id, guild_id=1, **kwargs
    )
    offers = {}

    async def fetch(url, locality):
        return offers[url]

    fetcher = AsyncMock(side_effect=fetch)
    cog = PriceWatchCog(SimpleNamespace(config=config))
    cog.service = PriceWatchService(pool, 1, fetcher=fetcher, settings=lambda: settings or {})
    await cog.service.setup()
    products = {p["title"].lower(): p for p in await Q.products(pool, 1)}
    for key, product in products.items():
        offers[product["url"]] = [
            Offer(
                key,
                "Test shop",
                Decimal("35") if key == "monster" else Decimal("25"),
                Decimal(".5") if key == "monster" else Decimal("2"),
                1,
                today,
                today + timedelta(days=5),
                "required",
                "lahev nebo plech",
                product["url"],
                "9413950",
                title=product["title"],
                variant="original",
            )
        ]
    gif_calls = []

    async def gif(self, candidates):
        gif_calls.append(tuple(candidates))
        return candidates[0]

    monkeypatch.setattr(GifClient, "curated_gif", gif)
    return SimpleNamespace(
        cog=cog,
        message=message,
        messages=messages,
        permissions=permissions,
        products=products,
        offers=offers,
        fetcher=fetcher,
        gifs=gif_calls,
    )


@pytest.mark.asyncio
async def test_plain_monster_in_non_general_channel_posts_embed_with_real_snapshot(
    clean_db, monkeypatch
):
    h = await harness(clean_db, monkeypatch)
    assert callable(getattr(h.cog, "on_message", None)), "Price keyword listener is missing"
    await h.cog.on_message(h.message)
    assert len(h.messages) == 1
    response = h.messages[0]
    assert response.channel_id == 55
    assert "Monster" in response.embed.title
    assert "35,00 Kč" in response.embed.fields[0].value  # Above automatic price limit.
    assert "členy klubu" in response.embed.fields[0].value
    assert response.embed.thumbnail.url in MONSTER_GIFS
    assert response.mention_author is False and response.allowed_mentions.everyone is False
    assert response.reference.fail_if_not_exists is False
    snapshot = await Q.get_snapshot(clean_db, h.products["monster"]["id"])
    assert snapshot["checked_at"] and snapshot["offers"]
    assert await clean_db.fetchval("SELECT count(*) FROM price_deliveries") == 0
    assert await clean_db.fetchval("SELECT count(*) FROM price_subscriptions") == 0


@pytest.mark.asyncio
async def test_both_words_produce_one_embed_one_gif_and_both_prices(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    h.message.content = "Monster nebo kofolu?"
    await h.cog.on_message(h.message)
    assert len(h.messages) == 1 and len(h.gifs) == 1
    embed = h.messages[0].embed
    assert "Monster" in embed.title and "Kofola" in embed.title
    assert len(embed.fields) == 2
    assert embed.thumbnail.url in (*MONSTER_GIFS, *KOFOLA_GIFS)
    assert len(embed) <= 6000


@pytest.mark.asyncio
async def test_thread_reply_stays_in_thread(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch, channel_id=77, parent_id=55)
    # Thread permission, rather than parent send_messages, governs sending.
    h.permissions.send_messages = False
    await h.cog.on_message(h.message)
    assert [m.channel_id for m in h.messages] == [77]


@pytest.mark.parametrize(
    "reason",
    [
        "bot",
        "webhook",
        "dm",
        "other_guild",
        "honeypot",
        "honeypot_thread",
        "no_view",
        "no_send",
        "no_embed",
        "no_thread_send",
        "archived",
        "locked",
        "disabled",
        "code_only",
        "unrelated",
        "prefix_command",
        "system_message",
    ],
)
@pytest.mark.asyncio
async def test_ineligible_messages_do_not_fetch_or_send(clean_db, monkeypatch, reason):
    h = await harness(
        clean_db, monkeypatch, settings={"enabled": False} if reason == "disabled" else {}
    )
    if reason == "bot":
        h.message.author.bot = True
    elif reason == "webhook":
        h.message.webhook_id = 123
    elif reason == "dm":
        h.message.guild = None
    elif reason == "other_guild":
        h.message.guild.id = 2
    elif reason == "honeypot":
        h.message.channel.id = 999
    elif reason == "honeypot_thread":
        h.message.channel.parent_id = 999
    elif reason == "no_view":
        h.permissions.view_channel = False
    elif reason == "no_send":
        h.permissions.send_messages = False
    elif reason == "no_embed":
        h.permissions.embed_links = False
    elif reason == "no_thread_send":
        h.message.channel.parent_id = 55
        h.permissions.send_messages_in_threads = False
    elif reason == "archived":
        h.message.channel.archived = True
    elif reason == "locked":
        h.message.channel.locked = True
    elif reason == "code_only":
        h.message.content = "`monster`"
    elif reason == "unrelated":
        h.message.content = "monsteraaa a kofoláda"
    elif reason == "prefix_command":
        h.message.content = "!help monster"
    elif reason == "system_message":
        h.message.type = discord.MessageType.pins_add
    await h.cog.on_message(h.message)
    assert h.messages == [] and h.gifs == []
    h.fetcher.assert_not_awaited()


@pytest.mark.asyncio
async def test_channel_cooldown_and_current_message_dedup_prevent_repeated_replies(
    clean_db, monkeypatch
):
    h = await harness(clean_db, monkeypatch)
    assert await h.cog.reply_to_keywords(h.message) is True
    # Concurrent AI mention handler may see the exact same message.
    assert await h.cog.reply_to_keywords(h.message) is True
    h.message.id = 101
    h.message.author.id = 43
    assert await h.cog.reply_to_keywords(h.message) is False
    assert len(h.messages) == 1
    h.fetcher.assert_awaited_once()


@pytest.mark.asyncio
async def test_simultaneous_messages_cannot_all_pass_cooldown(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    messages = [
        SimpleNamespace(
            **{**vars(h.message), "id": 100 + i, "author": SimpleNamespace(id=40 + i, bot=False)}
        )
        for i in range(8)
    ]
    await asyncio.gather(*(h.cog.on_message(message) for message in messages))
    assert len(h.messages) == 1
    h.fetcher.assert_awaited_once()


@pytest.mark.asyncio
async def test_second_channel_can_request_cached_prices_with_another_user(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    await h.cog.on_message(h.message)
    h.message.id = 101
    h.message.channel.id = 56
    h.message.author.id = 43
    await h.cog.on_message(h.message)
    assert [m.channel_id for m in h.messages] == [55, 56]
    h.fetcher.assert_awaited_once()


@pytest.mark.asyncio
async def test_valid_empty_and_source_outage_have_different_visible_states(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    h.offers[h.products["monster"]["url"]] = []
    await h.cog.on_message(h.message)
    assert "žádné platné nabídky" in h.messages[0].embed.description.lower()
    h.message.id = 101
    h.message.content = "kofola"
    h.message.author.id = 43
    h.fetcher.side_effect = RuntimeError("synthetic source failure")
    await h.cog.on_message(h.message)
    assert "nedostup" in h.messages[1].embed.description.lower()
    assert "žádné platné nabídky" not in h.messages[1].embed.description.lower()


@pytest.mark.asyncio
async def test_source_failure_keeps_old_prices_visibly_stale(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    product = h.products["monster"]
    await Q.snapshot(clean_db, product["id"], encode(h.offers[product["url"]]))
    await clean_db.execute("UPDATE price_snapshots SET checked_at=now()-interval '8 hours'")
    h.fetcher.side_effect = TimeoutError("synthetic outage")
    await h.cog.on_message(h.message)
    embed = h.messages[0].embed
    assert "35,00 Kč" in embed.fields[0].value
    assert "starší" in embed.description.lower() and "nedostup" in embed.description.lower()
    assert "<t:" in embed.description


@pytest.mark.asyncio
async def test_many_long_offers_are_bounded_and_every_brand_can_be_seen(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    for product in h.products.values():
        base = h.offers[product["url"]][0]
        h.offers[product["url"]] = [
            replace(base, shop=f"Shop{i}", conditions="x" * 900, price_czk=Decimal(100 - i))
            for i in range(20)
        ]
    h.message.content = "monster kofola"
    await h.cog.on_message(h.message)
    embed = h.messages[0].embed
    assert 2 <= len(embed.fields) <= 6 and len(embed) <= 6000
    text = " ".join(field.value for field in embed.fields)
    assert "Monster" in text and "Kofola" in text


@pytest.mark.asyncio
async def test_discord_send_failure_does_not_redirect_to_general_or_dm(clean_db, monkeypatch):
    h = await harness(clean_db, monkeypatch)
    h.message.channel.send = AsyncMock(
        side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "synthetic denied"
        )
    )
    assert await h.cog.reply_to_keywords(h.message) is True
    assert h.messages == []
    assert await clean_db.fetchval("SELECT count(*) FROM price_deliveries") == 0


@pytest.mark.parametrize("order", ["ai_first", "prices_first", "simultaneous"])
@pytest.mark.asyncio
async def test_real_ai_and_price_listeners_send_only_one_embed_without_ai_usage(
    clean_db, monkeypatch, order
):
    from unittest.mock import Mock

    from bot.cogs.ai import AICog

    h = await harness(clean_db, monkeypatch)
    h.cog.bot.user = SimpleNamespace(id=9, mention="<@9>")
    h.cog.bot.get_cog = lambda name: h.cog if name == "PriceWatchCog" else None
    h.message.content = "<@9> monster"
    h.message.mentions = [h.cog.bot.user]
    ai = AICog(h.cog.bot)
    get_ai = Mock(side_effect=AssertionError("Price keyword must not acquire paid AI"))
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", get_ai)
    if order == "ai_first":
        await ai.on_message(h.message)
        await h.cog.on_message(h.message)
    elif order == "prices_first":
        await h.cog.on_message(h.message)
        await ai.on_message(h.message)
    else:
        await asyncio.gather(ai.on_message(h.message), h.cog.on_message(h.message))
    assert len(h.messages) == 1 and h.messages[0].embed.fields
    h.fetcher.assert_awaited_once()
    get_ai.assert_not_called()
