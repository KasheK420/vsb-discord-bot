"""Hall of Fame rules (2026-11-07) and the disabled switch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.cogs.hall_of_fame_cog import HallOfFameCog, decide, hof_footer, is_public_source
from bot.database.database_service import database_service


def _config(**overrides):
    base = {
        "hall_of_fame_enabled": False,
        "hall_of_fame_channel_id": 321,
        "hall_of_fame_proposal_channel_id": 654,
        "hall_of_shame_channel_id": 987,
        "fame_star_threshold": 5,
        "fame_proposal_threshold": 5,
        "fame_max_age_days": 7,
        "guild_id": 1,
        "hall_of_fame_excluded_channel_ids": [690424189173235763],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def cog(monkeypatch):
    monkeypatch.setattr(database_service, "pool", object())
    return HallOfFameCog(SimpleNamespace(config=_config()))


def _payload(**kw):
    base = {
        "guild_id": 1,
        "channel_id": 10,
        "message_id": 123,
        "member": SimpleNamespace(bot=False),
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_disabled_hof_ignores_reactions(cog):
    cog._schedule = lambda *a: pytest.fail("must not schedule work when disabled")
    await cog.on_raw_reaction_add(_payload())


@pytest.mark.asyncio
async def test_enabled_hof_schedules_one_check_per_message(monkeypatch):
    monkeypatch.setattr(database_service, "pool", object())
    cog = HallOfFameCog(SimpleNamespace(config=_config(hall_of_fame_enabled=True)))
    calls = []
    cog._schedule = lambda ch, mid: calls.append((ch, mid))
    await cog.on_raw_reaction_add(_payload())
    await cog.on_raw_reaction_add(_payload(member=SimpleNamespace(bot=True)))
    await cog.on_raw_reaction_add(_payload(guild_id=2))
    await cog.on_raw_reaction_add(_payload(channel_id=321))  # the Hall itself
    await cog.on_raw_reaction_add(_payload(channel_id=690424189173235763))  # owner-excluded
    assert calls == [(10, 123)]


def test_excluded_channel_default_and_its_threads(monkeypatch):
    import discord

    from bot.utils.config import Config

    monkeypatch.delenv("HALL_OF_FAME_EXCLUDED_CHANNEL_IDS", raising=False)
    assert 690424189173235763 in Config().hall_of_fame_excluded_channel_ids

    the_guild = SimpleNamespace(default_role=object())
    the_parent = _Channel(id=690424189173235763, guild=the_guild, nsfw=False, public=True)

    class FakeThread(discord.Thread):
        # Plain class attributes shadow the read-only Thread properties.
        id = 5
        guild = the_guild
        parent = the_parent
        nsfw = False

        def __init__(self) -> None:
            pass

        def is_private(self) -> bool:
            return False

    assert not is_public_source(FakeThread(), {690424189173235763})


@pytest.mark.asyncio
async def test_disabled_hof_cannot_post(cog, monkeypatch):
    from bot.database.queries.hof_queries import HOFQueries

    was_posted = AsyncMock(return_value=False)
    monkeypatch.setattr(HOFQueries, "was_posted", was_posted)
    assert await cog._post_to_hof(SimpleNamespace(id=1), 50, source="stars") is False
    was_posted.assert_not_awaited()


@pytest.mark.parametrize(
    "stars,anyone,expected",
    [
        (5, 5, "hall"),
        (5, 20, "hall"),
        (4, 9, "propose"),
        (0, 5, "propose"),
        (4, 4, "none"),
        (0, 0, "none"),
    ],
)
def test_stars_go_straight_in_other_reactions_become_proposals(stars, anyone, expected):
    assert decide(stars, anyone, 5, 5) == expected


def test_footer_explains_automatic_stars():
    text = hof_footer(5, "stars")
    assert "5" in text and "automaticky" in text and "⭐" in text
    assert "admini" in hof_footer(5, "approved")


class _Channel(SimpleNamespace):
    def permissions_for(self, role):
        return SimpleNamespace(view_channel=self.public)


def test_only_public_non_nsfw_channels_feed_the_hall():
    guild = SimpleNamespace(default_role=object())
    public = _Channel(id=1, guild=guild, nsfw=False, public=True)
    private = _Channel(id=2, guild=guild, nsfw=False, public=False)
    nsfw = _Channel(id=3, guild=guild, nsfw=True, public=True)
    excluded = _Channel(id=4, guild=guild, nsfw=False, public=True)
    assert is_public_source(public, {4})
    assert not is_public_source(private, {4})
    assert not is_public_source(nsfw, {4})
    assert not is_public_source(excluded, {4})
    assert not is_public_source(None, set())
