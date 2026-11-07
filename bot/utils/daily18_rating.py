"""Pure rating and bounded-learning helpers for Daily18 posts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from types import MappingProxyType

LEARNING_WINDOW_DAYS = 90
MIN_MEMBER_AGE_DAYS = 7
MIN_TAG_DISTINCT_VOTERS = 3
QUERY_MULTIPLIER_MIN = 0.40
QUERY_MULTIPLIER_MAX = 2.00
QUERY_SIGNAL_SCALE = 1.20
TAG_AFFINITY_SCALE = 0.75
CANDIDATE_TAG_BONUS_MIN = -2.0
CANDIDATE_TAG_BONUS_MAX = 2.0
LEARNING_PRIOR = 8
LEARNING_PROFILE_VERSION = 1

# This is intentionally a versioned source-code allowlist.  Database data may
# only adjust the bounded values attached to these existing policy tags.
# The historical rooms "kluk" and "sranda" were removed; their DB rows remain
# readable, but learning is no longer computed for them.
LEARNABLE_TAGS = MappingProxyType(
    {
        "holka": frozenset(
            {
                "solo",
                "female",
                "natural tits",
                "milf",
                "boobs",
                "tits",
                "pussy",
                "amateur",
                "redhead",
                "blonde",
                "brunette",
                "curvy",
                "big ass",
                "lingerie",
                "shower",
                "outdoor",
            }
        ),
        # Booru tags (underscore form, casefolded), as stored with anime posts.
        "anime": frozenset(
            {
                "cat_ears",
                "cat_tail",
                "solo",
                "large_breasts",
                "medium_breasts",
                "thighhighs",
                "lingerie",
                "maid",
                "swimsuit",
                "bikini",
                "blush",
                "smile",
                "looking_at_viewer",
                "nude",
                "pussy",
                "nipples",
                "ass",
                "from_behind",
                "multiple_girls",
                "yuri",
            }
        ),
    }
)
LEARNABLE_QUERIES = MappingProxyType(
    {
        "holka": frozenset(
            {
                "Solo Female",
                "Natural Tits",
                "MILF",
                "Boobs",
                "Amateur",
                "Redhead",
                "Blonde",
                "Brunette",
                "Curvy",
                "Big Ass",
                "Lingerie",
                "Shower",
                "Outdoor",
            }
        ),
        # Anime has no query rules; only candidate tag affinities are learned.
        "anime": frozenset(),
    }
)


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
    """Validated, immutable optional adaptation for one approved learnable feed."""

    feed: str
    query_multipliers: tuple[tuple[str, float], ...] = ()
    tag_affinities: tuple[tuple[str, float], ...] = ()
    eligible_vote_count: int = 0
    frozen: bool = False
    version: int = LEARNING_PROFILE_VERSION
    fallback_reason: str | None = None

    def __post_init__(self) -> None:
        """Reject forged profile fields instead of trusting database-shaped data."""
        if type(self.version) is not int:
            raise ValueError("learning verze musí být celé číslo")
        if type(self.frozen) is not bool:
            raise ValueError("learning freeze musí být bool")
        if (
            isinstance(self.eligible_vote_count, bool)
            or not isinstance(self.eligible_vote_count, int)
            or self.eligible_vote_count < 0
        ):
            raise ValueError("learning vote count musí být nezáporné celé číslo")
        if not isinstance(self.query_multipliers, tuple) or not isinstance(
            self.tag_affinities, tuple
        ):
            raise ValueError("learning profile musí být neměnný")
        if self.feed not in LEARNABLE_TAGS and (self.query_multipliers or self.tag_affinities):
            raise ValueError("neznámý learning feed nesmí mít hodnoty")
        if self.version != LEARNING_PROFILE_VERSION and self.fallback_reason != "version_mismatch":
            raise ValueError("neznámá learning verze vyžaduje fallback")
        if self.version != LEARNING_PROFILE_VERSION and (
            self.query_multipliers or self.tag_affinities
        ):
            raise ValueError("neznámá learning verze nesmí mít hodnoty")
        query_keys: set[str] = set()
        for value in self.query_multipliers:
            if not isinstance(value, tuple) or len(value) != 2:
                raise ValueError("neplatný learning query záznam")
            query, multiplier = value
            if (
                not isinstance(query, str)
                or self.feed not in LEARNABLE_QUERIES
                or query not in LEARNABLE_QUERIES[self.feed]
                or query in query_keys
                or isinstance(multiplier, bool)
                or not isinstance(multiplier, (int, float))
                or not isfinite(multiplier)
                or not QUERY_MULTIPLIER_MIN <= float(multiplier) <= QUERY_MULTIPLIER_MAX
            ):
                raise ValueError("neplatná learning query hodnota")
            query_keys.add(query)
        tag_keys: set[str] = set()
        for value in self.tag_affinities:
            if not isinstance(value, tuple) or len(value) != 2:
                raise ValueError("neplatný learning tag záznam")
            tag, affinity = value
            if (
                not isinstance(tag, str)
                or self.feed not in LEARNABLE_TAGS
                or tag not in LEARNABLE_TAGS[self.feed]
                or tag in tag_keys
                or isinstance(affinity, bool)
                or not isinstance(affinity, (int, float))
                or not isfinite(affinity)
                or affinity == 0
                or not -TAG_AFFINITY_SCALE <= float(affinity) <= TAG_AFFINITY_SCALE
            ):
                raise ValueError("neplatná learning tag hodnota")
            tag_keys.add(tag)

    @classmethod
    def neutral(
        cls,
        feed: str,
        *,
        frozen: bool = False,
        fallback_reason: str | None = None,
        version: int = LEARNING_PROFILE_VERSION,
    ) -> LearningProfile:
        if type(version) is not int or type(frozen) is not bool:
            return cls(
                feed=feed,
                frozen=True,
                fallback_reason="invalid",
                version=LEARNING_PROFILE_VERSION,
            )
        if version != LEARNING_PROFILE_VERSION and fallback_reason is None:
            fallback_reason = "version_mismatch"
        return cls(feed=feed, frozen=frozen, fallback_reason=fallback_reason, version=version)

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
        if type(version) is not int or type(frozen) is not bool:
            return cls.neutral(feed, frozen=True, fallback_reason="invalid")
        if version != LEARNING_PROFILE_VERSION:
            return cls.neutral(
                feed, frozen=True, fallback_reason="version_mismatch", version=version
            )
        if (
            feed not in LEARNABLE_TAGS
            or type(eligible_vote_count) is not int
            or eligible_vote_count < 0
        ):
            return cls.neutral(feed, frozen=True, fallback_reason="invalid")

        try:
            allowed_queries = frozenset(str(query) for query in configured_queries)
            query_values: dict[str, float] = {}
            for row in query_rows:
                if not isinstance(row, Mapping):
                    return cls.neutral(feed, frozen=True, fallback_reason="invalid")
                query = row.get("query")
                if not isinstance(query, str) or query not in allowed_queries:
                    continue
                likes = _strict_aggregate_count(row, "likes")
                dislikes = _strict_aggregate_count(row, "dislikes")
                query_values[query] = query_multiplier(likes, dislikes)
            tag_values: dict[str, float] = {}
            for row in tag_rows:
                if not isinstance(row, Mapping):
                    return cls.neutral(feed, frozen=True, fallback_reason="invalid")
                tag = row.get("tag")
                if not isinstance(tag, str) or tag not in LEARNABLE_TAGS[feed]:
                    continue
                likes = _strict_aggregate_count(row, "likes")
                dislikes = _strict_aggregate_count(row, "dislikes")
                voters = _strict_aggregate_count(row, "voters")
                affinity = tag_affinity(likes, dislikes, voters)
                if affinity:
                    tag_values[tag] = affinity
            return cls(
                feed=feed,
                query_multipliers=tuple(sorted(query_values.items())),
                tag_affinities=tuple(sorted(tag_values.items())),
                eligible_vote_count=eligible_vote_count,
                frozen=frozen,
                version=version,
            )
        except (AttributeError, OverflowError, TypeError, ValueError):
            return cls.neutral(feed, frozen=True, fallback_reason="invalid")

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
            sum(affinities.get(tag, 0.0) for tag in sorted(set(tags) & LEARNABLE_TAGS[self.feed]))
        )


def _strict_aggregate_count(row: Mapping[str, object], key: str) -> int:
    """Accept only non-negative database integers; never coerce untrusted rows."""
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError("neplatný learning aggregate count")
    return value


def validate_vote(vote: int) -> int:
    """Return a valid stored vote or reject ambiguous numeric values."""
    if type(vote) is not int or vote not in (-1, 1):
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
    """Scale only an already-approved query's base weight.

    ``clamp(1 + 1.2 * signal, 0.40, 2.00)``; the +8 prior in the signal's
    denominator keeps small samples close to neutral.
    """
    value = 1.0 + QUERY_SIGNAL_SCALE * learning_signal(likes, dislikes)
    return min(QUERY_MULTIPLIER_MAX, max(QUERY_MULTIPLIER_MIN, value))


def tag_affinity(likes: int, dislikes: int, distinct_voters: int) -> float:
    """Return no tag signal until the anti-manipulation threshold of 3 distinct voters."""
    if type(distinct_voters) is not int or distinct_voters < 0:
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
