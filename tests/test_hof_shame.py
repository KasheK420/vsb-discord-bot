"""
Unit tests for the pure (Discord/DB-free) helpers behind the Hall of Fame and
Hall of Shame cogs.

Covered:
  * Hall of Shame metric normalization (aliases -> real column).
  * Hall of Shame limit clamping (with custom bounds + bad input fallback).
  * Hall of Fame threshold predicate (self-star/bot exclusion semantics,
    non-positive threshold guard).

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_hof_shame.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.hall_of_fame_cog import build_hof_caption, should_use_image  # noqa: E402
from bot.database.queries.hof_queries import qualifies_for_fame  # noqa: E402
from bot.database.queries.shame_queries import clamp_limit, normalize_metric  # noqa: E402

# --------------------------------------------------------------------------- #
# Hall of Shame: normalize_metric
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("warnings", "warnings"),
        ("warns", "warnings"),
        ("warn", "warnings"),
        ("kicks", "kicks"),
        ("kick", "kicks"),
        ("bans", "bans"),
        ("ban", "bans"),
        ("timeouts", "timeouts"),
        ("timeout", "timeouts"),
        ("  Warnings  ", "warnings"),  # trimmed + lowercased
        ("KICK", "kicks"),
    ],
)
def test_normalize_metric_known(raw, expected):
    assert normalize_metric(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "garbage", "stars", "xp"])
def test_normalize_metric_unknown_falls_back_to_warnings(raw):
    assert normalize_metric(raw) == "warnings"


# --------------------------------------------------------------------------- #
# Hall of Shame: clamp_limit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw,expected",
    [
        (10, 10),
        (1, 1),
        (20, 20),
        (0, 1),  # below lo -> clamped up
        (-5, 1),
        (1000, 20),  # above hi -> clamped down
        ("7", 7),  # numeric string
        (14.9, 14),  # float truncated by int()
    ],
)
def test_clamp_limit_values(raw, expected):
    assert clamp_limit(raw) == expected


def test_clamp_limit_bad_input_uses_default():
    assert clamp_limit(None) == 10
    assert clamp_limit("abc") == 10
    assert clamp_limit("abc", default=5) == 5


def test_clamp_limit_custom_bounds():
    assert clamp_limit(100, hi=50) == 50
    assert clamp_limit(2, lo=5) == 5
    assert clamp_limit(3, lo=1, hi=20, default=5) == 3


# --------------------------------------------------------------------------- #
# Hall of Fame: qualifies_for_fame
# --------------------------------------------------------------------------- #


def test_qualifies_at_and_above_threshold():
    assert qualifies_for_fame(5, 5) is True
    assert qualifies_for_fame(6, 5) is True
    assert qualifies_for_fame(100, 5) is True


def test_does_not_qualify_below_threshold():
    assert qualifies_for_fame(4, 5) is False
    assert qualifies_for_fame(0, 5) is False


def test_non_positive_threshold_is_treated_as_one():
    # A misconfigured threshold of 0 / negative must NOT fame every message.
    assert qualifies_for_fame(0, 0) is False
    assert qualifies_for_fame(1, 0) is True
    assert qualifies_for_fame(0, -3) is False
    assert qualifies_for_fame(1, -3) is True


# --------------------------------------------------------------------------- #
# Hall of Fame: build_hof_caption (companion text around the screenshot)
# --------------------------------------------------------------------------- #


def test_build_hof_caption_contains_author_stars_and_link():
    cap = build_hof_caption("KasheK", 7, "https://discord.com/x/y/z")
    assert "KasheK" in cap
    assert "7" in cap
    assert "https://discord.com/x/y/z" in cap
    assert "Přejít na zprávu" in cap
    assert "⭐" in cap


def test_build_hof_caption_handles_blank_author_and_negative_total():
    cap = build_hof_caption("   ", -4, "https://example.com/m")
    assert "Někdo" in cap  # blank name falls back
    assert "⭐ 0" in cap  # negative total clamped to 0
    assert "https://example.com/m" in cap


def test_build_hof_caption_does_not_inject_raw_mentions():
    # Companion text must not turn into a real ping. It only echoes the
    # display name (already plain text), never an <@id> mention token.
    cap = build_hof_caption("someone", 5, "https://example.com/m")
    assert "<@" not in cap


# --------------------------------------------------------------------------- #
# Hall of Fame: should_use_image (render success vs. fallback decision)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "rendered,expected",
    [
        (b"\x89PNG\r\n\x1a\n....", True),  # real-ish PNG bytes
        (bytearray(b"abc"), True),  # bytearray also accepted
        (None, False),  # render failed -> fallback
        (b"", False),  # empty payload -> fallback
    ],
)
def test_should_use_image(rendered, expected):
    assert should_use_image(rendered) is expected


# --------------------------------------------------------------------------- #
# Hall of Fame: _famed fast-path set stays bounded (memory leak fix)
# --------------------------------------------------------------------------- #


def _bare_hof_cog(max_entries: int = 4096):
    """HallOfFameCog instance without a Discord bot (state attrs only)."""
    from bot.cogs.hall_of_fame_cog import HallOfFameCog

    cog = HallOfFameCog.__new__(HallOfFameCog)
    cog._famed = set()
    cog._famed_max = max_entries
    return cog


def test_mark_famed_keeps_fast_path():
    cog = _bare_hof_cog()
    cog._mark_famed(123)
    assert 123 in cog._famed


def test_mark_famed_is_bounded():
    cog = _bare_hof_cog(max_entries=100)
    for mid in range(1000):
        cog._mark_famed(mid)
    assert len(cog._famed) == 100
    # everything kept is a real message id we marked
    assert cog._famed <= set(range(1000))


def test_mark_famed_idempotent_under_bound():
    cog = _bare_hof_cog(max_entries=10)
    for _ in range(50):
        cog._mark_famed(7)  # same message repeatedly (reaction bursts)
    assert cog._famed == {7}


# --------------------------------------------------------------------------- #
# Hall of Fame: raw reaction listener (works for uncached messages too)
# --------------------------------------------------------------------------- #


class _FakePayload:
    def __init__(self, **kw):
        self.guild_id = kw.get("guild_id", 1)
        self.channel_id = kw.get("channel_id", 10)
        self.message_id = kw.get("message_id", 100)
        self.user_id = kw.get("user_id", 42)
        self.message_author_id = kw.get("message_author_id", 7)
        self.member = kw.get("member")
        self.emoji = kw.get("emoji", "⭐")


def _raw_hof_cog(bot=None):
    from unittest.mock import AsyncMock

    from bot.cogs.hall_of_fame_cog import HallOfFameCog

    cog = HallOfFameCog.__new__(HallOfFameCog)
    cog.bot = bot
    cog.hof_channel_id = 999
    cog.threshold = 3
    cog._famed = set()
    cog._famed_max = 4096
    cog._last_enum = {}
    cog._enum_cooldown_sec = 60.0
    cog._last_fetch = {}
    cog._fetch_cooldown_sec = 30.0
    cog._check_message = AsyncMock()
    return cog


@pytest.mark.asyncio
async def test_raw_listener_ignores_dms_and_hof_channel(monkeypatch):
    from bot.cogs import hall_of_fame_cog as mod

    monkeypatch.setattr(mod.database_service, "pool", object())
    cog = _raw_hof_cog()
    await cog.on_raw_reaction_add(_FakePayload(guild_id=None))
    await cog.on_raw_reaction_add(_FakePayload(channel_id=999))
    cog._check_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_listener_skips_self_reaction(monkeypatch):
    from bot.cogs import hall_of_fame_cog as mod

    monkeypatch.setattr(mod.database_service, "pool", object())
    cog = _raw_hof_cog()
    await cog.on_raw_reaction_add(_FakePayload(user_id=7, message_author_id=7))
    cog._check_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_raw_listener_fetches_uncached_message_and_throttles(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from bot.cogs import hall_of_fame_cog as mod

    monkeypatch.setattr(mod.database_service, "pool", object())
    fetched = object()
    channel = MagicMock()
    channel.fetch_message = AsyncMock(return_value=fetched)
    bot = MagicMock()
    bot.cached_messages = []  # nothing in cache → must fetch
    bot.get_channel = MagicMock(return_value=channel)
    cog = _raw_hof_cog(bot=bot)

    payload = _FakePayload()
    await cog.on_raw_reaction_add(payload)
    cog._check_message.assert_awaited_once_with(fetched)

    # Second reaction on the same message within the cooldown → no second fetch.
    await cog.on_raw_reaction_add(payload)
    assert channel.fetch_message.await_count == 1


@pytest.mark.asyncio
async def test_raw_listener_uses_cached_message_without_fetch(monkeypatch):
    from unittest.mock import MagicMock

    from bot.cogs import hall_of_fame_cog as mod

    monkeypatch.setattr(mod.database_service, "pool", object())
    cached = MagicMock()
    cached.id = 100
    bot = MagicMock()
    bot.cached_messages = [cached]
    cog = _raw_hof_cog(bot=bot)

    await cog.on_raw_reaction_add(_FakePayload(message_id=100))
    cog._check_message.assert_awaited_once_with(cached)
    bot.get_channel.assert_not_called()
