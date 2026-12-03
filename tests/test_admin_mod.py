"""
Unit tests for the manual moderator tooling (admin.py + service helpers).

These cover the pure, Discord/DB-free logic that decides:
  - how a timeout duration string is parsed and clamped,
  - whether a manual moderation target is valid (self/bot/owner/admin/hierarchy),
  - the runtime dry-run override toggled by /mod-admin dryrun,
  - the shared admin/moderator permission gate.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_admin_mod.py -v
"""

import asyncio
import os
import sys
from types import SimpleNamespace

import discord
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
# NOTE: no module-level os.chdir() here on purpose. It used to run at import
# time, which silently changed the working directory for every *other* test
# module collected in the same session. Only SmartModerationService needs the
# repo root (its config path is relative), so the chdir lives in its fixture.

from bot.services.smart_moderation_service import (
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
    """
    Build the service with cwd pinned to the repo root (it loads
    ``bot/config/moderation.json`` by relative path), then restore the previous
    cwd so this module does not leak a chdir into the rest of the suite.
    """
    previous = os.getcwd()
    os.chdir(ROOT)
    try:
        return SmartModerationService()
    finally:
        os.chdir(previous)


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

# Moderator commands live as subcommands of the class-level /mod group; the
# administrator-only ones live in the sibling /mod-admin group, because Discord
# honours default_permissions only on top-level commands/groups.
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
}
EXPECTED_MOD_ADMIN_SUBCOMMANDS = {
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
    assert names == EXPECTED_MOD_SUBCOMMANDS, names ^ EXPECTED_MOD_SUBCOMMANDS


def test_mod_admin_group_contains_all_admin_subcommands():
    from bot.cogs.admin import AdminCog

    names = {c.name for c in AdminCog.mod_admin.commands}
    assert names == EXPECTED_MOD_ADMIN_SUBCOMMANDS, names ^ EXPECTED_MOD_ADMIN_SUBCOMMANDS


def test_no_flat_moderator_commands_remain():
    # Nothing should be registered as a top-level app command on the cog:
    # every moderator command must be a /mod or /mod-admin subcommand.
    from bot.cogs.admin import AdminCog

    flat = {c.name for c in AdminCog.__cog_app_commands__}
    assert flat == {"mod", "mod-admin"}, flat


def test_mod_group_is_staff_gated():

    from bot.cogs.admin import AdminCog

    g = AdminCog.mod
    assert g.guild_only is True
    # default_permissions hides /mod from non-staff at the Discord level.
    assert g.default_permissions is not None
    assert g.default_permissions.manage_messages is True


def test_mod_admin_group_is_administrator_gated():
    from bot.cogs.admin import AdminCog

    g = AdminCog.mod_admin
    assert g.guild_only is True
    assert g.default_permissions is not None
    assert g.default_permissions.administrator is True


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


# --------------------------------------------------------------------------- #
# /mod purge — `count` means "messages deleted", not "messages searched"
#
# The old implementation passed `count` straight into `channel.purge(limit=...)`.
# In the Discord API `limit` is the *search window*, so a filtered purge deleted
# only the target's messages that happened to fall inside the last `count`
# messages — typically a small fraction of what the moderator asked for — and
# then reported the small number as a success. These tests pin the fixed
# semantics: search until `count` matches are found or the scan ceiling runs out,
# and tell the truth either way.
# --------------------------------------------------------------------------- #

SPAMMER_ID = 4242
BYSTANDER_ID = 777
MOD_ID = 1001


class _AsyncIter:
    """Minimal stand-in for discord.py's async history iterator."""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class FakeAuthor:
    def __init__(self, user_id):
        self.id = user_id


class FakeMessage:
    def __init__(self, message_id, author_id):
        self.id = message_id
        self.author = FakeAuthor(author_id)

    def __repr__(self):  # pragma: no cover - debugging aid
        return f"<Msg {self.id} by {self.author.id}>"


class FakeChannel(discord.TextChannel):
    """
    Stand-in for a text channel. Subclasses the real class because admin.py
    gates purge on ``isinstance(channel, (discord.TextChannel, discord.Thread))``.

    ``messages`` is newest-first, exactly like ``channel.history()``.
    """

    def __init__(self, messages, cid=555, name="general"):
        self.id = cid
        self.name = name
        self.messages = list(messages)
        self.deleted = []
        self.history_limits = []

    def history(self, limit=None, **kwargs):
        self.history_limits.append(limit)
        window = self.messages if limit is None else self.messages[:limit]
        return _AsyncIter(window)

    async def delete_messages(self, messages, reason=None):
        for m in messages:
            self.messages.remove(m)
        self.deleted.extend(messages)

    async def purge(self, *, limit=100, check=None, **kwargs):
        """
        Faithful to the real API: ``limit`` is the SEARCH WINDOW, not the number
        of messages deleted. The old admin.py implementation leaned on this, and
        that mismatch is precisely what the tests below catch.
        """
        window = self.messages[:limit]
        hits = [m for m in window if check is None or check(m)]
        for m in hits:
            self.messages.remove(m)
        self.deleted.extend(hits)
        return hits


class FakePerms:
    def __init__(self, **kw):
        self.administrator = kw.get("administrator", False)
        self.kick_members = kw.get("kick_members", False)
        self.ban_members = kw.get("ban_members", False)
        self.moderate_members = kw.get("moderate_members", False)
        self.manage_messages = kw.get("manage_messages", True)
        self.manage_channels = kw.get("manage_channels", False)


class FakeMember(discord.Member):
    """
    Stand-in for a guild member. Subclasses the real class because
    ``AdminCog._ensure_mod`` gates on ``isinstance(user, discord.Member)``.
    ``Member.id``/``roles``/``guild_permissions`` are read-only properties, so
    they are overridden rather than assigned.
    """

    def __init__(self, user_id, perms=None, roles=None):
        self._user = SimpleNamespace(id=user_id, name=f"u{user_id}", display_name=f"u{user_id}")
        self._perms = perms or FakePerms()
        self._role_list = list(roles or [])

    @property
    def guild_permissions(self):
        return self._perms

    @property
    def roles(self):
        return self._role_list


class FakeResponse:
    def __init__(self):
        self.deferred = False

    async def defer(self, ephemeral=False):
        self.deferred = True

    def is_done(self):
        return self.deferred


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, *, view=None, embed=None, ephemeral=False):
        self.sent.append(SimpleNamespace(content=content, view=view, embed=embed))
        return SimpleNamespace(id=1)


class FakeInteraction:
    def __init__(self, user, channel, guild=None):
        self.user = user
        self.channel = channel
        self.guild = guild
        self.response = FakeResponse()
        self.followup = FakeFollowup()

    @property
    def reply(self) -> str:
        assert self.followup.sent, "command sent no reply"
        return self.followup.sent[-1].content or ""

    @property
    def view(self):
        assert self.followup.sent, "command sent no reply"
        return self.followup.sent[-1].view


class FakeButtonInteraction:
    """Component interaction used to press the confirm/cancel buttons."""

    def __init__(self, user):
        self.user = user
        self.edits = []
        self.ephemeral_replies = []
        self.response = SimpleNamespace(
            edit_message=self._edit_message,
            send_message=self._send_message,
        )

    async def _edit_message(self, content=None, view=None):
        self.edits.append(content)

    async def _send_message(self, content=None, ephemeral=False):
        self.ephemeral_replies.append(content)

    async def edit_original_response(self, content=None, view=None):
        self.edits.append(content)


def _make_cog():
    from bot.cogs.admin import AdminCog

    cog = AdminCog.__new__(AdminCog)
    cog.bot = SimpleNamespace(
        embed_logger=None,
        config=SimpleNamespace(moderator_role_id=0),
        user=SimpleNamespace(id=9),
    )
    return cog


def _run_purge(channel, count, user=None, actor=None):
    """Invoke /mod purge end-to-end and return the interaction for inspection."""
    from bot.cogs.admin import AdminCog

    actor = actor or FakeMember(MOD_ID, FakePerms(manage_messages=True))
    interaction = FakeInteraction(actor, channel)
    asyncio.run(AdminCog.purge.callback(_make_cog(), interaction, count, user))
    return interaction


def _mixed_history(total, spammer_every=5):
    """Newest-first history where every Nth message belongs to the spammer."""
    return [
        FakeMessage(10_000 - i, SPAMMER_ID if i % spammer_every == 0 else BYSTANDER_ID)
        for i in range(total)
    ]


# --- 1. count = messages deleted, even when a user filter is set ------------- #


def test_filtered_purge_deletes_requested_count_not_window():
    # 200 messages, spammer owns every 5th => 40 of them, scattered.
    channel = FakeChannel(_mixed_history(200, spammer_every=5))
    spammer = FakeMember(SPAMMER_ID)

    interaction = _run_purge(channel, 10, user=spammer)

    # Old behaviour: purge(limit=10) searched 10 messages and deleted the 2
    # spammer messages inside that window.
    assert len(channel.deleted) == 10, f"deleted {len(channel.deleted)}, expected 10"
    assert "Smazáno 10" in interaction.reply
    # And it must not have over-deleted either.
    assert sum(1 for m in channel.messages if m.author.id == SPAMMER_ID) == 30


def test_filtered_purge_only_touches_the_target_user():
    channel = FakeChannel(_mixed_history(200, spammer_every=4))
    spammer = FakeMember(SPAMMER_ID)

    _run_purge(channel, 25, user=spammer)

    assert len(channel.deleted) == 25
    assert all(m.author.id == SPAMMER_ID for m in channel.deleted)
    # Nobody else lost a message.
    assert sum(1 for m in channel.messages if m.author.id == BYSTANDER_ID) == 150


def test_filtered_purge_scans_beyond_the_requested_count():
    channel = FakeChannel(_mixed_history(200, spammer_every=5))
    _run_purge(channel, 10, user=FakeMember(SPAMMER_ID))

    # The search window must be the explicit scan ceiling, never `count`.
    from bot.cogs.admin import PURGE_SCAN_LIMIT

    assert channel.history_limits == [PURGE_SCAN_LIMIT]


# --- 2. an exhausted scan ceiling is admitted, not papered over -------------- #


def test_purge_admits_when_scan_ceiling_is_exhausted():
    from bot.cogs.admin import PURGE_SCAN_LIMIT

    # Only 5 spammer messages inside the scan ceiling; the rest sit past it.
    history = [FakeMessage(1000 + i, SPAMMER_ID) for i in range(5)]
    history += [FakeMessage(2000 + i, BYSTANDER_ID) for i in range(PURGE_SCAN_LIMIT + 200)]
    channel = FakeChannel(history)

    interaction = _run_purge(channel, 20, user=FakeMember(SPAMMER_ID))
    reply = interaction.reply

    assert len(channel.deleted) == 5
    # It must report the shortfall, not a bare "done".
    assert "5 z 20" in reply, reply
    assert str(PURGE_SCAN_LIMIT) in reply, reply
    assert not reply.startswith("✅"), reply


def test_purge_distinguishes_short_channel_from_exhausted_ceiling():
    # Channel simply has fewer matches than requested, ceiling never reached.
    channel = FakeChannel([FakeMessage(1, SPAMMER_ID), FakeMessage(2, BYSTANDER_ID)])

    interaction = _run_purge(channel, 20, user=FakeMember(SPAMMER_ID))
    reply = interaction.reply

    assert len(channel.deleted) == 1
    assert "1 z 20" in reply, reply
    # Different wording: nothing was truncated, the channel is just short.
    assert "kanálu" in reply, reply


def test_purge_reports_full_success_without_lying():
    channel = FakeChannel(_mixed_history(100, spammer_every=2))
    interaction = _run_purge(channel, 15, user=FakeMember(SPAMMER_ID))

    assert len(channel.deleted) == 15
    assert interaction.reply.startswith("✅")
    assert "Smazáno 15" in interaction.reply


# --- 3. the filter itself ---------------------------------------------------- #


def test_purge_filter_passes_only_the_target_user():
    from bot.cogs.admin import _purge_matches

    mine = FakeMessage(1, SPAMMER_ID)
    theirs = FakeMessage(2, BYSTANDER_ID)

    assert _purge_matches(mine, SPAMMER_ID) is True
    assert _purge_matches(theirs, SPAMMER_ID) is False
    # No filter => everything passes.
    assert _purge_matches(theirs, None) is True


def test_purge_filter_rejects_authorless_messages():
    from bot.cogs.admin import _purge_matches

    ghost = SimpleNamespace(id=1, author=None)
    assert _purge_matches(ghost, SPAMMER_ID) is False
    assert _purge_matches(SimpleNamespace(id=2), SPAMMER_ID) is False


# --- 4. confirmation for large, unfiltered (irreversible) purges ------------- #


def test_large_unfiltered_purge_requires_confirmation():
    from bot.cogs.admin import PURGE_CONFIRM_THRESHOLD, ConfirmPurgeView

    channel = FakeChannel(_mixed_history(200))
    interaction = _run_purge(channel, PURGE_CONFIRM_THRESHOLD + 1)

    assert channel.deleted == [], "nothing may be deleted before confirmation"
    assert isinstance(interaction.view, ConfirmPurgeView)
    assert "Nevratné" in interaction.reply


def test_small_unfiltered_purge_runs_without_confirmation():
    from bot.cogs.admin import PURGE_CONFIRM_THRESHOLD

    channel = FakeChannel(_mixed_history(200))
    interaction = _run_purge(channel, PURGE_CONFIRM_THRESHOLD)

    assert len(channel.deleted) == PURGE_CONFIRM_THRESHOLD
    assert interaction.view is None


def test_filtered_purge_skips_confirmation():
    # A filtered purge names its target, so it cannot nuke the channel.
    channel = FakeChannel(_mixed_history(200, spammer_every=2))
    interaction = _run_purge(channel, 50, user=FakeMember(SPAMMER_ID))

    assert interaction.view is None
    assert len(channel.deleted) == 50


def test_confirm_button_performs_the_deletion():
    from bot.cogs.admin import ConfirmPurgeView

    channel = FakeChannel(_mixed_history(200))
    actor = FakeMember(MOD_ID, FakePerms(manage_messages=True))
    interaction = _run_purge(channel, 40, actor=actor)
    view = interaction.view

    press = FakeButtonInteraction(actor)
    asyncio.run(ConfirmPurgeView.confirm(view, press, None))

    assert view.confirmed is True
    assert len(channel.deleted) == 40
    assert any("Smazáno 40" in (e or "") for e in press.edits), press.edits


def test_cancel_button_deletes_nothing():
    from bot.cogs.admin import ConfirmPurgeView

    channel = FakeChannel(_mixed_history(200))
    actor = FakeMember(MOD_ID, FakePerms(manage_messages=True))
    view = _run_purge(channel, 40, actor=actor).view

    press = FakeButtonInteraction(actor)
    asyncio.run(ConfirmPurgeView.cancel(view, press, None))

    assert view.confirmed is False
    assert channel.deleted == []


def test_confirmation_is_locked_to_the_invoker():
    from bot.cogs.admin import ConfirmPurgeView

    channel = FakeChannel(_mixed_history(200))
    view = _run_purge(channel, 40).view

    intruder = FakeButtonInteraction(FakeMember(9999, FakePerms(administrator=True)))
    asyncio.run(ConfirmPurgeView.confirm(view, intruder, None))

    assert channel.deleted == []
    assert view.confirmed is None
    assert intruder.ephemeral_replies, "the intruder should get a refusal"


# --- 5. preserved guarantees ------------------------------------------------- #


def test_purge_clamps_count_to_the_bulk_delete_ceiling():
    from bot.cogs.admin import PURGE_MAX_COUNT

    channel = FakeChannel(_mixed_history(600, spammer_every=1))
    _run_purge(channel, 5000, user=FakeMember(SPAMMER_ID))

    assert len(channel.deleted) == PURGE_MAX_COUNT


def test_purge_requires_manage_messages():
    channel = FakeChannel(_mixed_history(50))
    powerless = FakeMember(MOD_ID, FakePerms(manage_messages=False, moderate_members=True))

    interaction = _run_purge(channel, 5, actor=powerless)

    assert channel.deleted == []
    assert "Manage Messages" in interaction.reply


def test_purge_rejects_non_staff():
    channel = FakeChannel(_mixed_history(50))
    rando = FakeMember(MOD_ID, FakePerms(manage_messages=False))

    interaction = _run_purge(channel, 5, actor=rando)

    assert channel.deleted == []
    assert "oprávnění" in interaction.reply


def test_purge_logs_the_action_with_honest_numbers():
    from bot.cogs.admin import AdminCog

    logged = {}

    async def _capture(**kwargs):
        logged.update(kwargs)

    channel = FakeChannel(_mixed_history(200, spammer_every=5))
    cog = _make_cog()
    cog._mod_log = _capture
    actor = FakeMember(MOD_ID, FakePerms(manage_messages=True))
    interaction = FakeInteraction(actor, channel)

    asyncio.run(AdminCog.purge.callback(cog, interaction, 10, FakeMember(SPAMMER_ID)))

    assert logged["action"] == "PURGE"
    assert logged["extra"]["Smazáno"] == "10"
    assert logged["extra"]["Požadováno"] == "10"
    assert int(logged["extra"]["Prohledáno"]) >= 46  # had to look past the first 10


def test_untimeout_refuses_an_administrator_target():
    """Regression: /mod untimeout used to skip the target/hierarchy guard."""
    from bot.cogs.admin import AdminCog

    calls = []

    class _Target(FakeMember):
        top_role = SimpleNamespace(position=5)

        async def timeout(self, until, reason=None):
            calls.append(until)

    target = _Target(500, FakePerms(administrator=True))
    guild = SimpleNamespace(
        me=None,
        owner_id=1,
        get_member=lambda uid: target if uid == 500 else None,
    )

    class _Actor(FakeMember):
        top_role = SimpleNamespace(position=9)

    actor = _Actor(MOD_ID, FakePerms(manage_messages=True))
    interaction = FakeInteraction(actor, FakeChannel([]), guild=guild)

    asyncio.run(AdminCog.untimeout.callback(_make_cog(), interaction, target))

    assert calls == []
    assert "administrátor" in interaction.reply


def test_command_error_handler_uses_the_hook_discord_py_actually_calls():
    """Regression: the handler was a listener for an event discord.py never dispatches."""
    from bot.cogs.admin import AdminCog

    assert not hasattr(AdminCog.cog_app_command_error, "__cog_special_method__")


_IN_GUILD = object()


def _check_interaction(user, guild=_IN_GUILD):
    sent = []

    async def _send(content=None, ephemeral=False):
        sent.append(content)

    return (
        SimpleNamespace(user=user, guild=guild, response=SimpleNamespace(send_message=_send)),
        sent,
    )


def test_ipban_cog_interaction_check_requires_administrator():
    from bot.cogs.ip_ban_cog import IPBanCog

    cog = IPBanCog.__new__(IPBanCog)
    admin = FakeMember(1, FakePerms(administrator=True))
    mod = FakeMember(2, FakePerms(manage_messages=True))

    itx, sent = _check_interaction(admin)
    assert asyncio.run(cog.interaction_check(itx)) is True
    itx, sent = _check_interaction(mod)
    assert asyncio.run(cog.interaction_check(itx)) is False
    assert sent
    itx, sent = _check_interaction(admin, guild=None)
    assert asyncio.run(cog.interaction_check(itx)) is False


def test_honeypot_cog_interaction_check_requires_staff():
    from bot.cogs.honeypot_cog import HoneypotCog

    cog = HoneypotCog.__new__(HoneypotCog)
    mod = FakeMember(2, FakePerms(manage_messages=True))
    plain = FakeMember(3, FakePerms(manage_messages=False))

    itx, _ = _check_interaction(mod)
    assert asyncio.run(cog.interaction_check(itx)) is True
    itx, sent = _check_interaction(plain)
    assert asyncio.run(cog.interaction_check(itx)) is False
    assert sent
