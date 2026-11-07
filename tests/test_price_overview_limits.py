"""Overview pages must fit Discord message content, including the final footer."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest

from bot.cogs.price_watch_cog import PriceWatchCog, paginate_parts
from bot.services.price_watch_service import encode
from bot.utils.price_watch import Offer


def test_overview_body_leaves_room_for_navigation() -> None:
    pages = paginate_parts([str(i) + "x" * 900 for i in range(20)])
    assert all(len(page) <= 1800 for page in pages)


def test_single_large_block_is_not_dropped_or_sent_oversized() -> None:
    part = "x" * 4700
    pages = paginate_parts([part])
    assert "".join(pages) == part
    assert all(len(page) <= 1800 for page in pages)


def test_emoji_blocks_fit_a_conservative_utf16_budget() -> None:
    pages = paginate_parts(["🥤" * 1000])
    assert "".join(pages) == "🥤" * 1000
    assert all(len(page.encode("utf-16-le")) // 2 <= 1800 for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize("mentions", [False, True])
async def test_real_command_pages_all_offers_with_discord_sized_transport(
    monkeypatch: pytest.MonkeyPatch, mentions: bool
) -> None:
    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1))
    cog = PriceWatchCog(bot)
    cog.service = SimpleNamespace(pool=object())
    title = "@everyone @here <@123> " * 5 if mentions else "Kofola"
    product = {"id": 2, "title": title}
    offers = [
        Offer(
            "kofola",
            f"Shop {i}",
            Decimal("19.90"),
            Decimal("2"),
            1,
            date(2026, 10, 30),
            date(2026, 11, 6),
            "not_required",
            "lahev " + "x" * 180,
            f"https://www.kupi.cz/sleva/kofola#offer-{i}",
            "9413950",
        )
        for i in range(20)
    ]
    monkeypatch.setattr("bot.cogs.price_watch_cog.Q.products", AsyncMock(return_value=[product]))
    monkeypatch.setattr(
        "bot.cogs.price_watch_cog.Q.get_snapshot",
        AsyncMock(
            return_value={"offers": encode(offers), "checked_at": datetime.now(UTC), "error": None}
        ),
    )
    sent: list[str] = []

    async def strict_send(body: str, **kwargs: Any) -> None:
        if len(body.encode("utf-16-le")) // 2 > 2000:
            raise discord.HTTPException(
                SimpleNamespace(status=400, reason="Bad Request"),
                {"code": 50035, "message": "Invalid Form Body"},
            )
        assert kwargs["ephemeral"] is True
        assert kwargs["allowed_mentions"].to_dict()["parse"] == []
        sent.append(body)

    interaction = SimpleNamespace(
        guild_id=1,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=strict_send),
    )
    await PriceWatchCog.prehled.callback(cog, interaction)
    match = re.search(r"Strana 1/(\d+)", sent[0])
    assert match
    count = int(match[1])
    assert count > 1
    for page in range(2, count + 1):
        await PriceWatchCog.prehled.callback(cog, interaction, stranka=page)
    assert len(sent) == count
    text = "\n".join(sent)
    for i in range(20):
        assert text.count(f"https://www.kupi.cz/sleva/kofola#offer-{i})") == 1
    assert "@everyone" not in text and "@here" not in text and "<@123>" not in text
