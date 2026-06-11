"""
Unit tests for the manual moderator tooling (admin.py + service helpers).

These cover the pure, Discord/DB-free logic that decides:
  - how a timeout duration string is parsed and clamped,
  - whether a manual moderation target is valid (self/bot/owner/admin/hierarchy),
  - the runtime dry-run override toggled by /dryrun,
  - the shared admin/moderator permission gate.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_admin_mod.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from bot.services.smart_moderation_service import (  # noqa: E402
    MAX_TIMEOUT_SECONDS,
    SmartModerationService,
    format_duration,
    parse_duration,
    validate_mod_target,
)

# --------------------------------------------------------------------------- #
# parse_duration
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,expected",
    [
        ("45s", 45),
        ("10m", 600),
        ("1h", 3600),
        ("2d", 172800),
        ("1w", 604800),
        ("1h30m", 5400),
        ("90", 90),  # bare number = seconds
        (300, 300),  # int passthrough
        ("  5m ", 300),  # whitespace tolerated
        ("2H", 7200),  # case-insensitive
    ],
)
def test_parse_duration_valid(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "   ", None, "abc", "10x", "m10", "1h!", "-5", "0", "0s", "twelve"],
)
def test_parse_duration_invalid_returns_none(text):
    assert parse_duration(text) is None


def test_parse_duration_clamps_to_max():
    # 365 days requested -> clamped to Discord's 28-day ceiling.
    assert parse_duration("365d") == MAX_TIMEOUT_SECONDS
    assert parse_duration(MAX_TIMEOUT_SECONDS + 999) == MAX_TIMEOUT_SECONDS


def test_parse_duration_rejects_bool():
    # bool is an int subclass; must not be treated as seconds.
    assert parse_duration(True) is None
    assert parse_duration(False) is None


def test_format_duration_roundtrip():
    assert format_duration(45) == "45s"
    assert format_duration(600) == "10m"
    assert format_duration(3600) == "1h"
    assert format_duration(5400) == "1h 30m"
    assert format_duration(0) == "0s"


# --------------------------------------------------------------------------- #
# validate_mod_target
# --------------------------------------------------------------------------- #


def test_cannot_target_self():
    err = validate_mod_target(target_id=1, actor_id=1, bot_id=99)
    assert err is not None
    assert "sob" in err.lower()


def test_cannot_target_bot():
    err = validate_mod_target(target_id=99, actor_id=1, bot_id=99)
    assert err is not None


def test_cannot_target_owner():
    err = validate_mod_target(target_id=5, actor_id=1, bot_id=99, guild_owner_id=5)
    assert err is not None
    assert "majitel" in err.lower()


def test_cannot_target_admin():
    err = validate_mod_target(target_id=5, actor_id=1, bot_id=99, target_is_admin=True)
    assert err is not None
    assert "administrátor" in err.lower()


def test_cannot_target_higher_or_equal_role_than_actor():
    err = validate_mod_target(
        target_id=5,
        actor_id=1,
        bot_id=99,
        target_top_role=10,
        actor_top_role=10,
        bot_top_role=20,
    )
    assert err is not None  # equal role refused


def test_cannot_target_when_bot_role_too_low():
    err = validate_mod_target(
        target_id=5,
        actor_id=1,
        bot_id=99,
        target_top_role=15,
        actor_top_role=20,
        bot_top_role=10,
    )
    assert err is not None
    assert "bot" in err.lower()


def test_valid_target_passes():
    err = validate_mod_target(
        target_id=5,
        actor_id=1,
        bot_id=99,
        target_is_admin=False,
        target_top_role=5,
        actor_top_role=20,
        bot_top_role=30,
        guild_owner_id=1,
    )
    assert err is None


def test_hierarchy_skipped_when_disabled():
    # e.g. target not in guild (unban path) -> hierarchy not enforced.
    err = validate_mod_target(
        target_id=5,
        actor_id=1,
        bot_id=99,
        target_top_role=99,
        actor_top_role=1,
        bot_top_role=1,
        require_role_hierarchy=False,
    )
    assert err is None


# --------------------------------------------------------------------------- #
# Runtime dry-run override (set_dry_run / _is_dry_run)
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def svc():
    return SmartModerationService()


def test_dry_run_override_forces_off(monkeypatch, svc):
    monkeypatch.setenv("MOD_DRY_RUN", "true")  # env says dry-run
    try:
        effective = svc.set_dry_run(False)  # override forces real actions
        assert effective is False
        assert svc._is_dry_run() is False
    finally:
        svc.set_dry_run(None)  # cleanup


def test_dry_run_override_forces_on(monkeypatch, svc):
    monkeypatch.setenv("MOD_DRY_RUN", "false")  # env says real actions
    try:
        effective = svc.set_dry_run(True)  # override forces shadow mode
        assert effective is True
        assert svc._is_dry_run() is True
    finally:
        svc.set_dry_run(None)


def test_dry_run_reset_falls_back_to_config(svc):
    svc.set_dry_run(False)
    assert svc._is_dry_run() is False
    svc.set_dry_run(None)  # reset -> config dry_run is True by default
    assert svc._is_dry_run() is True


def test_runtime_status_reports_override(svc):
    svc.set_dry_run(True)
    try:
        st = svc.get_runtime_status()
        assert st["dry_run_override"] is True
        assert st["dry_run_effective"] is True
        assert "ai_confidence_threshold" in st
    finally:
        svc.set_dry_run(None)


# --------------------------------------------------------------------------- #
# Admin/mod permission gate
# --------------------------------------------------------------------------- #


class _Perms:
    def __init__(self, **kw):
        self.administrator = kw.get("administrator", False)
        self.kick_members = kw.get("kick_members", False)
        self.ban_members = kw.get("ban_members", False)
        self.moderate_members = kw.get("moderate_members", False)
        self.manage_messages = kw.get("manage_messages", False)


class _Role:
    def __init__(self, rid):
        self.id = rid


class _Member:
    def __init__(self, perms, roles=None):
        self.guild_permissions = perms
        self.roles = roles or []


def test_admin_passes_gate():
    from bot.cogs.admin import _is_admin_or_mod

    m = _Member(_Perms(administrator=True))
    assert _is_admin_or_mod(m) is True


def test_kick_perm_passes_gate():
    from bot.cogs.admin import _is_admin_or_mod

    m = _Member(_Perms(kick_members=True))
    assert _is_admin_or_mod(m) is True


def test_no_perms_no_role_fails_gate():
    from bot.cogs.admin import _is_admin_or_mod

    m = _Member(_Perms())
    assert _is_admin_or_mod(m) is False


def test_moderator_role_passes_gate():
    from bot.cogs.admin import _is_admin_or_mod

    m = _Member(_Perms(), roles=[_Role(123), _Role(456)])
    assert _is_admin_or_mod(m, moderator_role_id=456) is True


def test_wrong_role_fails_gate():
    from bot.cogs.admin import _is_admin_or_mod

    m = _Member(_Perms(), roles=[_Role(123)])
    assert _is_admin_or_mod(m, moderator_role_id=456) is False


# --------------------------------------------------------------------------- #
# /mod command group registration + staff gating
# --------------------------------------------------------------------------- #

# All moderator commands now live as subcommands of the class-level /mod group.
EXPECTED_MOD_SUBCOMMANDS = {
    "warn",
    "warnings",
    "clearwarnings",
    "timeout",
    "untimeout",
    "ban",
    "unban",
    "kick",
    "purge",
    "slowmode",
    "modconfig",
    "mod_check",
    "log_test",
    "dryrun",
    "sync",
    "reload",
    "stats",
    "reset_daily",
    "lockdown",
    "config",
}


def test_mod_group_contains_all_subcommands():
    from bot.cogs.admin import AdminCog

    names = {c.name for c in AdminCog.mod.commands}
    assert names >= EXPECTED_MOD_SUBCOMMANDS, EXPECTED_MOD_SUBCOMMANDS - names


def test_no_flat_moderator_commands_remain():
    # Nothing should be registered as a top-level app command on the cog:
    # every moderator command must be a /mod subcommand.
    from bot.cogs.admin import AdminCog

    flat = {c.name for c in AdminCog.__cog_app_commands__}
    assert flat == {"mod"}, flat


def test_mod_group_is_staff_gated():

    from bot.cogs.admin import AdminCog

    g = AdminCog.mod
    assert g.guild_only is True
    # default_permissions hides /mod from non-staff at the Discord level.
    assert g.default_permissions is not None
    assert g.default_permissions.manage_messages is True


def test_mod_group_does_not_double_register_in_cog_load():
    # cog_load (if present) must NOT call tree.add_command(self.mod, ...);
    # a class-level Group registers itself, and a manual add would crash on load.
    import inspect

    from bot.cogs.admin import AdminCog

    cog_load = getattr(AdminCog, "cog_load", None)
    if cog_load is None:
        return  # no cog_load => nothing to double-register
    src = inspect.getsource(cog_load)
    assert "add_command" not in src
    assert "tree.sync" not in src
