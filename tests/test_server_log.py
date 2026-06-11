"""
Unit tests for the ServerLog cog's *pure* helpers (no Discord/DB):

  * redact_links  — wraps URLs/invites in inline code so the log channel
                    never unfurls embeds or renders clickable invites,
  * truncate      — clamps text to a Discord embed-field limit with ellipsis,
  * account_age_days — tz-aware account-age in days (naive => assumed UTC),
  * diff_roles    — added/removed role-id diff (stable, sorted),
  * _env_flag     — boolean env switch parsing for the per-feature toggles.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_server_log.py -v
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.server_log_cog import (  # noqa: E402
    _env_flag,
    account_age_days,
    diff_roles,
    redact_links,
    truncate,
)


# --------------------------------------------------------------------------- #
# redact_links
# --------------------------------------------------------------------------- #

def test_redact_links_wraps_http_url():
    out = redact_links("podívej http://example.com/x sem")
    assert "`http://example.com/x`" in out


def test_redact_links_wraps_https_and_invite():
    out = redact_links("join discord.gg/abcd now https://foo.bar")
    assert "`discord.gg/abcd`" in out
    assert "`https://foo.bar`" in out


def test_redact_links_empty_and_none():
    assert redact_links("") == ""
    assert redact_links(None) == ""


def test_redact_links_plain_text_unchanged():
    assert redact_links("jen text bez odkazu") == "jen text bez odkazu"


# --------------------------------------------------------------------------- #
# truncate
# --------------------------------------------------------------------------- #

def test_truncate_short_text_passthrough():
    assert truncate("ahoj", 1024) == "ahoj"


def test_truncate_empty_returns_dash():
    assert truncate("", 1024) == "—"
    assert truncate(None, 1024) == "—"


def test_truncate_long_text_gets_ellipsis_and_respects_limit():
    out = truncate("x" * 2000, 100)
    assert out.endswith("…")
    assert len(out) == 100


def test_truncate_exact_limit_not_truncated():
    s = "y" * 50
    assert truncate(s, 50) == s


# --------------------------------------------------------------------------- #
# account_age_days
# --------------------------------------------------------------------------- #

def test_account_age_days_basic():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    created = now - timedelta(days=10)
    assert account_age_days(created, now) == 10


def test_account_age_days_naive_created_assumed_utc():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    created_naive = (now - timedelta(days=3)).replace(tzinfo=None)
    assert account_age_days(created_naive, now) == 3


def test_account_age_days_future_clamped_to_zero():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    created = now + timedelta(days=5)
    assert account_age_days(created, now) == 0


# --------------------------------------------------------------------------- #
# diff_roles
# --------------------------------------------------------------------------- #

def test_diff_roles_added_and_removed():
    added, removed = diff_roles([1, 2, 3], [2, 3, 4])
    assert added == [4]
    assert removed == [1]


def test_diff_roles_no_change():
    added, removed = diff_roles([1, 2], [2, 1])
    assert added == []
    assert removed == []


def test_diff_roles_sorted_deterministic():
    added, removed = diff_roles([10], [30, 20, 10])
    assert added == [20, 30]  # sorted ascending
    assert removed == []


# --------------------------------------------------------------------------- #
# _env_flag
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("ano", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("nonsense", False),
    ],
)
def test_env_flag_values(monkeypatch, raw, expected):
    monkeypatch.setenv("SERVER_LOG_TEST_FLAG", raw)
    assert _env_flag("SERVER_LOG_TEST_FLAG") is expected


def test_env_flag_unset_uses_default(monkeypatch):
    monkeypatch.delenv("SERVER_LOG_TEST_FLAG", raising=False)
    assert _env_flag("SERVER_LOG_TEST_FLAG", default=True) is True
    assert _env_flag("SERVER_LOG_TEST_FLAG", default=False) is False


def test_env_flag_empty_string_uses_default(monkeypatch):
    monkeypatch.setenv("SERVER_LOG_TEST_FLAG", "   ")
    assert _env_flag("SERVER_LOG_TEST_FLAG", default=True) is True


# --------------------------------------------------------------------------- #
# _send routing — server events must go through the SERVER category thread
# (regression: _safe_send bypassed routing and spammed the root channel).
# --------------------------------------------------------------------------- #

import asyncio  # noqa: E402
from collections import deque  # noqa: E402

import discord  # noqa: E402

from bot.cogs.server_log_cog import ServerLogCog  # noqa: E402
from bot.services.logging_service import LogCategory  # noqa: E402


def _make_cog(embed_logger):
    """Build a ServerLogCog without touching a real bot/Discord."""
    cog = ServerLogCog.__new__(ServerLogCog)
    cog.bot = type("B", (), {"embed_logger": None})()
    cog.embed_logger = embed_logger
    cog.log_channel_id = 0
    cog._recent_sends = deque()
    return cog


def test_send_routes_via_embed_logger_route_with_server_category():
    class RoutingLogger:
        def __init__(self):
            self.routed = []

        async def _route(self, category, embed, **kwargs):
            self.routed.append((category, embed, kwargs))
            return None

        async def _safe_send(self, embed, content_hash=None):  # must NOT be used
            raise AssertionError("_safe_send must not be called when _route exists")

    fl = RoutingLogger()
    cog = _make_cog(fl)
    embed = discord.Embed(title="Zpráva smazána")
    embed.add_field(name="Autor", value="x")
    asyncio.run(cog._send(embed))
    assert len(fl.routed) == 1
    category, routed_embed, kwargs = fl.routed[0]
    assert category is LogCategory.SERVER
    assert routed_embed is embed
    assert kwargs["dedup_title"] == "Zpráva smazána"
    assert kwargs["dedup_fields"] == [("Autor", "x")]


def test_send_falls_back_to_safe_send_for_legacy_logger():
    class LegacyLogger:
        def __init__(self):
            self.sent = []

        async def _safe_send(self, embed, content_hash=None):
            self.sent.append(embed)
            return None

    fl = LegacyLogger()
    cog = _make_cog(fl)
    asyncio.run(cog._send(discord.Embed(title="t")))
    assert len(fl.sent) == 1
