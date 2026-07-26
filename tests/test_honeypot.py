"""
Unit tests for the honeypot's decision logic (bot.cogs.honeypot_cog).

Only the Discord-free helpers are covered here: which action an offence count
maps to, who is immune, and how the pre-deletion archive is rendered. The cog's
Discord plumbing is exercised manually against the live guild.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_honeypot.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.honeypot_cog import (  # noqa: E402
    BULK_DELETE_CHUNK,
    MUTE_DURATION_SECONDS,
    PURGE_WINDOW_SECONDS,
    decide_action,
    format_purge_summary,
    is_immune,
    truncate_archive,
)
from bot.services.message_index_service import DEFAULT_MAX_PER_USER  # noqa: E402

# --------------------------------------------------------------------------- #
# Escalation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "count,expected",
    [(1, "mute"), (2, "kick"), (3, "ban")],
)
def test_escalation_ladder(count, expected):
    assert decide_action(count) == expected


def test_counts_beyond_three_keep_banning():
    """No milder step exists past 3 — returning something else would no-op."""
    assert decide_action(4) == "ban"
    assert decide_action(99) == "ban"


def test_zero_or_negative_count_is_treated_as_first_offence():
    """A DB outage makes record_offense return 1; anything odd must fail safe."""
    assert decide_action(0) == "mute"
    assert decide_action(-5) == "mute"


# --------------------------------------------------------------------------- #
# Immunity
# --------------------------------------------------------------------------- #


def _immune(**overrides):
    base = {
        "is_bot": False,
        "is_webhook": False,
        "member_role_ids": set(),
        "privileged_role_ids": {10, 20},
        "has_admin_permission": False,
    }
    base.update(overrides)
    return is_immune(**base)


def test_plain_member_is_not_immune():
    assert _immune(member_role_ids={99}) is False


def test_bots_and_webhooks_are_immune():
    assert _immune(is_bot=True) is True
    assert _immune(is_webhook=True) is True


def test_privileged_role_grants_immunity():
    assert _immune(member_role_ids={99, 20}) is True


def test_administrator_permission_grants_immunity():
    """Discord refuses to punish someone above the bot, so never even try."""
    assert _immune(has_admin_permission=True) is True


def test_member_with_no_roles_and_no_perms_is_punishable():
    assert _immune() is False


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def test_purge_summary_counts_messages_and_channels():
    assert format_purge_summary({1: [1, 2], 2: [3]}) == "3 zpráv v 2 kanálech"


def test_purge_summary_handles_nothing_to_delete():
    assert format_purge_summary({}) == "žádné další zprávy"


def test_archive_renders_channel_and_content():
    out = truncate_archive([{"channel_id": 42, "content": "ahoj"}])
    assert "<#42>" in out
    assert "ahoj" in out


def test_archive_replaces_newlines_so_the_embed_stays_readable():
    out = truncate_archive([{"channel_id": 1, "content": "a\nb\nc"}])
    assert "\n" not in out.split(": ", 1)[1]


def test_archive_marks_empty_content():
    out = truncate_archive([{"channel_id": 1, "content": ""}])
    assert "_(bez textu)_" in out


def test_archive_respects_the_character_budget():
    entries = [{"channel_id": 1, "content": "x" * 150} for _ in range(50)]
    out = truncate_archive(entries, limit=500)
    assert len(out) <= 560  # budget plus the trailing "a další" line
    assert "a další" in out


def test_archive_of_nothing():
    assert truncate_archive([]) == "_(žádný obsah)_"


def test_long_single_message_is_clipped():
    out = truncate_archive([{"channel_id": 1, "content": "y" * 500}])
    assert "…" in out
    assert len(out) < 250


# --------------------------------------------------------------------------- #
# Constants that encode Discord's limits
# --------------------------------------------------------------------------- #


def test_bulk_delete_chunk_respects_discord_limit():
    """
    Discord caps bulk delete at 100, and discord.py raises ClientException —
    not HTTPException — when handed more, so the except clause would not catch
    it. The purge chunks instead; this pins the chunk size.
    """
    assert 1 < BULK_DELETE_CHUNK <= 100


def test_a_full_index_needs_more_than_one_chunk():
    """
    The index holds up to 500 messages per user, so a purge genuinely can
    exceed one bulk-delete call. If this ever stopped being true the chunking
    would be dead code and the limit could silently regress.
    """
    assert DEFAULT_MAX_PER_USER > BULK_DELETE_CHUNK


def test_purge_window_is_within_bulk_delete_age_limit():
    """Bulk delete refuses messages older than 14 days; 30 minutes is safe."""
    assert PURGE_WINDOW_SECONDS < 14 * 24 * 3600


def test_mute_is_within_discord_timeout_maximum():
    """Discord rejects a timeout longer than 28 days."""
    assert 0 < MUTE_DURATION_SECONDS <= 28 * 24 * 3600
