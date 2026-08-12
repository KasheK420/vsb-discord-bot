"""Restart-safe Discord components for Daily18 community ratings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import discord

from bot.utils.daily18_rating import VoteSummary, format_vote_summary, validate_vote

VOTE_UP_CUSTOM_ID = "daily18:vote:up"
VOTE_DOWN_CUSTOM_ID = "daily18:vote:down"
RATING_FIELD_NAME = "Hodnocení"

VoteCallback = Callable[[discord.Interaction, int], Awaitable[None]]


class _Daily18VoteButton(discord.ui.Button):
    def __init__(
        self,
        *,
        vote: int,
        custom_id: str,
        emoji: str,
        style: discord.ButtonStyle,
        vote_callback: VoteCallback,
        label: str | None = None,
    ) -> None:
        super().__init__(custom_id=custom_id, emoji=emoji, label=label, style=style)
        self._vote = validate_vote(vote)
        self._vote_callback = vote_callback

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._vote_callback(interaction, self._vote)


class Daily18RatingView(discord.ui.View):
    """One global persistent view whose static IDs survive process restarts."""

    def __init__(
        self,
        vote_callback: VoteCallback,
        summary: VoteSummary | None = None,
    ) -> None:
        super().__init__(timeout=None)
        labels = (
            (None, None)
            if summary is None
            else (str(summary.likes), str(summary.dislikes))
        )
        self.add_item(
            _Daily18VoteButton(
                vote=1,
                custom_id=VOTE_UP_CUSTOM_ID,
                emoji="👍",
                label=labels[0],
                style=discord.ButtonStyle.success,
                vote_callback=vote_callback,
            )
        )
        self.add_item(
            _Daily18VoteButton(
                vote=-1,
                custom_id=VOTE_DOWN_CUSTOM_ID,
                emoji="👎",
                label=labels[1],
                style=discord.ButtonStyle.danger,
                vote_callback=vote_callback,
            )
        )


def replace_rating_field(embed: discord.Embed, summary: VoteSummary) -> discord.Embed:
    """Clone an embed and replace only its named public-rating field."""
    updated = discord.Embed.from_dict(embed.to_dict())
    for index, field in enumerate(updated.fields):
        if field.name == RATING_FIELD_NAME:
            updated.set_field_at(
                index,
                name=field.name,
                value=format_vote_summary(summary),
                inline=field.inline,
            )
            return updated
    raise ValueError(f"embed neobsahuje pole {RATING_FIELD_NAME!r}")
