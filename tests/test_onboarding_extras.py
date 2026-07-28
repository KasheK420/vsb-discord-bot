"""
Unit tests for the pure (Discord/DB-free) building blocks of the onboarding
extras cog:

  * compute_expiry  — duration string -> absolute UTC expiry (reuses the shared
    parse_duration, so we mainly assert the arithmetic + error propagation),
  * format_member_ordinal / member_count_caption — welcome-card text,
  * parse_role_ids  — defensive JSONB normalisation for the autorole table.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_onboarding_extras.py -v
"""

import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.onboarding_extras_cog import (  # noqa: E402
    compute_expiry,
    format_member_ordinal,
    member_count_caption,
)
from bot.database.queries.onboarding_extras_queries import (  # noqa: E402
    OnboardingExtrasQueries,
    parse_role_ids,
)
from bot.utils.utility_logic import DurationError  # noqa: E402

# --------------------------------------------------------------------------- #
# compute_expiry
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "duration,seconds",
    [
        ("30m", 1800),
        ("1h", 3600),
        ("1d", 86400),
        ("7d", 7 * 86400),
        ("1d2h30m", 86400 + 7200 + 1800),
    ],
)
def test_compute_expiry_adds_correct_offset(duration, seconds):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert compute_expiry(now, duration) == now + timedelta(seconds=seconds)


def test_compute_expiry_preserves_timezone():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    out = compute_expiry(now, "1h")
    assert out.tzinfo is UTC


def test_compute_expiry_is_in_the_future():
    now = datetime.now(UTC)
    assert compute_expiry(now, "1d") > now


@pytest.mark.parametrize("bad", ["", "abc", "10", "10x", "0s", "400d"])
def test_compute_expiry_invalid_raises(bad):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(DurationError):
        compute_expiry(now, bad)


# --------------------------------------------------------------------------- #
# welcome card text helpers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, "#1"),
        (42, "#42"),
        (1000, "#1000"),
        (0, "#1"),  # clamp non-positive
        (-5, "#1"),  # clamp negative
    ],
)
def test_format_member_ordinal(count, expected):
    assert format_member_ordinal(count) == expected


def test_format_member_ordinal_handles_garbage():
    assert format_member_ordinal(None) == "#1"  # type: ignore[arg-type]
    assert format_member_ordinal("oops") == "#1"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, "Jsi náš 1. člen!"),
        (42, "Jsi náš 42. člen!"),
        (0, "Jsi náš 1. člen!"),
    ],
)
def test_member_count_caption(count, expected):
    assert member_count_caption(count) == expected


# --------------------------------------------------------------------------- #
# parse_role_ids
# --------------------------------------------------------------------------- #


def test_parse_role_ids_from_list():
    assert parse_role_ids([1, 2, 3]) == [1, 2, 3]


def test_parse_role_ids_from_json_string():
    assert parse_role_ids("[10, 20, 30]") == [10, 20, 30]


def test_parse_role_ids_dedupes_preserving_order():
    assert parse_role_ids([5, 5, 7, 5, 9]) == [5, 7, 9]


def test_parse_role_ids_coerces_string_numbers():
    assert parse_role_ids(["1", "2", 3]) == [1, 2, 3]


def test_parse_role_ids_skips_garbage_entries():
    assert parse_role_ids([1, "x", None, 2, {}]) == [1, 2]


@pytest.mark.parametrize("bad", [None, "", "not json", "{}", 123, {"a": 1}])
def test_parse_role_ids_bad_input_returns_empty(bad):
    assert parse_role_ids(bad) == []


# --------------------------------------------------------------------------- #
# autorole human/bot column routing (query layer)
# --------------------------------------------------------------------------- #
#
# We use a tiny fake asyncpg pool/connection so we can assert which COLUMN the
# query targets for the human vs. bot autorole lists without a real database.


class _FakeConn:
    def __init__(self, row=None):
        self._row = row
        self.executed: list[tuple[str, tuple]] = []
        self.fetched: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.fetched.append((sql, args))
        return self._row

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


class _FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, row=None):
        self.conn = _FakeConn(row)

    def acquire(self):
        return _FakeAcquire(self.conn)


@pytest.mark.asyncio
async def test_get_autoroles_none_pool_returns_empty():
    assert await OnboardingExtrasQueries.get_autoroles(None, 1) == []
    assert await OnboardingExtrasQueries.get_autoroles(None, 1, for_bots=True) == []


@pytest.mark.asyncio
async def test_get_autoroles_human_targets_role_ids_column():
    pool = _FakePool(row={"role_ids": [1, 2], "bot_role_ids": [9]})
    out = await OnboardingExtrasQueries.get_autoroles(pool, 123)
    assert out == [1, 2]
    sql = pool.conn.fetched[0][0]
    assert "role_ids" in sql and "bot_role_ids" not in sql


@pytest.mark.asyncio
async def test_get_autoroles_bot_targets_bot_role_ids_column():
    pool = _FakePool(row={"role_ids": [1, 2], "bot_role_ids": [9]})
    out = await OnboardingExtrasQueries.get_autoroles(pool, 123, for_bots=True)
    assert out == [9]
    assert "bot_role_ids" in pool.conn.fetched[0][0]


@pytest.mark.asyncio
async def test_set_autoroles_bot_writes_bot_column_and_dedupes():
    pool = _FakePool()
    await OnboardingExtrasQueries.set_autoroles(pool, 123, [5, 5, 7], for_bots=True)
    sql, args = pool.conn.executed[0]
    assert "bot_role_ids" in sql
    # payload is the JSON-encoded, de-duplicated list
    assert args[1] == "[5, 7]"


@pytest.mark.asyncio
async def test_set_autoroles_human_writes_role_ids_column():
    pool = _FakePool()
    await OnboardingExtrasQueries.set_autoroles(pool, 123, [1, 2])
    sql, _ = pool.conn.executed[0]
    assert "role_ids" in sql and "bot_role_ids" not in sql


# --------------------------------------------------------------------------- #
# Discord-level staff gating (default_permissions + guild_only) on the pure-staff
# command groups. autorole/temprole manage roles; welcomecard manages the guild.
# --------------------------------------------------------------------------- #


def test_autorole_group_guild_only_and_manage_roles_gated():
    import discord
    from discord import app_commands

    from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog

    grp = OnboardingExtrasCog.autorole_group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_roles=True)


def test_temprole_group_guild_only_and_manage_roles_gated():
    import discord
    from discord import app_commands

    from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog

    grp = OnboardingExtrasCog.temprole_group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_roles=True)


def test_welcomecard_group_guild_only_and_manage_guild_gated():
    import discord
    from discord import app_commands

    from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog

    grp = OnboardingExtrasCog.welcomecard_group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_guild=True)


# --------------------------------------------------------------------------- #
# Automatické role: tenhle cog už je jen edituje, nerozdává (sjednocení 2026-07-28)
# --------------------------------------------------------------------------- #


def _bare_cog():
    from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog

    cog = OnboardingExtrasCog.__new__(OnboardingExtrasCog)
    cog.bot = None
    cog.embed_logger = None
    return cog


class _FakeService:
    def __init__(self, messages=None):
        self.messages = messages or {}
        self.patches = []

    def section(self, name):
        return self.messages if name == "messages" else {}

    async def patch_section(self, name, patch, *, updated_by="bot"):
        self.patches.append((name, patch, updated_by))
        return True


def test_autorole_cfg_reads_the_shared_config_section():
    cog = _bare_cog()
    service = _FakeService({"autorole": {"role_ids": ["5", 5, 6], "enabled": True}})
    cfg = cog._autorole_cfg(service)
    assert cfg["role_ids"] == [5, 6]
    assert cfg["enabled"] is True
    # Chybějící klíče jsou doplněné, takže příkaz může indexovat bez .get().
    assert cfg["bot_role_ids"] == []
    assert cfg["skip_bots"] is True


def test_the_join_handler_no_longer_grants_autoroles(monkeypatch):
    """Rozdávání dělá MessagesCog; dva zdroje daly nováčkovi součet obou."""
    import asyncio
    import inspect

    from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog

    source = inspect.getsource(OnboardingExtrasCog.on_member_join)
    assert "get_autoroles" not in source
    assert "add_roles" not in source

    cog = _bare_cog()
    sent = []

    async def fake_card(member):
        sent.append(member)

    cog._send_welcome_card = fake_card
    member = type("M", (), {"bot": False})()
    asyncio.run(OnboardingExtrasCog.on_member_join(cog, member))
    assert sent == [member]
