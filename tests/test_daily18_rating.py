from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from bot.utils.daily18_rating import (
    CANDIDATE_TAG_BONUS_MAX,
    CANDIDATE_TAG_BONUS_MIN,
    LEARNING_WINDOW_DAYS,
    MIN_TAG_DISTINCT_VOTERS,
    QUERY_MULTIPLIER_MAX,
    QUERY_MULTIPLIER_MIN,
    TAG_AFFINITY_SCALE,
    Daily18Post,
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
    [(1000, 0, 1.30), (0, 1000, 0.70), (0, 0, 1.0)],
)
def test_query_multiplier_is_neutral_prior_and_clamped(likes, dislikes, expected):
    assert query_multiplier(likes, dislikes) == pytest.approx(expected)


def test_tag_affinity_requires_five_eligible_votes_and_is_clamped():
    assert tag_affinity(100, 0, MIN_TAG_DISTINCT_VOTERS - 1) == 0.0
    assert tag_affinity(1000, 0, MIN_TAG_DISTINCT_VOTERS) == pytest.approx(
        TAG_AFFINITY_SCALE * (1000 / 1008)
    )
    assert clip_candidate_tag_bonus(99.0) == CANDIDATE_TAG_BONUS_MAX
    assert clip_candidate_tag_bonus(-99.0) == CANDIDATE_TAG_BONUS_MIN


def test_public_rating_constants_match_bounded_policy():
    assert LEARNING_WINDOW_DAYS == 90
    assert QUERY_MULTIPLIER_MIN == 0.70
    assert QUERY_MULTIPLIER_MAX == 1.30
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
