from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.cogs.price_watch_cog import PriceWatchCog, build_digest, paginate_parts
from bot.services.price_watch_service import Notification
from bot.utils.price_watch import Offer


def test_digest_limits_do_not_mark_omitted_offers_delivered():
    offer = Offer(
        "monster",
        "Tesco",
        Decimal("26"),
        Decimal(".5"),
        1,
        date(2026, 10, 29),
        date(2026, 11, 3),
        "required",
        "x" * 500,
        "https://www.kupi.cz/sleva/monster",
        "9413950",
        variant="assorted",
    )
    notes = [
        Notification({"id": i, "title": "Monster"}, offer, [], 0, None, "baleni") for i in range(50)
    ]
    embed, included = build_digest(notes)
    assert 0 < len(included) <= 8
    assert len(embed) <= 5500
    assert len(included) < len(notes)


def test_overview_pagination_keeps_every_offer_reachable():
    parts = [f"offer-{i}: " + ("x" * 900) for i in range(30)]
    pages = paginate_parts(parts)
    assert len(pages) > 1 and all(len(p) <= 3500 for p in pages)
    for part in parts:
        assert sum(part in page for page in pages) == 1


@pytest.mark.asyncio
async def test_price_commands_reject_other_guild_and_dm_before_db():
    messages = []

    async def respond(text, **kwargs):
        messages.append((text, kwargs))

    bot = SimpleNamespace(config=SimpleNamespace(guild_id=1))
    cog = PriceWatchCog(bot)
    interaction = SimpleNamespace(
        guild_id=2, user=SimpleNamespace(roles=[]), response=SimpleNamespace(send_message=respond)
    )
    assert not await cog.interaction_check(interaction)
    assert messages[0][1]["ephemeral"] is True
    interaction.guild_id = None
    assert not await cog.interaction_check(interaction)


@pytest.mark.asyncio
async def test_first_poll_runs_even_on_recently_booted_host(monkeypatch):
    calls = []

    async def refresh():
        calls.append("refresh")
        return []

    async def nothing(*args):
        pass

    cog = PriceWatchCog(SimpleNamespace(config=SimpleNamespace(guild_id=1)))
    cog.service = SimpleNamespace(settings=lambda: {"interval_hours": 6}, refresh=refresh)
    cog.recover_uncertain = nothing
    cog.deliver = nothing
    monkeypatch.setattr("bot.cogs.price_watch_cog.time.monotonic", lambda: 10)
    await PriceWatchCog.check_prices.coro(cog)
    assert calls == ["refresh"]
