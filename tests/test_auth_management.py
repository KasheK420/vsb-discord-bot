"""
Unit tests for the pure (Discord/DB-free) helpers added while hardening the
VERIFICATION and AUTH_MANAGEMENT cogs.

Covered:
  * auth_management_cog._clean_role_id_set  — drops None and the 0 "unset"
                                              sentinel, coerces strings to int.
  * auth_management_cog.user_is_active       — verified gate, tolerant of None /
                                              missing keys.
  * auth_management_cog.estimate_purge_minutes — batch-based ETA (ceil), no
                                              fractional-batch underestimate.
  * verification.format_verify_status        — maps a users row to Czech/English
                                              display fields, tolerant of None /
                                              partial rows.

These never touch Discord or the database, so they run without fixtures.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_auth_management.py -v
"""

import os
import sys
from datetime import datetime, timezone

import pytest
from discord import Permissions, app_commands

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.auth_management_cog import (  # noqa: E402
    AuthManagementCog,
    _clean_role_id_set,
    estimate_purge_minutes,
    user_is_active,
)
from bot.cogs.verification import VerificationCog, format_verify_status  # noqa: E402


# --------------------------------------------------------------------------- #
# _clean_role_id_set
# --------------------------------------------------------------------------- #

def test_clean_role_id_set_drops_none():
    assert _clean_role_id_set(None, None) == set()


def test_clean_role_id_set_drops_zero_sentinel():
    # moderator_role_id / vip_role_id default to 0 in config; 0 is not a real role
    assert _clean_role_id_set(0, 0) == set()


def test_clean_role_id_set_keeps_real_ids():
    assert _clean_role_id_set(123, 456) == {123, 456}


def test_clean_role_id_set_coerces_strings():
    # config values can arrive as strings from env
    assert _clean_role_id_set("123", "0", None, 456) == {123, 456}


def test_clean_role_id_set_ignores_non_numeric():
    assert _clean_role_id_set("abc", "12") == {12}


def test_clean_role_id_set_dedupes():
    assert _clean_role_id_set(7, "7", 7) == {7}


def test_clean_role_id_set_drops_negative():
    assert _clean_role_id_set(-1, 5) == {5}


# --------------------------------------------------------------------------- #
# user_is_active
# --------------------------------------------------------------------------- #

def test_user_is_active_true():
    assert user_is_active({"activity": 1}) is True


def test_user_is_active_inactive():
    assert user_is_active({"activity": 0}) is False


def test_user_is_active_none_row():
    assert user_is_active(None) is False


def test_user_is_active_empty_row():
    assert user_is_active({}) is False


def test_user_is_active_missing_activity_key():
    assert user_is_active({"login": "abc0123"}) is False


def test_user_is_active_non_one_truthy_value():
    # activity is an int flag; anything other than exactly 1 is not active
    assert user_is_active({"activity": 2}) is False
    assert user_is_active({"activity": True}) is True  # True == 1 in Python


# --------------------------------------------------------------------------- #
# estimate_purge_minutes
# --------------------------------------------------------------------------- #

def test_estimate_zero_queue():
    assert estimate_purge_minutes(0) == 0.0


def test_estimate_negative_queue():
    assert estimate_purge_minutes(-5) == 0.0


def test_estimate_single_batch():
    # 1..100 users => 1 batch => 5 minutes
    assert estimate_purge_minutes(1) == 5.0
    assert estimate_purge_minutes(100) == 5.0


def test_estimate_rounds_up_partial_batch():
    # 101 users => 2 batches (ceil) => 10 minutes (old code gave 5.05)
    assert estimate_purge_minutes(101) == 10.0


def test_estimate_multiple_full_batches():
    assert estimate_purge_minutes(250) == 15.0  # ceil(2.5)=3 batches * 5


def test_estimate_custom_batch_and_interval():
    assert estimate_purge_minutes(10, batch_size=5, interval_minutes=2) == 4.0


def test_estimate_zero_batch_size_safe():
    assert estimate_purge_minutes(100, batch_size=0) == 0.0


# --------------------------------------------------------------------------- #
# format_verify_status
# --------------------------------------------------------------------------- #

def test_format_status_none_row_unverified():
    info = format_verify_status(None)
    assert info["verified"] is False
    assert "Neověřený" in info["status"]
    assert info["login"] == "—"
    assert info["verified_at"] == "—"


def test_format_status_active_student():
    info = format_verify_status({"activity": 1, "type": 0, "login": "abc0123"})
    assert info["verified"] is True
    assert info["type"] == "Student"
    assert info["login"] == "abc0123"


def test_format_status_active_teacher():
    info = format_verify_status({"activity": 1, "type": 2, "login": "doe01"})
    assert info["verified"] is True
    assert "Teacher" in info["type"]


def test_format_status_inactive_user():
    info = format_verify_status({"activity": 0, "type": 0, "login": "old99"})
    assert info["verified"] is False
    assert "Neaktivní" in info["status"]


def test_format_status_formats_verified_at():
    dt = datetime(2026, 5, 31, 14, 30, tzinfo=timezone.utc)
    info = format_verify_status({"activity": 1, "type": 0, "login": "x", "verified_at": dt})
    assert info["verified_at"] == "2026-05-31 14:30 UTC"


def test_format_status_partial_row_no_login():
    # row exists but login/verified_at missing -> graceful dashes
    info = format_verify_status({"activity": 1, "type": 0})
    assert info["login"] == "—"
    assert info["verified_at"] == "—"


def test_format_status_verified_at_non_datetime():
    info = format_verify_status({"activity": 1, "type": 0, "login": "x", "verified_at": "garbage"})
    assert info["verified_at"] == "—"


# --------------------------------------------------------------------------- #
# Command-group structure: STAFF /auth  vs  USER /verify
# --------------------------------------------------------------------------- #
#
# Mapping (flat -> grouped):
#   force_reverify   -> /auth force_reverify   (staff)
#   restore_roles    -> /auth restore_roles    (staff)
#   user_cas_info    -> /auth user_cas_info    (staff)
#   purge_status     -> /auth purge_status     (staff)
#   setup_verification -> /auth setup          (staff, moved from verification)
#   verify_status    -> /verify status         (user)
#   claim_role       -> /verify claim          (user, moved from auth_management)


def test_auth_is_class_level_group():
    # Class-level (sdílená přes třídu), ne instanční.
    assert isinstance(AuthManagementCog.auth, app_commands.Group)
    assert AuthManagementCog.auth.name == "auth"


def test_auth_group_is_guild_only_and_staff_gated():
    grp = AuthManagementCog.auth
    assert grp.guild_only is True
    # default_permissions = Manage Server (staff gate na úrovni Discordu)
    assert grp.default_permissions == Permissions(manage_guild=True)
    assert grp.default_permissions.manage_guild is True


def test_auth_group_has_all_staff_subcommands():
    names = {c.name for c in AuthManagementCog.auth.commands}
    assert names == {
        "force_reverify",
        "restore_roles",
        "user_cas_info",
        "purge_status",
        "setup",
    }


def test_verify_is_class_level_group():
    assert isinstance(VerificationCog.verify, app_commands.Group)
    assert VerificationCog.verify.name == "verify"


def test_verify_group_is_guild_only_no_default_permissions():
    grp = VerificationCog.verify
    assert grp.guild_only is True
    # USER group — kdokoli ověřený; ŽÁDNÉ default_permissions.
    assert grp.default_permissions is None


def test_verify_group_has_all_user_subcommands():
    names = {c.name for c in VerificationCog.verify.commands}
    assert names == {"status", "claim"}


def test_auth_cog_has_no_flat_app_commands():
    # Po refactoru nesmí na auth cogu zůstat ploché (top-level) @app_commands.command.
    flat = [
        m
        for m in vars(AuthManagementCog).values()
        if isinstance(m, app_commands.Command) and m.parent is None
    ]
    assert flat == []
    in_group = [
        m for m in vars(AuthManagementCog).values() if isinstance(m, app_commands.Command)
    ]
    assert in_group, "očekávané slash subkomandy v namespace"
    assert all(m.parent is AuthManagementCog.auth for m in in_group)


def test_verification_cog_has_no_flat_app_commands():
    flat = [
        m
        for m in vars(VerificationCog).values()
        if isinstance(m, app_commands.Command) and m.parent is None
    ]
    assert flat == []
    in_group = [
        m for m in vars(VerificationCog).values() if isinstance(m, app_commands.Command)
    ]
    assert in_group, "očekávané slash subkomandy v namespace"
    assert all(m.parent is VerificationCog.verify for m in in_group)
