"""Disabled Hall of Fame must stay inert even with a configured channel."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.cogs.hall_of_fame_cog import HallOfFameCog
from bot.database.database_service import database_service


@pytest.fixture
def cog(monkeypatch):
    monkeypatch.setattr(database_service, "pool", object())
    return HallOfFameCog(SimpleNamespace(config=SimpleNamespace(hall_of_fame_channel_id=321)))


@pytest.mark.asyncio
async def test_reaction_event_cannot_start_hof_work_when_disabled(cog, monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr(cog, "_check_message", check)
    reaction = SimpleNamespace(message=SimpleNamespace(guild=object()))
    await cog.on_reaction_add(reaction, SimpleNamespace())
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_check_cannot_enumerate_reactors_when_disabled(cog, monkeypatch):
    count = AsyncMock(return_value=50)
    monkeypatch.setattr(cog, "_effective_reaction_count", count)
    from bot.database.queries.hof_queries import HOFQueries

    was_posted = AsyncMock(return_value=False)
    monkeypatch.setattr(HOFQueries, "was_posted", was_posted)
    message = SimpleNamespace(
        id=123,
        guild=object(),
        author=SimpleNamespace(bot=False),
        channel=SimpleNamespace(id=99),
        reactions=[SimpleNamespace(count=50)],
    )
    await cog._check_message(message)
    count.assert_not_awaited()
    was_posted.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_post_cannot_read_or_write_database_when_disabled(cog, monkeypatch):
    from bot.database.queries.hof_queries import HOFQueries

    was_posted = AsyncMock(return_value=True)
    monkeypatch.setattr(HOFQueries, "was_posted", was_posted)
    await cog._post_to_hof(SimpleNamespace(id=123), 50)
    was_posted.assert_not_awaited()


@pytest.mark.asyncio
async def test_enabled_hof_reaction_still_reaches_existing_checker():
    cog = HallOfFameCog(SimpleNamespace(config=SimpleNamespace(hall_of_fame_enabled=True)))
    cog._check_message = AsyncMock()
    message = SimpleNamespace(guild=object())
    await cog.on_reaction_add(SimpleNamespace(message=message), SimpleNamespace())
    cog._check_message.assert_awaited_once_with(message)
