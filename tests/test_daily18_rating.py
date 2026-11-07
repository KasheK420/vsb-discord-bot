from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import nan

import pytest

from bot.utils.daily18_rating import (
    CANDIDATE_TAG_BONUS_MAX,
    CANDIDATE_TAG_BONUS_MIN,
    LEARNABLE_TAGS,
    LEARNING_PRIOR,
    LEARNING_WINDOW_DAYS,
    MIN_TAG_DISTINCT_VOTERS,
    QUERY_MULTIPLIER_MAX,
    QUERY_MULTIPLIER_MIN,
    QUERY_SIGNAL_SCALE,
    TAG_AFFINITY_SCALE,
    Daily18Post,
    LearningProfile,
    VoteSummary,
    clip_candidate_tag_bonus,
    format_vote_summary,
    je_hlas_zpusobily,
    learning_signal,
    query_multiplier,
    tag_affinity,
    validate_vote,
)


def test_summary_without_votes_is_human_readable():
    assert format_vote_summary(VoteSummary(0, 0)) == "Zatím bez hlasů"


def test_summary_shows_counts_and_positive_percentage():
    assert format_vote_summary(VoteSummary(12, 2)) == "👍 12 · 👎 2 · 86 %"


def test_vote_summary_rejects_negative_totals():
    with pytest.raises(ValueError, match="nezáporné"):
        VoteSummary(-1, 0)


@pytest.mark.parametrize("vote", [-1, 1])
def test_only_two_vote_values_are_valid(vote):
    assert validate_vote(vote) == vote


@pytest.mark.parametrize("vote", [-2, 0, 2, True])
def test_other_vote_values_are_rejected(vote):
    with pytest.raises(ValueError, match="-1 nebo 1"):
        validate_vote(vote)


def test_vote_neprijme_float_ktery_se_rovna_povolenemu_intu():
    with pytest.raises(ValueError):
        validate_vote(1.0)


def test_member_must_be_present_seven_full_days_for_learning():
    now = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)

    assert je_hlas_zpusobily(now - timedelta(days=7), now) is True
    assert je_hlas_zpusobily(now - timedelta(days=7) + timedelta(microseconds=1), now) is False
    assert je_hlas_zpusobily(None, now) is False


@pytest.mark.parametrize(
    ("likes", "dislikes", "expected"),
    [(8, 0, 0.5), (0, 8, -0.5), (0, 0, 0.0)],
)
def test_learning_signal_uses_neutral_prior(likes, dislikes, expected):
    assert learning_signal(likes, dislikes) == expected


@pytest.mark.parametrize(
    ("likes", "dislikes", "expected"),
    [(1000, 0, 2.00), (0, 1000, 0.40), (0, 0, 1.0), (8, 0, 1.6), (0, 8, 0.4)],
)
def test_query_multiplier_is_neutral_prior_and_clamped(likes, dislikes, expected):
    assert query_multiplier(likes, dislikes) == pytest.approx(expected)


def test_tag_affinity_requires_three_eligible_votes_and_is_clamped():
    assert MIN_TAG_DISTINCT_VOTERS == 3
    assert tag_affinity(100, 0, MIN_TAG_DISTINCT_VOTERS - 1) == 0.0
    assert tag_affinity(1000, 0, MIN_TAG_DISTINCT_VOTERS) == pytest.approx(
        TAG_AFFINITY_SCALE * (1000 / 1008)
    )
    assert clip_candidate_tag_bonus(99.0) == CANDIDATE_TAG_BONUS_MAX
    assert clip_candidate_tag_bonus(-99.0) == CANDIDATE_TAG_BONUS_MIN


@pytest.mark.parametrize("distinct_voters", [5.0, True, False])
def test_tag_affinity_vyzaduje_presny_celociselny_pocet_volicu(distinct_voters):
    with pytest.raises(ValueError):
        tag_affinity(5, 0, distinct_voters)


def test_public_rating_constants_match_bounded_policy():
    assert LEARNING_WINDOW_DAYS == 90
    assert QUERY_MULTIPLIER_MIN == 0.40
    assert QUERY_MULTIPLIER_MAX == 2.00
    assert QUERY_SIGNAL_SCALE == 1.20
    assert LEARNING_PRIOR == 8
    assert (CANDIDATE_TAG_BONUS_MIN, CANDIDATE_TAG_BONUS_MAX) == (-2.0, 2.0)


def test_post_voting_window_uses_immutable_posted_at_boundary():
    posted_at = datetime(2026, 5, 13, 12, tzinfo=UTC)
    post = Daily18Post(
        message_id=1,
        guild_id=2,
        channel_id=3,
        posted_at=posted_at,
        summary=VoteSummary(4, 1),
    )

    assert post.is_voting_open(posted_at + timedelta(days=90) - timedelta(microseconds=1))
    assert not post.is_voting_open(posted_at + timedelta(days=90))


def test_learning_profile_ignores_unknown_keys_and_requires_exact_tag_allowlist():
    """A database row cannot create a new query or tag preference."""
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=("Solo Female", "Natural Tits"),
        query_rows=(
            {"query": "Solo Female", "likes": 1000, "dislikes": 0},
            {"query": "not configured", "likes": 1000, "dislikes": 0},
        ),
        tag_rows=(
            {"tag": "natural tits", "likes": 8, "dislikes": 0, "voters": 5},
            {"tag": "injected tag", "likes": 8, "dislikes": 0, "voters": 99},
        ),
        eligible_vote_count=9,
    )

    assert profile.rule_multiplier("Solo Female") == pytest.approx(2.00)
    assert profile.rule_multiplier("not configured") == 1.0
    assert profile.tag_bonus(("natural tits", "injected tag")) == pytest.approx(0.375)
    assert "injected tag" not in dict(profile.tag_affinities)
    assert LEARNABLE_TAGS["holka"] == frozenset(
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
    )
    assert set(LEARNABLE_TAGS) == {"holka", "anime"}


def test_learning_profile_is_neutral_when_frozen_invalid_or_removed_feed():
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=("Solo Female",),
        query_rows=({"query": "Solo Female", "likes": 99, "dislikes": 0},),
        tag_rows=({"tag": "solo", "likes": 99, "dislikes": 0, "voters": 5},),
        eligible_vote_count=5,
        frozen=True,
    )

    assert profile.is_active_for("holka") is False
    assert profile.tag_bonus(("solo",)) == 0.0
    assert LearningProfile.neutral("anime").is_active_for("anime") is True
    assert LearningProfile.neutral("anime", frozen=True).is_active_for("anime") is False
    for removed in ("kluk", "sranda"):
        assert LearningProfile.neutral(removed).is_active_for(removed) is False
        assert (
            LearningProfile.from_aggregates(
                removed,
                configured_queries=(),
                query_rows=(),
                tag_rows=({"tag": "solo", "likes": 99, "dislikes": 0, "voters": 5},),
                eligible_vote_count=5,
            ).fallback_reason
            == "invalid"
        )


def test_anime_profile_learns_only_allowlisted_booru_tags():
    profile = LearningProfile.from_aggregates(
        "anime",
        configured_queries=(),
        query_rows=({"query": "Solo Female", "likes": 99, "dislikes": 0},),
        tag_rows=(
            {"tag": "cat_ears", "likes": 8, "dislikes": 0, "voters": 3},
            {"tag": "maid", "likes": 0, "dislikes": 8, "voters": 3},
            {"tag": "school_uniform", "likes": 99, "dislikes": 0, "voters": 99},
            {"tag": "small_breasts", "likes": 99, "dislikes": 0, "voters": 99},
            {"tag": "thighhighs", "likes": 99, "dislikes": 0, "voters": 2},
        ),
        eligible_vote_count=16,
    )

    assert profile.is_active_for("anime")
    assert profile.query_multipliers == ()
    assert dict(profile.tag_affinities) == {
        "cat_ears": pytest.approx(0.375),
        "maid": pytest.approx(-0.375),
    }
    assert profile.tag_bonus(("cat_ears", "school_uniform", "maid")) == pytest.approx(0.0)
    assert "school_uniform" not in LEARNABLE_TAGS["anime"]
    assert "small_breasts" not in LEARNABLE_TAGS["anime"]


def test_learning_allowlist_and_profile_reject_mutation_invalid_values_and_version_mismatch():
    with pytest.raises(TypeError):
        LEARNABLE_TAGS["novy"] = frozenset()  # type: ignore[index]
    with pytest.raises(ValueError):
        LearningProfile("holka", query_multipliers=(("Solo Female", nan),))
    with pytest.raises(ValueError):
        LearningProfile("holka", query_multipliers=(("Solo Female", 0.0),))
    with pytest.raises(ValueError):
        LearningProfile("holka", query_multipliers=(("injected", 1.1),))
    with pytest.raises(ValueError):
        LearningProfile("holka", tag_affinities=(("injected", 0.1),))

    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=("Solo Female",),
        query_rows=({"query": "Solo Female", "likes": 8, "dislikes": 0},),
        tag_rows=(),
        eligible_vote_count=1,
        version=999,
    )

    assert profile.is_active_for("holka") is False
    assert profile.fallback_reason == "version_mismatch"


def test_tag_bonus_is_deterministic_regardless_of_input_tag_order():
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=(),
        query_rows=(),
        tag_rows=(
            {"tag": "solo", "likes": 1000, "dislikes": 0, "voters": 5},
            {"tag": "female", "likes": 0, "dislikes": 1000, "voters": 5},
        ),
        eligible_vote_count=5,
    )
    assert profile.tag_bonus(("solo", "female")) == profile.tag_bonus(("female", "solo"))


@pytest.mark.parametrize(
    "field,value", [("version", True), ("version", 1.0), ("version", "1"), ("frozen", 1)]
)
def test_learning_profile_requires_exact_version_and_frozen_types(field, value):
    with pytest.raises(ValueError):
        LearningProfile("holka", **{field: value})


def test_learning_profile_factory_fails_closed_on_invalid_aggregate_values():
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=("Solo Female",),
        query_rows=({"query": "Solo Female", "likes": float("inf"), "dislikes": 0},),
        tag_rows=(),
        eligible_vote_count=1,
    )

    assert profile.is_active_for("holka") is False
    assert profile.fallback_reason == "invalid"


@pytest.mark.parametrize(
    "kind,field,value",
    [
        *(
            ("query", field, value)
            for field in ("likes", "dislikes")
            for value in (True, 1.0, "1", Decimal("1"), float("inf"), -1, None)
        ),
        *(
            ("tag", field, value)
            for field in ("likes", "dislikes", "voters")
            for value in (True, 1.0, "1", Decimal("1"), float("inf"), -1, None)
        ),
    ],
)
def test_learning_profile_factory_rejects_coercible_non_integer_aggregate_counts(
    kind, field, value
):
    query_rows = ({"query": "Solo Female", "likes": 1, "dislikes": 0},)
    tag_rows = ({"tag": "solo", "likes": 1, "dislikes": 0, "voters": 5},)
    if kind == "query":
        row = dict(query_rows[0])
        row[field] = value
        query_rows = (row,)
    else:
        row = dict(tag_rows[0])
        row[field] = value
        tag_rows = (row,)

    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=("Solo Female",),
        query_rows=query_rows,
        tag_rows=tag_rows,
        eligible_vote_count=5,
    )

    assert profile.is_active_for("holka") is False
    assert profile.fallback_reason == "invalid"
