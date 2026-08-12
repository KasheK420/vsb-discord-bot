from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot.utils.daily18_components import (
    VOTE_DOWN_CUSTOM_ID,
    VOTE_UP_CUSTOM_ID,
    Daily18RatingView,
    replace_rating_field,
)
from bot.utils.daily18_rating import VoteSummary


def test_persistent_view_has_exactly_two_static_buttons_after_restart():
    first = Daily18RatingView(AsyncMock())
    restarted = Daily18RatingView(AsyncMock())

    assert first.timeout is None
    assert restarted.timeout is None
    assert [item.custom_id for item in first.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert [item.custom_id for item in restarted.children] == [
        "daily18:vote:up",
        "daily18:vote:down",
    ]


def test_summary_view_keeps_static_ids_and_exposes_authoritative_counts():
    view = Daily18RatingView(AsyncMock(), VoteSummary(12, 3))

    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert [item.emoji.name for item in view.children] == ["👍", "👎"]
    assert [item.label for item in view.children] == ["12", "3"]


def test_global_fallback_view_remains_label_free():
    view = Daily18RatingView(AsyncMock())

    assert [item.label for item in view.children] == [None, None]


@pytest.mark.asyncio
async def test_buttons_dispatch_validated_vote_value_to_injected_callback():
    callback = AsyncMock()
    view = Daily18RatingView(callback, VoteSummary(12, 3))
    interaction = SimpleNamespace()

    await view.children[0].callback(interaction)
    await view.children[1].callback(interaction)

    assert [call.args for call in callback.await_args_list] == [
        (interaction, 1),
        (interaction, -1),
    ]


def test_rating_refresh_changes_only_named_field_and_preserves_embed_content():
    embed = discord.Embed(
        title="Holka dne #4",
        description="video",
        url="https://www.redgifs.com/watch/Abc123",
        color=discord.Color.dark_red(),
    )
    embed.add_field(name="Kategorie", value="Solo Female", inline=True)
    embed.add_field(name="Hodnocení", value="Zatím bez hlasů", inline=False)
    embed.add_field(name="💡 Věděli jste?", value="Celý fakt", inline=False)
    embed.set_image(url="attachment://holka.gif")
    embed.set_footer(text="RedGifs • /daily18")
    before = embed.to_dict()

    updated = replace_rating_field(embed, VoteSummary(12, 2))

    assert embed.to_dict() == before
    assert [field.name for field in updated.fields] == [
        "Kategorie",
        "Hodnocení",
        "💡 Věděli jste?",
    ]
    assert updated.fields[1].value == "👍 12 · 👎 2 · 86 %"
    assert updated.fields[1].inline is False
    assert updated.image.url == "attachment://holka.gif"
    assert updated.footer.text == "RedGifs • /daily18"
    assert updated.title == "Holka dne #4"


def test_rating_refresh_fails_closed_when_named_field_is_missing():
    with pytest.raises(ValueError, match="Hodnocení"):
        replace_rating_field(discord.Embed(title="legacy"), VoteSummary(1, 0))
