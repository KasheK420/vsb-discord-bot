"""Pure rating and bounded-learning helpers for Daily18 posts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

LEARNING_WINDOW_DAYS = 90
MIN_MEMBER_AGE_DAYS = 7
MIN_TAG_DISTINCT_VOTERS = 5
QUERY_MULTIPLIER_MIN = 0.70
QUERY_MULTIPLIER_MAX = 1.30
QUERY_SIGNAL_SCALE = 0.60
TAG_AFFINITY_SCALE = 0.75
CANDIDATE_TAG_BONUS_MIN = -2.0
CANDIDATE_TAG_BONUS_MAX = 2.0
LEARNING_PRIOR = 8


@dataclass(frozen=True)
class VoteSummary:
    """Anonymous public totals retained after individual vote cleanup."""

    likes: int
    dislikes: int

    def __post_init__(self) -> None:
        if isinstance(self.likes, bool) or isinstance(self.dislikes, bool):
            raise ValueError("počty hlasů musí být nezáporné celé hodnoty")
        if not isinstance(self.likes, int) or not isinstance(self.dislikes, int):
            raise ValueError("počty hlasů musí být nezáporné celé hodnoty")
        if self.likes < 0 or self.dislikes < 0:
            raise ValueError("počty hlasů musí být nezáporné")


@dataclass(frozen=True)
class Daily18Post:
    """Authoritative scope, age and anonymous rating for a posted message."""

    message_id: int
    guild_id: int
    channel_id: int
    posted_at: datetime
    summary: VoteSummary

    def is_voting_open(self, now: datetime) -> bool:
        try:
            return now < self.posted_at + timedelta(days=LEARNING_WINDOW_DAYS)
        except TypeError:
            return False


def validate_vote(vote: int) -> int:
    """Return a valid stored vote or reject ambiguous numeric values."""
    if isinstance(vote, bool) or vote not in (-1, 1):
        raise ValueError("hlas musí být -1 nebo 1")
    return vote


def je_hlas_zpusobily(joined_at: datetime | None, now: datetime) -> bool:
    """Whether a member has been present for seven complete days."""
    if joined_at is None:
        return False
    try:
        return now - joined_at >= timedelta(days=MIN_MEMBER_AGE_DAYS)
    except TypeError:
        return False


def _validated_counts(likes: int, dislikes: int) -> VoteSummary:
    return VoteSummary(likes=likes, dislikes=dislikes)


def learning_signal(likes: int, dislikes: int) -> float:
    """Return a bounded signal with a neutral eight-vote prior."""
    summary = _validated_counts(likes, dislikes)
    return (summary.likes - summary.dislikes) / (summary.likes + summary.dislikes + LEARNING_PRIOR)


def query_multiplier(likes: int, dislikes: int) -> float:
    """Scale only an already-approved query's base weight."""
    value = 1.0 + QUERY_SIGNAL_SCALE * learning_signal(likes, dislikes)
    return min(QUERY_MULTIPLIER_MAX, max(QUERY_MULTIPLIER_MIN, value))


def tag_affinity(likes: int, dislikes: int, distinct_voters: int) -> float:
    """Return no tag signal until the anti-manipulation voter threshold."""
    if isinstance(distinct_voters, bool) or distinct_voters < 0:
        raise ValueError("počet hlasujících musí být nezáporný")
    if distinct_voters < MIN_TAG_DISTINCT_VOTERS:
        return 0.0
    value = TAG_AFFINITY_SCALE * learning_signal(likes, dislikes)
    return min(TAG_AFFINITY_SCALE, max(-TAG_AFFINITY_SCALE, value))


def clip_candidate_tag_bonus(value: float) -> float:
    """Bound the combined allowlisted-tag contribution to candidate quality."""
    return min(CANDIDATE_TAG_BONUS_MAX, max(CANDIDATE_TAG_BONUS_MIN, float(value)))


def format_vote_summary(summary: VoteSummary) -> str:
    """Format an anonymous public rating for one Discord embed field."""
    total = summary.likes + summary.dislikes
    if total == 0:
        return "Zatím bez hlasů"
    positive_percent = round(100 * summary.likes / total)
    return f"👍 {summary.likes} · 👎 {summary.dislikes} · {positive_percent} %"
