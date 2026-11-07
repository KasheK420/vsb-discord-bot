"""Public AI reply allowlist, whisper offer and the global app command error text."""

from types import SimpleNamespace

import pytest
from discord import app_commands

from bot.utils import ai_channels
from bot.utils.app_command_errors import user_message

pytestmark = pytest.mark.real_ai_allowlist

BOT_A, BOT_B, DEGEN = ai_channels.DEFAULT_ALLOWED


def test_defaults_are_the_owner_chosen_channels():
    assert set(ai_channels.DEFAULT_ALLOWED) == {
        782928764027404288,
        1333577821393653833,
        1332463141929615390,
    }
    assert ai_channels.allowed_ids(None) == set(ai_channels.DEFAULT_ALLOWED)
    assert ai_channels.allowed_ids({}) == set(ai_channels.DEFAULT_ALLOWED)


def test_explicit_empty_list_disables_public_replies_everywhere():
    assert ai_channels.allowed_ids({"allowed": []}) == set()


def test_ids_accept_strings_and_skip_garbage():
    assert ai_channels.allowed_ids({"allowed": ["12", 13, "x", None, -5]}) == {12, 13}


def test_threads_inherit_parent_permission():
    allowed = {BOT_A}
    assert ai_channels.is_allowed(BOT_A, None, allowed)
    assert ai_channels.is_allowed(999, BOT_A, allowed)
    assert not ai_channels.is_allowed(999, 998, allowed)
    assert not ai_channels.is_allowed(None, None, allowed)


def test_with_channel_adds_and_removes_without_duplicates():
    section = {"allowed": [str(BOT_A)]}
    assert ai_channels.with_channel(section, BOT_A, True) == [str(BOT_A)]
    assert ai_channels.with_channel(section, 5, True) == [str(BOT_A), "5"]
    assert ai_channels.with_channel(section, BOT_A, False) == []


def test_outside_mode_defaults_to_whisper():
    assert ai_channels.outside_mode(None) == "whisper"
    assert ai_channels.outside_mode({"outside": "silent"}) == "silent"
    assert ai_channels.outside_mode({"outside": "shout"}) == "whisper"


def test_cog_gate_reads_the_live_config_section(monkeypatch):
    import bot.cogs.ai as ai_mod

    section = {"allowed": [str(BOT_B)]}
    monkeypatch.setattr(
        ai_mod, "get_config_service", lambda: SimpleNamespace(section=lambda name: section)
    )
    cog = ai_mod.AICog.__new__(ai_mod.AICog)
    assert cog._public_ai_allowed(SimpleNamespace(id=BOT_B, parent_id=None))
    assert not cog._public_ai_allowed(SimpleNamespace(id=BOT_A, parent_id=None))
    assert cog._public_ai_allowed(SimpleNamespace(id=1, parent_id=BOT_B))


def test_permission_errors_get_a_czech_reply_and_are_not_logged():
    text, log_it = user_message(app_commands.MissingPermissions(["administrator"]))
    assert "oprávnění" in text
    assert log_it is False


def test_unexpected_errors_are_logged():
    error = app_commands.CommandInvokeError.__new__(app_commands.CommandInvokeError)
    text, log_it = user_message(error)
    assert log_it is True
    assert text
