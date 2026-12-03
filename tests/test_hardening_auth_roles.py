"""Regression tests for the public-release hardening of auth, panels and roles."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import app_commands

from bot.cogs.reaction_roles_cog import is_role_assignable as rr_assignable
from bot.cogs.self_roles_cog import (
    actor_may_grant,
    is_role_assignable,
    role_has_admin,
)
from bot.cogs.verification import VerificationCog
from bot.cogs.vsb_panels_cog import VSBPanelsCog
from bot.services.auth_service import resolve_login_ip
from bot.services.onboarding_service import OnboardingService
from bot.utils.webserver import WebserverStats


def test_login_ip_prefers_resolved_client_ip_over_spoofable_header():
    assert resolve_login_ip("203.0.113.7", {"X-Forwarded-For": "1.2.3.4"}) == "203.0.113.7"


def test_login_ip_falls_back_to_header():
    assert resolve_login_ip(None, {"X-Forwarded-For": "1.2.3.4, 10.0.0.1"}) == "1.2.3.4"
    assert resolve_login_ip(None, None) is None


def test_role_button_id_suffix_is_never_trusted():
    svc = OnboardingService(SimpleNamespace(host_role_id="111", absolvent_role_id="222"))
    assert svc._parse_role_custom_id("role_host_999999") == ("host", 111)
    assert svc._parse_role_custom_id("role_absolvent_5") == ("absolvent", 222)
    assert svc._parse_role_custom_id("role_host") == ("host", 111)
    assert svc._parse_role_custom_id("something_else") is None


def test_admin_roles_are_never_assignable():
    kw = {
        "role_managed": False,
        "role_is_default": False,
        "role_position": 1,
        "bot_top_position": 5,
    }
    assert is_role_assignable(**kw)
    assert not is_role_assignable(**kw, role_is_admin=True)
    assert not rr_assignable(**kw, role_is_admin=True)


def test_role_has_admin_only_for_real_administrator_permission():
    assert role_has_admin(SimpleNamespace(permissions=discord.Permissions(administrator=True)))
    assert not role_has_admin(SimpleNamespace(permissions=discord.Permissions.none()))
    assert not role_has_admin(MagicMock())


def test_actor_may_grant_follows_hierarchy():
    assert actor_may_grant(role_position=3, actor_top_position=5, actor_is_owner=False)
    assert not actor_may_grant(role_position=5, actor_top_position=5, actor_is_owner=False)
    assert actor_may_grant(role_position=9, actor_top_position=1, actor_is_owner=True)


def test_webserver_stats_forget_idle_ips():
    stats = WebserverStats(abuse_threshold=100, abuse_window_s=60, alert_cooldown_s=60)
    stats.record("198.51.100.1", status=200, now=1000.0)
    stats._last_alert["198.51.100.1"] = 1000.0
    stats._prune_idle_ips(now=2000.0)
    assert not stats._recent
    assert not stats._last_alert


def _interaction():
    inter = MagicMock()
    inter.user.id = 1
    inter.command = SimpleNamespace(name="status")
    inter.response.is_done.return_value = False
    inter.response.send_message = AsyncMock()
    inter.followup.send = AsyncMock()
    return inter


def test_verification_error_hook_replies_and_is_not_a_listener():
    cog = VerificationCog(MagicMock(embed_logger=None), None)
    assert not hasattr(VerificationCog.cog_app_command_error, "__cog_listener__")
    inter = _interaction()
    asyncio.run(cog.cog_app_command_error(inter, app_commands.AppCommandError("boom")))
    inter.response.send_message.assert_awaited_once()
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True


def test_vsb_panels_commands_require_manage_guild():
    cog = VSBPanelsCog(MagicMock())

    def check(manage_guild, guild="guild"):
        inter = MagicMock()
        inter.guild = guild
        inter.user.guild_permissions = discord.Permissions(manage_guild=manage_guild)
        return asyncio.run(cog.interaction_check(inter))

    assert check(True)
    assert not check(False)
    assert not check(True, guild=None)
