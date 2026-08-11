"""Pure rating and bounded-learning helpers for Daily18 posts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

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
LEARNING_PROFILE_VERSION = 1

# This is intentionally a versioned source-code allowlist.  Database data may
# only adjust the bounded values attached to these existing policy tags.
LEARNABLE_TAGS = {
    "holka": frozenset({"solo", "female", "natural tits", "milf", "boobs", "tits", "pussy"}),
    "kluk": frozenset(
        {"solo", "male masturbation", "twink", "jerk off", "cock", "big dick", "daddy"}
    ),
    "sranda": frozenset({"r/nsfwfunny", "funny porn"}),
}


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


@dataclass(frozen=True)
class LearningProfile:
    """Validated, immutable optional adaptation for one approved RedGIFs feed."""

    feed: str
    query_multipliers: tuple[tuple[str, float], ...] = ()
    tag_affinities: tuple[tuple[str, float], ...] = ()
    eligible_vote_count: int = 0
    frozen: bool = False
    version: int = LEARNING_PROFILE_VERSION
    fallback_reason: str | None = None

    @classmethod
    def neutral(
        cls,
        feed: str,
        *,
        frozen: bool = False,
        fallback_reason: str | None = None,
    ) -> LearningProfile:
        return cls(feed=feed, frozen=frozen, fallback_reason=fallback_reason)

    @classmethod
    def from_aggregates(
        cls,
        feed: str,
        *,
        configured_queries: Iterable[str],
        query_rows: Iterable[Mapping[str, object]],
        tag_rows: Iterable[Mapping[str, object]],
        eligible_vote_count: int,
        frozen: bool = False,
        version: int = LEARNING_PROFILE_VERSION,
    ) -> LearningProfile:
        """Build a safe profile by intersecting aggregate data with source policy."""
        if (
            feed not in LEARNABLE_TAGS
            or frozen
            or version != LEARNING_PROFILE_VERSION
            or isinstance(eligible_vote_count, bool)
            or not isinstance(eligible_vote_count, int)
            or eligible_vote_count < 0
        ):
            return cls.neutral(feed, frozen=frozen)

        allowed_queries = frozenset(str(query) for query in configured_queries)
        query_values: dict[str, float] = {}
        for row in query_rows:
            query = row.get("query")
            if not isinstance(query, str) or query not in allowed_queries:
                continue
            try:
                likes = int(cast(Any, row.get("likes", 0)))
                dislikes = int(cast(Any, row.get("dislikes", 0)))
                query_values[query] = query_multiplier(likes, dislikes)
            except (TypeError, ValueError):
                continue

        tag_values: dict[str, float] = {}
        for row in tag_rows:
            tag = row.get("tag")
            if not isinstance(tag, str) or tag not in LEARNABLE_TAGS[feed]:
                continue
            try:
                likes = int(cast(Any, row.get("likes", 0)))
                dislikes = int(cast(Any, row.get("dislikes", 0)))
                voters = int(cast(Any, row.get("voters", 0)))
                tag_values[tag] = tag_affinity(likes, dislikes, voters)
            except (TypeError, ValueError):
                continue
        return cls(
            feed=feed,
            query_multipliers=tuple(sorted(query_values.items())),
            tag_affinities=tuple(sorted(tag_values.items())),
            eligible_vote_count=eligible_vote_count,
            frozen=False,
            version=version,
        )

    def is_active_for(self, feed: str) -> bool:
        return (
            self.feed == feed
            and feed in LEARNABLE_TAGS
            and not self.frozen
            and self.version == LEARNING_PROFILE_VERSION
            and self.fallback_reason is None
        )

    def rule_multiplier(self, query: str) -> float:
        if not self.is_active_for(self.feed):
            return 1.0
        return dict(self.query_multipliers).get(query, 1.0)

    def tag_bonus(self, tags: Iterable[str]) -> float:
        if not self.is_active_for(self.feed):
            return 0.0
        affinities = dict(self.tag_affinities)
        return clip_candidate_tag_bonus(
            sum(affinities.get(tag, 0.0) for tag in set(tags) & LEARNABLE_TAGS[self.feed])
        )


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
