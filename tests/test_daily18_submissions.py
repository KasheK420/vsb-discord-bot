from __future__ import annotations

import pytest

from bot.utils.daily18_submissions import (
    QueueSource,
    SubmissionSource,
    choose_scheduled_source,
    parse_submission_url,
    validate_note,
)


@pytest.mark.parametrize(
    ("feed", "raw", "expected"),
    [
        (
            "holka",
            "https://WWW.REDGIFS.COM/watch/AbC123?utm_source=x#preview",
            SubmissionSource(
                feed="holka",
                source_kind="redgifs",
                source_id="AbC123",
                canonical_url="https://www.redgifs.com/watch/AbC123",
            ),
        ),
        (
            "holka",
            "https://redgifs.com/watch/Z9",
            SubmissionSource(
                feed="holka",
                source_kind="redgifs",
                source_id="Z9",
                canonical_url="https://www.redgifs.com/watch/Z9",
            ),
        ),
        (
            "anime",
            "https://danbooru.donmai.us/posts/123?foo=bar",
            SubmissionSource(
                feed="anime",
                source_kind="danbooru",
                source_id="123",
                canonical_url="https://danbooru.donmai.us/posts/123",
            ),
        ),
        (
            "anime",
            "https://konachan.com/post/show/456#x",
            SubmissionSource(
                feed="anime",
                source_kind="konachan",
                source_id="456",
                canonical_url="https://konachan.com/post/show/456",
            ),
        ),
        (
            "anime",
            "https://yande.re/post/show/789",
            SubmissionSource(
                feed="anime",
                source_kind="yandere",
                source_id="789",
                canonical_url="https://yande.re/post/show/789",
            ),
        ),
    ],
)
def test_parser_vraci_jedinou_kanonickou_identitu(feed, raw, expected):
    assert parse_submission_url(feed, raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://www.redgifs.com/watch/AbC123",
        "https://user:pass@www.redgifs.com/watch/AbC123",
        "https://www.redgifs.com:443/watch/AbC123",
        "https://www.redgifs.com.evil.example/watch/AbC123",
        "https://evilredgifs.com/watch/AbC123",
        "https://127.0.0.1/watch/AbC123",
        "https://www.redgifs.com/watch/AbC123/extra",
        "https://www.redgifs.com/watch/AbC%2F123",
        "https://www.redgifs.com/watch/%EF%BC%A1bc123",
        "https://www.redgifs.com/redirect?url=https://redgifs.com/watch/AbC123",
    ],
)
def test_parser_odmitne_nekanonickou_nebo_nebezpecnou_redgifs_identitu(raw):
    with pytest.raises(ValueError):
        parse_submission_url("holka", raw)


@pytest.mark.parametrize(
    ("feed", "raw"),
    [
        ("anime", "https://redgifs.com/watch/AbC123"),
        ("holka", "https://danbooru.donmai.us/posts/123"),
        ("kluk", "https://konachan.com/post/show/123"),
        ("sranda", "https://yande.re/post/show/123"),
        ("kluk", "https://redgifs.com/watch/AbC123"),
        ("sranda", "https://www.redgifs.com/watch/AbC123"),
        ("anime", "https://www.danbooru.donmai.us/posts/123"),
        ("anime", "https://danbooru.donmai.us/posts/-1"),
        ("anime", "https://konachan.com/post/show/12/extra"),
        ("anime", "https://unknown.example/posts/12"),
    ],
)
def test_parser_vynuti_feed_a_presny_allowlist(feed, raw):
    with pytest.raises(ValueError):
        parse_submission_url(feed, raw)


@pytest.mark.parametrize(
    "raw",
    [
        " https://www.redgifs.com/watch/Abc123",
        "https://www.redgifs.com/watch/Abc123 ",
        "\x00https://www.redgifs.com/watch/Abc123",
        "https://www.redgifs.com/watch/Abc123\n",
    ],
)
def test_parser_odmitne_whitespace_a_control_znaky_pred_url(raw):
    """URL parser must not inherit urlsplit's permissive whitespace normalization."""
    with pytest.raises(ValueError):
        parse_submission_url("holka", raw)


def test_poznamka_se_trimuje_a_ma_hard_limit():
    assert validate_note("  ahoj **moderatore**  ") == "ahoj **moderatore**"
    assert validate_note("   ") is None
    assert validate_note(None) is None
    assert validate_note("x" * 300) == "x" * 300
    with pytest.raises(ValueError):
        validate_note("x" * 301)


@pytest.mark.parametrize(
    ("last_source", "has_approved", "expected"),
    [
        (None, False, QueueSource.AUTO),
        (None, True, QueueSource.QUEUE),
        (QueueSource.AUTO, True, QueueSource.QUEUE),
        (QueueSource.QUEUE, True, QueueSource.AUTO),
        (QueueSource.QUEUE, False, QueueSource.AUTO),
    ],
)
def test_planovac_strida_frontu_a_auto(last_source, has_approved, expected):
    assert choose_scheduled_source(last_source, has_approved) is expected
