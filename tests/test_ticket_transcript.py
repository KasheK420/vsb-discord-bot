"""
Unit tests for the ticket transcript helpers (bot.utils.ticket_transcript).

Context: since 2026-07-29 the bot also stores the actual conversation in a
ticket, not just the four lifecycle events. The `on_message` listener runs on
EVERY message on a 3,500-member server, so all decisions that can be made
without I/O live in pure functions there, and these tests are their safety net.

They cover what could silently corrupt data or privacy:

  * ticket thread detection (by id from memory, not by name),
  * building the content including attachments, and the "nothing to store" case,
  * truncation to 2000 characters so that the truncation is VISIBLE,
  * idempotence of the one-time archiving notice,
  * config normalization and the retention period.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ticket_transcript.py -v
"""

import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.ticket_transcript import (
    ATTACHMENT_PREFIX,
    DEFAULT_RETENTION_DAYS,
    EMBED_MARKER,
    KIND_MESSAGE,
    KIND_NOTICE,
    MAX_CONTENT_LEN,
    PANEL_NOTICE_LINE,
    STICKER_PREFIX,
    TICKETS_DEFAULTS,
    TRUNCATION_SUFFIX,
    archive_notice,
    build_message_content,
    format_attachment,
    is_expired,
    is_ticket_thread,
    needs_archive_notice,
    normalize_tickets_config,
    purge_tombstone,
    retention_cutoff,
    should_archive_message,
    truncate_content,
)

KNOWN = {111: 7, 222: 8}


# --------------------------------------------------------------------------- #
# Ticket thread detection
# --------------------------------------------------------------------------- #


def test_known_thread_is_a_ticket():
    assert is_ticket_thread(111, KNOWN) is True


def test_unknown_thread_is_not_a_ticket():
    assert is_ticket_thread(999, KNOWN) is False


def test_thread_id_may_arrive_as_string():
    """Discord gives an int, but a caller passing a string must not break it."""
    assert is_ticket_thread("111", KNOWN) is True


@pytest.mark.parametrize("bad", [None, "", "abc", object()])
def test_nonsense_thread_id_is_not_a_ticket(bad):
    assert is_ticket_thread(bad, KNOWN) is False


def test_empty_cache_means_nothing_is_archived():
    """Cache not loaded -> better nothing than guessing by thread name."""
    assert is_ticket_thread(111, {}) is False


# --------------------------------------------------------------------------- #
# should_archive_message: the whole on_message filter
# --------------------------------------------------------------------------- #


def _filter(**overrides):
    base = {
        "in_guild": True,
        "is_thread": True,
        "thread_id": 111,
        "known_threads": KNOWN,
        "author_is_bot": False,
        "is_system_message": False,
        "archiving_enabled": True,
    }
    base.update(overrides)
    return should_archive_message(**base)


def test_ordinary_ticket_message_is_archived():
    assert _filter() is True


def test_message_outside_a_thread_is_ignored():
    assert _filter(is_thread=False) is False


def test_message_in_a_non_ticket_thread_is_ignored():
    """The most important case: ordinary discussion threads must never be archived."""
    assert _filter(thread_id=999) is False


def test_dm_is_ignored():
    assert _filter(in_guild=False) is False


def test_bot_message_is_ignored():
    assert _filter(author_is_bot=True) is False


def test_system_message_is_ignored():
    assert _filter(is_system_message=True) is False


def test_archiving_can_be_switched_off():
    assert _filter(archiving_enabled=False) is False


# --------------------------------------------------------------------------- #
# truncate_content: a truncated result must show that it was truncated
# --------------------------------------------------------------------------- #


def test_short_text_survives_untouched():
    assert truncate_content("ahoj", 100) == "ahoj"


def test_text_exactly_at_the_limit_is_not_marked():
    text = "x" * 50
    assert truncate_content(text, 50) == text


def test_truncation_is_visible():
    out = truncate_content("x" * 500, 100)
    assert out.endswith(TRUNCATION_SUFFIX)
    assert len(out) <= 100


def test_truncation_never_exceeds_the_limit():
    for limit in (5, 13, 14, 20, 200):
        assert len(truncate_content("y" * 1000, limit)) <= limit


def test_absurdly_small_limit_does_not_produce_a_longer_string():
    """Marker does not fit -> bare cut, but never longer than the caller allowed."""
    assert truncate_content("abcdef", 3) == "abc"


# --------------------------------------------------------------------------- #
# build_message_content
# --------------------------------------------------------------------------- #


def test_plain_text_message():
    assert build_message_content("nefunguje mi verifikace") == "nefunguje mi verifikace"


def test_text_is_stripped():
    assert build_message_content("  ahoj \n") == "ahoj"


def test_empty_message_stores_nothing():
    """An empty row in the transcript looks like a lost message on the web."""
    assert build_message_content("") is None
    assert build_message_content(None) is None
    assert build_message_content("   \n  ") is None


def test_attachment_only_message_is_still_worth_storing():
    out = build_message_content("", [("screen.png", "https://cdn.example/screen.png")])
    assert out == f"{ATTACHMENT_PREFIX}screen.png — https://cdn.example/screen.png"


def test_attachment_is_appended_below_the_text():
    out = build_message_content("tady to je", [("a.png", "https://cdn.example/a.png")])
    assert out.splitlines() == [
        "tady to je",
        f"{ATTACHMENT_PREFIX}a.png — https://cdn.example/a.png",
    ]


def test_every_attachment_gets_its_own_line():
    out = build_message_content(
        "dva soubory",
        [("a.png", "https://e/a"), ("b.log", "https://e/b")],
    )
    assert len(out.splitlines()) == 3


def test_attachment_name_stays_on_one_line():
    out = format_attachment("divný\njméno", "https://e/x")
    assert "\n" not in out
    assert "divný jméno" in out


def test_attachment_without_a_name_is_labelled_anyway():
    assert format_attachment("", "https://e/x") == f"{ATTACHMENT_PREFIX}soubor — https://e/x"


def test_sticker_only_message_is_recorded():
    out = build_message_content("", sticker_names=["mrkev"])
    assert out == f"{STICKER_PREFIX}mrkev"


def test_embed_only_message_is_marked_not_dropped():
    out = build_message_content("", embed_count=1)
    assert out == EMBED_MARKER


def test_embed_marker_is_not_added_when_there_is_text():
    out = build_message_content("koukni sem", embed_count=1)
    assert EMBED_MARKER not in out


def test_long_message_is_truncated_to_the_same_limit_as_open():
    out = build_message_content("z" * 5000)
    assert len(out) <= MAX_CONTENT_LEN
    assert out.endswith(TRUNCATION_SUFFIX)


def test_attachment_links_survive_a_long_message():
    """The text is truncated, not the screenshot link; that is often what matters."""
    out = build_message_content("z" * 5000, [("screen.png", "https://cdn.example/screen.png")])
    assert len(out) <= MAX_CONTENT_LEN
    assert out.endswith("https://cdn.example/screen.png")
    assert TRUNCATION_SUFFIX in out


def test_wall_of_attachments_still_fits_the_limit():
    attachments = [(f"soubor{i}.png", "https://cdn.example/" + "q" * 300) for i in range(10)]
    out = build_message_content("krátký text", attachments)
    assert len(out) <= MAX_CONTENT_LEN


# --------------------------------------------------------------------------- #
# Notices to members
# --------------------------------------------------------------------------- #


def test_notice_says_what_happens_and_for_how_long():
    text = archive_notice(90)
    assert "administraci" in text  # who will see it
    assert "90" in text  # how long it stays there
    assert "ukládají" in text  # that it is stored at all


def test_notice_follows_the_configured_retention():
    assert "30" in archive_notice(30)


def test_panel_line_mentions_storing():
    assert "uklád" in PANEL_NOTICE_LINE


def test_ticket_without_a_notice_needs_one():
    assert needs_archive_notice(["open", "claim"]) is True


def test_ticket_that_was_told_is_not_told_twice():
    """Idempotence relies on a database record, not on an in-memory flag."""
    assert needs_archive_notice(["open", KIND_NOTICE, KIND_MESSAGE]) is False


def test_notice_check_survives_an_empty_history():
    assert needs_archive_notice([]) is True


# --------------------------------------------------------------------------- #
# Configuration and retention
# --------------------------------------------------------------------------- #


def test_defaults_archive_and_purge():
    cfg = normalize_tickets_config({})
    assert cfg == TICKETS_DEFAULTS
    assert cfg["retention_days"] == DEFAULT_RETENTION_DAYS


def test_config_is_always_complete():
    """The caller indexes it without `.get()`, so it must never be a partial dict."""
    for raw in (None, {}, [], "nesmysl", {"retention_days": 10}):
        cfg = normalize_tickets_config(raw)
        assert set(cfg) == {"archive_messages", "retention_days", "purge_enabled"}


def test_web_can_shorten_retention():
    assert normalize_tickets_config({"retention_days": 14})["retention_days"] == 14


def test_nonsense_retention_falls_back_to_the_default():
    assert normalize_tickets_config({"retention_days": "brzy"})["retention_days"] == (
        DEFAULT_RETENTION_DAYS
    )


def test_retention_is_clamped_to_something_sane():
    assert normalize_tickets_config({"retention_days": 0})["retention_days"] == 1
    assert normalize_tickets_config({"retention_days": -5})["retention_days"] == 1
    assert normalize_tickets_config({"retention_days": 10**9})["retention_days"] == 3650


def test_archiving_can_be_turned_off_from_the_web():
    assert normalize_tickets_config({"archive_messages": False})["archive_messages"] is False
    assert normalize_tickets_config({"archive_messages": "false"})["archive_messages"] is False


def test_cutoff_is_retention_days_ago():
    now = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
    assert retention_cutoff(now, 90) == now - timedelta(days=90)


def test_open_ticket_never_expires():
    """While the ticket is being handled, the transcript is working material, not an archive."""
    assert is_expired(None, datetime.now(UTC), 1) is False


def test_recently_closed_ticket_is_kept():
    now = datetime(2026, 7, 29, tzinfo=UTC)
    assert is_expired(now - timedelta(days=10), now, 90) is False


def test_long_closed_ticket_expires():
    now = datetime(2026, 7, 29, tzinfo=UTC)
    assert is_expired(now - timedelta(days=200), now, 90) is True


def test_tombstone_records_the_reason():
    assert "90" in purge_tombstone(90)
