"""
Unit tests for the pure (Discord/DB-free) building blocks of the SELECT-MENU
self-role cog (separate feature from the button-based reaction_roles_cog):

  * build_custom_id / parse_custom_id — srm:<message_id> round-trip,
  * clamp_bounds                       — min/max clamped to option count + Discord limit,
  * validate_selection                 — min <= count <= max,
  * compute_toggle_diff                — add/remove diff against current roles,
  * parse_role_ids / parse_labels      — defensive JSONB normalisation.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_self_roles.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.self_roles_cog import (  # noqa: E402
    MAX_OPTIONS,
    build_custom_id,
    clamp_bounds,
    compute_toggle_diff,
    is_role_assignable,
    parse_custom_id,
    validate_selection,
)
from bot.database.queries.self_roles_queries import (  # noqa: E402
    parse_labels,
    parse_role_ids,
)


# --------------------------------------------------------------------------- #
# custom_id round-trip
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("message_id", [1, 42, 1234567890123456789])
def test_custom_id_roundtrip(message_id):
    cid = build_custom_id(message_id)
    assert cid == f"srm:{message_id}"
    assert parse_custom_id(cid) == message_id


@pytest.mark.parametrize(
    "bad",
    [
        "rr:123:456",       # reaction-role namespace, must NOT match
        "srm:notanint",
        "srm:1:2",          # too many parts
        "srm",              # too few parts
        "",
        "xyz:1",
    ],
)
def test_parse_custom_id_rejects_foreign(bad):
    assert parse_custom_id(bad) is None


def test_parse_custom_id_does_not_collide_with_reaction_roles():
    # Reaction-role custom_ids use the "rr" prefix; ours must reject them.
    assert parse_custom_id("rr:999:888") is None


# --------------------------------------------------------------------------- #
# clamp_bounds
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "min_v,max_v,count,expected",
    [
        (0, 1, 5, (0, 1)),          # typical "pick one"
        (0, 5, 5, (0, 5)),          # pick any subset
        (2, 10, 3, (2, 3)),         # max clamped down to option count
        (0, 0, 4, (0, 1)),          # max bumped to 1 when options exist
        (5, 2, 4, (2, 2)),          # min clamped to (clamped) max
        (0, 99, 30, (0, 25)),       # max clamped to Discord's 25 limit
        (3, 3, 0, (0, 0)),          # no options -> everything zero
        (-4, -1, 5, (0, 1)),        # negatives floored, max bumped to 1
    ],
)
def test_clamp_bounds(min_v, max_v, count, expected):
    assert clamp_bounds(min_v, max_v, count) == expected


def test_clamp_bounds_never_exceeds_discord_limit():
    lo, hi = clamp_bounds(0, 1000, 1000)
    assert hi <= MAX_OPTIONS == 25
    assert lo <= hi


# --------------------------------------------------------------------------- #
# validate_selection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "count,lo,hi,ok",
    [
        (0, 0, 1, True),
        (1, 0, 1, True),
        (2, 0, 1, False),   # over max
        (0, 1, 3, False),   # under min
        (2, 1, 3, True),
        (3, 1, 3, True),
        (4, 1, 3, False),
    ],
)
def test_validate_selection(count, lo, hi, ok):
    assert validate_selection(count, lo, hi) is ok


# --------------------------------------------------------------------------- #
# compute_toggle_diff
# --------------------------------------------------------------------------- #


def test_toggle_diff_add_only():
    add, remove = compute_toggle_diff([10, 20, 30], set(), {10, 30})
    assert add == [10, 30]
    assert remove == []


def test_toggle_diff_remove_only():
    add, remove = compute_toggle_diff([10, 20, 30], {10, 20, 30}, set())
    assert add == []
    assert remove == [10, 20, 30]


def test_toggle_diff_mixed():
    # has 10,20 ; selects 20,30 -> add 30, remove 10, keep 20
    add, remove = compute_toggle_diff([10, 20, 30], {10, 20}, {20, 30})
    assert add == [30]
    assert remove == [10]


def test_toggle_diff_ignores_non_candidate_roles():
    # member has unrelated role 99; selecting nothing must not touch it.
    add, remove = compute_toggle_diff([10, 20], {99}, set())
    assert add == []
    assert remove == []
    assert 99 not in add and 99 not in remove


def test_toggle_diff_preserves_candidate_order():
    add, _ = compute_toggle_diff([30, 10, 20], set(), {10, 20, 30})
    assert add == [30, 10, 20]


def test_toggle_diff_add_remove_disjoint():
    add, remove = compute_toggle_diff([1, 2, 3, 4], {2, 4}, {1, 2})
    assert set(add).isdisjoint(set(remove))
    assert add == [1]
    assert remove == [4]


# --------------------------------------------------------------------------- #
# parse_role_ids
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("[1, 2, 3]", [1, 2, 3]),         # JSON string from JSONB
        ([1, 2, 3], [1, 2, 3]),           # already decoded
        (["1", "2"], [1, 2]),             # string ints coerced
        ("[1, 1, 2]", [1, 2]),            # de-duplicated, order kept
        (None, []),
        ("not json", []),
        ({"a": 1}, []),                   # dict is not a list
        ([1, "x", 3], [1, 3]),            # junk entries skipped
        (b"[5, 6]", [5, 6]),              # bytes payload
    ],
)
def test_parse_role_ids(raw, expected):
    assert parse_role_ids(raw) == expected


# --------------------------------------------------------------------------- #
# parse_labels
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('{"10": "Python"}', {"10": "Python"}),
        ({"10": "Python", 20: "Java"}, {"10": "Python", "20": "Java"}),
        (None, {}),
        ("bad json", {}),
        ([1, 2], {}),                     # list is not a mapping
        ({10: 5}, {"10": "5"}),           # keys+values coerced to str
    ],
)
def test_parse_labels(raw, expected):
    assert parse_labels(raw) == expected


# --------------------------------------------------------------------------- #
# is_role_assignable — bot hierarchy / managed-role guard
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "managed,is_default,pos,bot_top,ok",
    [
        (False, False, 1, 5, True),    # normal role below bot
        (False, False, 5, 5, False),   # same height as bot -> not assignable
        (False, False, 6, 5, False),   # above bot
        (True, False, 1, 5, False),    # integration/booster managed role
        (False, True, 0, 5, False),    # @everyone default role
        (True, True, 0, 5, False),     # both flags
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
# builder mode -> bounds (the documented min/max gap, now configurable)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "mode,count,expected",
    [
        ("single", 5, (0, 1)),
        ("multi", 5, (0, 5)),
        ("exactly_one", 5, (1, 1)),
        ("single", 0, (0, 1)),
        ("multi", 0, (0, 0)),
        ("exactly_one", 0, (0, 0)),   # no roles -> no forced pick
    ],
)
def test_builder_mode_bounds(mode, count, expected):
    from bot.cogs.self_roles_cog import _MenuBuilderView

    v = _MenuBuilderView.__new__(_MenuBuilderView)  # skip Discord UI __init__
    v.mode = mode
    v.order = list(range(count))
    assert v._bounds() == expected


# --------------------------------------------------------------------------- #
# Discord-level staff gating. The /selfrole_menu group and the standalone
# /selfrole_classes command are management surfaces (publishing menus); the
# published menu itself is used by members via the persistent view, not a
# command, so gating the management commands behind Manage Roles is correct.
# --------------------------------------------------------------------------- #


def test_selfrole_menu_group_guild_only_and_manage_roles_gated():
    import discord
    from discord import app_commands

    from bot.cogs.self_roles_cog import SelfRolesCog

    grp = SelfRolesCog.group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_roles=True)


def test_selfrole_classes_command_guild_only_and_manage_roles_gated():
    import discord
    from discord import app_commands

    from bot.cogs.self_roles_cog import SelfRolesCog

    cmd = SelfRolesCog.selfrole_classes
    assert isinstance(cmd, app_commands.Command)
    assert cmd.guild_only is True
    assert cmd.default_permissions == discord.Permissions(manage_roles=True)
