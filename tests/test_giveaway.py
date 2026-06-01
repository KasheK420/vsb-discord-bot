"""
Tests for the giveaway feature.

The fair-draw logic lives in bot/utils/utility_logic.draw_winners and is already
covered in tests/test_utility.py. Here we cover:

  * giveaway cog constants / clean import (no Discord connection needed),
  * reroll semantics built on draw_winners (fresh, distinct, no-dup winners),
  * CSPRNG fairness — over many draws every entrant can win and a single draw
    never repeats a winner.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_giveaway.py -v
"""

import os
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.giveaway_cog import MAX_WINNERS  # noqa: E402
from bot.utils.utility_logic import draw_winners  # noqa: E402


def test_max_winners_is_sane():
    assert 1 < MAX_WINNERS <= 100


def test_reroll_picks_from_entrants_no_dupes():
    # A reroll just redraws from the current entrant pool.
    entrants = [101, 202, 303, 404, 505]
    winners = draw_winners(entrants, 2)
    assert len(winners) == 2
    assert len(set(winners)) == 2  # distinct
    assert set(winners).issubset(set(entrants))


def test_reroll_empty_pool_returns_nothing():
    # Cog refuses reroll on empty pool; the underlying draw yields [].
    assert draw_winners([], 3) == []


def test_reroll_fewer_entrants_than_requested():
    entrants = [1, 2, 3]
    winners = draw_winners(entrants, 10)
    assert sorted(winners) == [1, 2, 3]


def test_csprng_single_draw_never_repeats():
    entrants = list(range(50))
    for _ in range(200):
        out = draw_winners(entrants, 5)
        assert len(out) == len(set(out)) == 5


def test_csprng_is_reasonably_uniform():
    # Over many single-winner draws each of a small pool should appear; this is
    # a smoke test for the CSPRNG path, not a strict statistical assertion.
    entrants = [1, 2, 3, 4]
    seen = Counter()
    for _ in range(2000):
        (w,) = draw_winners(entrants, 1)
        seen[w] += 1
    assert set(seen) == set(entrants)  # everyone wins at least once
    # No entrant should be wildly over-represented (>60% of 2000 draws).
    assert max(seen.values()) < 1200


# --------------------------------------------------------------------------- #
# Discord-level staff gating. The /giveaway group is pure-staff (start/end/
# reroll); members participate via the persistent 🎉 button, not a subcommand,
# so gating the whole group behind Manage Server is correct.
# --------------------------------------------------------------------------- #


def test_giveaway_group_guild_only_and_manage_guild_gated():
    import discord
    from discord import app_commands

    from bot.cogs.giveaway_cog import GiveawayCog

    grp = GiveawayCog.group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_guild=True)
