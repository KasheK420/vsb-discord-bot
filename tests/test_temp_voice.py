"""
Unit tests for the pure (Discord/DB-free) building blocks of the temp voice cog:

  * temp_channel_name  — prefix, whitespace handling, fallback, truncation,
  * sanitize_rename    — trim, empty/over-long rejection,
  * clamp_user_limit   — [0, 99] bounds + 0 = unlimited,
  * is_owner           — ownership check,
  * should_delete_channel — empty-channel teardown decision.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_temp_voice.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.temp_voice_logic import (  # noqa: E402
    MAX_CHANNEL_NAME,
    can_claim_ownership,
    clamp_user_limit,
    is_owner,
    pick_new_owner,
    sanitize_rename,
    should_delete_channel,
    temp_channel_name,
)


# --------------------------------------------------------------------------- #
# temp_channel_name
# --------------------------------------------------------------------------- #

def test_temp_channel_name_basic():
    assert temp_channel_name("Lukas") == "🔊 Lukas"


def test_temp_channel_name_collapses_and_trims_whitespace():
    assert temp_channel_name("  Lukas   Majoros  ") == "🔊 Lukas Majoros"


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_temp_channel_name_empty_falls_back(bad):
    assert temp_channel_name(bad) == "🔊 uživatel"


def test_temp_channel_name_truncated_within_discord_limit():
    long = "x" * 200
    name = temp_channel_name(long)
    assert len(name) <= MAX_CHANNEL_NAME
    assert name.startswith("🔊 ")


# --------------------------------------------------------------------------- #
# sanitize_rename
# --------------------------------------------------------------------------- #

def test_sanitize_rename_ok():
    assert sanitize_rename("  Moje   herna ") == "Moje herna"


@pytest.mark.parametrize("bad", ["", "   ", None])
def test_sanitize_rename_empty_raises(bad):
    with pytest.raises(ValueError):
        sanitize_rename(bad)


def test_sanitize_rename_too_long_raises():
    with pytest.raises(ValueError):
        sanitize_rename("a" * (MAX_CHANNEL_NAME + 1))


# --------------------------------------------------------------------------- #
# clamp_user_limit
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "given,expected",
    [
        (0, 0),
        (5, 5),
        (99, 99),
        (100, 99),     # capped
        (1000, 99),    # capped
        (-1, 0),       # floored
        (-50, 0),      # floored
    ],
)
def test_clamp_user_limit(given, expected):
    assert clamp_user_limit(given) == expected


def test_clamp_user_limit_garbage_defaults_to_zero():
    assert clamp_user_limit("not-a-number") == 0  # type: ignore[arg-type]
    assert clamp_user_limit(None) == 0  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# is_owner
# --------------------------------------------------------------------------- #

def test_is_owner_true():
    assert is_owner(123, 123) is True


def test_is_owner_false():
    assert is_owner(123, 456) is False


def test_is_owner_string_coercion():
    # Discord ids sometimes arrive as strings; comparison must still work.
    assert is_owner("789", 789) is True  # type: ignore[arg-type]


def test_is_owner_garbage_is_false():
    assert is_owner(None, 1) is False  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# should_delete_channel
# --------------------------------------------------------------------------- #

def test_should_delete_when_empty():
    assert should_delete_channel([]) is True
    assert should_delete_channel(None) is True  # type: ignore[arg-type]


def test_should_not_delete_with_members():
    assert should_delete_channel([111]) is False
    assert should_delete_channel([111, 222, 333]) is False


def test_should_delete_ignores_none_entries():
    assert should_delete_channel([None, None]) is True  # type: ignore[list-item]
    assert should_delete_channel([None, 5]) is False  # type: ignore[list-item]


# --------------------------------------------------------------------------- #
# can_claim_ownership
# --------------------------------------------------------------------------- #

def test_can_claim_when_owner_absent_and_claimer_present():
    # owner 1 left; claimer 2 is in the channel -> may claim.
    assert can_claim_ownership(1, [2, 3], 2) is True


def test_cannot_claim_when_owner_still_present():
    assert can_claim_ownership(1, [1, 2], 2) is False


def test_cannot_claim_when_claimer_not_present():
    assert can_claim_ownership(1, [3, 4], 2) is False


def test_cannot_claim_own_channel():
    assert can_claim_ownership(2, [2, 3], 2) is False


def test_can_claim_string_ids():
    assert can_claim_ownership("1", ["2"], "2") is True


def test_can_claim_garbage_is_false():
    assert can_claim_ownership(None, [2], 2) is False  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# pick_new_owner
# --------------------------------------------------------------------------- #

def test_pick_new_owner_returns_first_remaining():
    assert pick_new_owner(1, [2, 3]) == 2


def test_pick_new_owner_excludes_leaver():
    # The leaver may still appear in a stale list; never re-pick them.
    assert pick_new_owner(1, [1, 5]) == 5


def test_pick_new_owner_none_when_nobody_left():
    assert pick_new_owner(1, []) is None
    assert pick_new_owner(1, [1]) is None  # only the leaver remains


def test_pick_new_owner_ignores_none_entries():
    assert pick_new_owner(1, [None, 7]) == 7  # type: ignore[list-item]


# --------------------------------------------------------------------------- #
# Discord-level gating. /voicehub is pure-staff (set hub) -> Manage Channels.
# /voice is the temp-channel OWNER control surface (user-facing) -> NOT gated.
# --------------------------------------------------------------------------- #


def test_voicehub_group_guild_only_and_manage_channels_gated():
    import discord
    from discord import app_commands

    from bot.cogs.temp_voice_cog import TempVoiceCog

    grp = TempVoiceCog.voicehub_group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_channels=True)


def test_voice_group_is_not_default_permission_gated():
    # The /voice group is used by ordinary members to manage the temp channel
    # they own, so Discord must NOT hide it behind a staff permission.
    from discord import app_commands

    from bot.cogs.temp_voice_cog import TempVoiceCog

    grp = TempVoiceCog.voice_group
    assert isinstance(grp, app_commands.Group)
    assert grp.default_permissions is None
