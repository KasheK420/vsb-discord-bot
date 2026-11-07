"""
Tests for the WelcomeCog (bot.cogs.welcome_cog).

Focus on the bug-prone bits we hardened during the audit:

  * _defang_mentions      — a crafted display name can't ping @everyone/@here,
  * ban/leave dedupe      — a ban fires BOTH on_member_ban and on_member_remove;
                            we must post only ONE farewell,
  * AI poem resilience    — timeout, BudgetExceededError and a missing AI service
                            all fall back to a non-empty canned Czech poem.

The cog touches Discord heavily, so we construct it without going through
__init__ (object.__new__) and stub just the attributes each test needs. All
Discord/AI calls are replaced by AsyncMock / fakes.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_welcome.py -v
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.welcome_cog import (
    WelcomeCog,
    _defang_mentions,
    _poem_farewell_fallback,
    _poem_welcome_fallback,
)
from bot.services.ai_service import BudgetExceededError

# --------------------------------------------------------------------------- #
# _defang_mentions
# --------------------------------------------------------------------------- #


def test_defang_neutralizes_everyone():
    out = _defang_mentions("@everyone hi")
    assert "@everyone" not in out  # raw token is broken up
    assert "everyone" in out  # still readable
    assert "​" in out  # zero-width space inserted


def test_defang_neutralizes_here():
    out = _defang_mentions("ping @here please")
    assert "@here" not in out
    assert "here" in out


def test_defang_passthrough_plain_text():
    assert _defang_mentions("Pepa Novák") == "Pepa Novák"


@pytest.mark.parametrize("val", ["", None])
def test_defang_handles_empty(val):
    assert _defang_mentions(val) == val


# --------------------------------------------------------------------------- #
# fallback poems are never empty and mention the name
# --------------------------------------------------------------------------- #


def test_welcome_fallback_nonempty_and_named():
    poem = _poem_welcome_fallback("Karel")
    assert poem.strip()
    assert "Karel" in poem


def test_farewell_fallback_handles_ban_label():
    poem = _poem_farewell_fallback("Karel", "zabanován")
    assert poem.strip()


def test_fallbacks_tolerate_empty_name():
    assert _poem_welcome_fallback("").strip()
    assert _poem_farewell_fallback("", "odešel").strip()


# --------------------------------------------------------------------------- #
# helpers to build a barebones cog instance
# --------------------------------------------------------------------------- #


def _make_cog() -> WelcomeCog:
    cog = WelcomeCog.__new__(WelcomeCog)  # skip __init__ (needs a real bot)
    cog.embed_logger = None
    cog._recent_bans = set()
    cog.poem_model = "test-model"
    return cog


# --------------------------------------------------------------------------- #
# ban / leave dedupe
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ban_then_remove_posts_single_farewell():
    """on_member_ban marks the user; the paired on_member_remove must skip."""
    cog = _make_cog()
    cog._send_farewell_embed = AsyncMock()

    user = MagicMock()
    user.id = 42
    user.bot = False
    guild = MagicMock()

    await cog.on_member_ban(guild, user)
    # one farewell from the ban handler
    assert cog._send_farewell_embed.await_count == 1
    assert 42 in cog._recent_bans

    # the removal Discord fires as a side effect of the same ban
    member = MagicMock()
    member.id = 42
    member.bot = False
    member.guild = guild
    await cog.on_member_remove(member)

    # still only ONE farewell total, and the marker is consumed
    assert cog._send_farewell_embed.await_count == 1
    assert 42 not in cog._recent_bans


@pytest.mark.asyncio
async def test_plain_leave_posts_farewell():
    cog = _make_cog()
    cog._send_farewell_embed = AsyncMock()

    member = MagicMock()
    member.id = 7
    member.bot = False
    member.guild = MagicMock()

    await cog.on_member_remove(member)
    assert cog._send_farewell_embed.await_count == 1


@pytest.mark.asyncio
async def test_bot_leave_is_ignored():
    cog = _make_cog()
    cog._send_farewell_embed = AsyncMock()

    member = MagicMock()
    member.id = 1
    member.bot = True
    member.guild = MagicMock()

    await cog.on_member_remove(member)
    cog._send_farewell_embed.assert_not_called()


# --------------------------------------------------------------------------- #
# AI poem resilience
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_poem_falls_back_when_no_ai_service(monkeypatch):
    cog = _make_cog()
    monkeypatch.setattr("bot.cogs.welcome_cog.get_ai_service", lambda: None)
    out = await cog._generate_cz_poem("Eliška", kind="welcome")
    assert out.strip()
    assert "Eliška" in out


@pytest.mark.asyncio
async def test_poem_falls_back_on_budget_exceeded(monkeypatch):
    cog = _make_cog()
    ai = MagicMock()
    ai.quick_prompt = AsyncMock(side_effect=BudgetExceededError("over budget"))
    monkeypatch.setattr("bot.cogs.welcome_cog.get_ai_service", lambda: ai)

    out = await cog._generate_cz_poem("Eliška", kind="welcome")
    assert out.strip()  # canned fallback, not an exception
    ai.quick_prompt.assert_awaited()


@pytest.mark.asyncio
async def test_poem_falls_back_on_timeout(monkeypatch):
    import asyncio

    cog = _make_cog()

    async def _hang(*a, **k):
        await asyncio.sleep(60)

    ai = MagicMock()
    ai.quick_prompt = AsyncMock(side_effect=_hang)
    monkeypatch.setattr("bot.cogs.welcome_cog.get_ai_service", lambda: ai)
    # shrink the timeout so the test is fast
    monkeypatch.setattr("bot.cogs.welcome_cog._AI_POEM_TIMEOUT_S", 0.05)

    out = await cog._generate_cz_poem("Eliška", kind="farewell:odešel")
    assert out.strip()


@pytest.mark.asyncio
async def test_poem_uses_ai_text_when_available(monkeypatch):
    cog = _make_cog()
    ai = MagicMock()
    ai.quick_prompt = AsyncMock(return_value="Řádek jedna\nŘádek dvě")
    monkeypatch.setattr("bot.cogs.welcome_cog.get_ai_service", lambda: ai)

    out = await cog._generate_cz_poem("Eliška", kind="welcome")
    assert out == "Řádek jedna\nŘádek dvě"


@pytest.mark.asyncio
async def test_poem_strips_code_fences_and_caps_six_lines(monkeypatch):
    cog = _make_cog()
    fenced = "```\n" + "\n".join(f"r{i}" for i in range(10)) + "\n```"
    ai = MagicMock()
    ai.quick_prompt = AsyncMock(return_value=fenced)
    monkeypatch.setattr("bot.cogs.welcome_cog.get_ai_service", lambda: ai)

    out = await cog._generate_cz_poem("X", kind="welcome")
    lines = out.splitlines()
    assert len(lines) <= 6
    assert "```" not in out


# ---------------------------------------------------------------------------
# GifClient (KLIPY): a dead key (401/403) disables GIFs for 6 h instead of spamming on
# every welcome, and the log message must not contain the URL with the API key.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenor_403_trips_circuit_breaker(monkeypatch, caplog):
    import aiohttp

    from bot.services.gif_service import GifClient

    client = GifClient("dead-key")
    assert client.is_enabled

    async def _boom(path, params):
        raise aiohttp.ClientResponseError(
            request_info=MagicMock(real_url="https://tenor/x?key=dead-key"),
            history=(),
            status=403,
            message="Forbidden",
        )

    monkeypatch.setattr(client, "_get", _boom)
    assert await client.search_gifs("vítání") == []
    # Circuit breaker: the client reports itself disabled and the next call skips the network.
    assert not client.is_enabled
    assert await client.search_gifs("vítání") == []
    # The key must not leak into the log.
    assert "dead-key" not in caplog.text
