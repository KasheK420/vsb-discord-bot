"""
Unit tests for the pure (Discord/DB-free) building blocks of the BUTTON-based
reaction-role cog (separate feature from the dropdown self_roles_cog):

  * build_custom_id / parse_custom_id — rr:<message_id>:<role_id> round-trip,
  * is_role_assignable               — bot hierarchy / managed-role guard,
  * parse_roles                      — defensive JSONB normalisation.

The two cogs share no state and MUST use disjoint custom_id namespaces
("rr:" vs "srm:"); a couple of tests assert that explicitly.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_reaction_roles.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.reaction_roles_cog import (  # noqa: E402
    MAX_ROLES_PER_PANEL,
    build_custom_id,
    is_role_assignable,
    parse_custom_id,
)
from bot.database.queries.reaction_roles_queries import parse_roles  # noqa: E402


# --------------------------------------------------------------------------- #
# custom_id round-trip
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("message_id", [1, 42, 1234567890123456789])
@pytest.mark.parametrize("role_id", [7, 99, 987654321098765432])
def test_custom_id_roundtrip(message_id, role_id):
    cid = build_custom_id(message_id, role_id)
    assert cid == f"rr:{message_id}:{role_id}"
    assert parse_custom_id(cid) == (message_id, role_id)


@pytest.mark.parametrize(
    "bad",
    [
        "srm:123",          # self-role namespace, must NOT match
        "rr:notanint:5",
        "rr:5:notanint",
        "rr:5",             # too few parts
        "rr:5:6:7",         # too many parts
        "",
        "xyz:1:2",
    ],
)
def test_parse_custom_id_rejects_foreign(bad):
    assert parse_custom_id(bad) is None


def test_parse_custom_id_does_not_collide_with_self_roles():
    # Self-role dropdown custom_ids use the "srm" prefix; ours must reject them.
    assert parse_custom_id("srm:999") is None


def test_max_roles_within_discord_button_ceiling():
    # 5 action rows * 5 buttons = 25 buttons max on a single message.
    assert 1 <= MAX_ROLES_PER_PANEL <= 25


# --------------------------------------------------------------------------- #
# is_role_assignable — bot hierarchy / managed-role guard
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "managed,is_default,pos,bot_top,ok",
    [
        (False, False, 1, 5, True),    # normal role below bot
        (False, False, 4, 5, True),    # just below
        (False, False, 5, 5, False),   # same height -> Discord forbids
        (False, False, 9, 5, False),   # above bot
        (True, False, 1, 5, False),    # integration/booster managed role
        (False, True, 0, 5, False),    # @everyone default role
    ],
)
def test_is_role_assignable(managed, is_default, pos, bot_top, ok):
    assert (
        is_role_assignable(
            role_managed=managed,
            role_is_default=is_default,
            role_position=pos,
            bot_top_position=bot_top,
        )
        is ok
    )


# --------------------------------------------------------------------------- #
# parse_roles — defensive JSONB normalisation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"10": "Python"}', {"10": "Python"}),
        ({"10": "Python", 20: "Java"}, {"10": "Python", "20": "Java"}),
        ({10: 5}, {"10": "5"}),           # keys+values coerced to str
        (None, {}),
        ("bad json", {}),
        ([1, 2], {}),                     # list is not a mapping
        (b'{"3": "C"}', {"3": "C"}),      # bytes payload
    ],
)
def test_parse_roles(raw, expected):
    assert parse_roles(raw) == expected


# --------------------------------------------------------------------------- #
# Discord-level staff gating. All three reactionrole_* commands manage roles and
# are pure-staff, so each carries guild_only + Manage Roles default_permissions.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "cmd_name",
    ["reactionrole_create", "reactionrole_list", "reactionrole_delete"],
)
def test_reactionrole_commands_guild_only_and_manage_roles_gated(cmd_name):
    import discord
    from discord import app_commands

    from bot.cogs.reaction_roles_cog import ReactionRolesCog

    cmd = getattr(ReactionRolesCog, cmd_name)
    assert isinstance(cmd, app_commands.Command)
    assert cmd.guild_only is True
    assert cmd.default_permissions == discord.Permissions(manage_roles=True)
