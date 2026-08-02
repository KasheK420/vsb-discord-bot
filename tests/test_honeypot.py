"""
Unit tests for the honeypot's decision logic (bot.cogs.honeypot_cog).

Mostly the Discord-free helpers: which action an offence count maps to, who is
immune, and how the pre-deletion archive is rendered.

Two things are covered end-to-end through the cog because they are exactly what
pure helpers could not catch:

* the escalation *rate* — a burst of messages must not walk mute -> kick -> ban
  before the first punishment has had a chance to land, and the ban is the one
  irreversible step the bot takes on its own;
* the immunity *producer* — the role-ID set is built from config where
  MODERATOR_ROLE_ID defaults to "0" and zeros are dropped, so passing a
  hand-made set into ``is_immune`` proves nothing about the real server.

Time is injected everywhere (``now=``), never slept on.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_honeypot.py -v
"""

import asyncio
import os
import sys

import discord
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bot.cogs.honeypot_cog as honeypot_cog  # noqa: E402
from bot.cogs.honeypot_cog import (  # noqa: E402
    BULK_DELETE_CHUNK,
    ESCALATION_COOLDOWN_SECONDS,
    MUTE_DURATION_SECONDS,
    PURGE_WINDOW_SECONDS,
    STAFF_PERMISSION_FLAGS,
    HoneypotCog,
    cooldown_remaining,
    decide_action,
    format_purge_summary,
    has_staff_permissions,
    is_immune,
    should_count_offense,
    truncate_archive,
)
from bot.services.message_index_service import DEFAULT_MAX_PER_USER  # noqa: E402

# --------------------------------------------------------------------------- #
# Escalation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "count,expected",
    [(1, "mute"), (2, "kick"), (3, "ban")],
)
def test_escalation_ladder(count, expected):
    assert decide_action(count) == expected


def test_counts_beyond_three_keep_banning():
    """No milder step exists past 3 — returning something else would no-op."""
    assert decide_action(4) == "ban"
    assert decide_action(99) == "ban"


def test_zero_or_negative_count_is_treated_as_first_offence():
    """A DB outage makes record_offense return 1; anything odd must fail safe."""
    assert decide_action(0) == "mute"
    assert decide_action(-5) == "mute"


# --------------------------------------------------------------------------- #
# Immunity
# --------------------------------------------------------------------------- #


def _immune(**overrides):
    base = {
        "is_bot": False,
        "is_webhook": False,
        "member_role_ids": set(),
        "privileged_role_ids": {10, 20},
        "has_staff_permission": False,
    }
    base.update(overrides)
    return is_immune(**base)


def test_plain_member_is_not_immune():
    assert _immune(member_role_ids={99}) is False


def test_bots_and_webhooks_are_immune():
    assert _immune(is_bot=True) is True
    assert _immune(is_webhook=True) is True


def test_privileged_role_grants_immunity():
    assert _immune(member_role_ids={99, 20}) is True


def test_administrator_permission_grants_immunity():
    """Discord refuses to punish someone above the bot, so never even try."""
    assert _immune(has_staff_permission=True) is True


def test_member_with_no_roles_and_no_perms_is_punishable():
    assert _immune() is False


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def test_purge_summary_counts_messages_and_channels():
    assert format_purge_summary({1: [1, 2], 2: [3]}) == "3 zpráv v 2 kanálech"


def test_purge_summary_handles_nothing_to_delete():
    assert format_purge_summary({}) == "žádné další zprávy"


def test_archive_renders_channel_and_content():
    out = truncate_archive([{"channel_id": 42, "content": "ahoj"}])
    assert "<#42>" in out
    assert "ahoj" in out


def test_archive_replaces_newlines_so_the_embed_stays_readable():
    out = truncate_archive([{"channel_id": 1, "content": "a\nb\nc"}])
    assert "\n" not in out.split(": ", 1)[1]


def test_archive_marks_empty_content():
    out = truncate_archive([{"channel_id": 1, "content": ""}])
    assert "_(bez textu)_" in out


def test_archive_respects_the_character_budget():
    entries = [{"channel_id": 1, "content": "x" * 150} for _ in range(50)]
    out = truncate_archive(entries, limit=500)
    assert len(out) <= 560  # budget plus the trailing "a další" line
    assert "a další" in out


def test_archive_of_nothing():
    assert truncate_archive([]) == "_(žádný obsah)_"


def test_long_single_message_is_clipped():
    out = truncate_archive([{"channel_id": 1, "content": "y" * 500}])
    assert "…" in out
    assert len(out) < 250


# --------------------------------------------------------------------------- #
# Constants that encode Discord's limits
# --------------------------------------------------------------------------- #


def test_bulk_delete_chunk_respects_discord_limit():
    """
    Discord caps bulk delete at 100, and discord.py raises ClientException —
    not HTTPException — when handed more, so the except clause would not catch
    it. The purge chunks instead; this pins the chunk size.
    """
    assert 1 < BULK_DELETE_CHUNK <= 100


def test_a_full_index_needs_more_than_one_chunk():
    """
    The index holds up to 500 messages per user, so a purge genuinely can
    exceed one bulk-delete call. If this ever stopped being true the chunking
    would be dead code and the limit could silently regress.
    """
    assert DEFAULT_MAX_PER_USER > BULK_DELETE_CHUNK


def test_purge_window_is_within_bulk_delete_age_limit():
    """Bulk delete refuses messages older than 14 days; 30 minutes is safe."""
    assert PURGE_WINDOW_SECONDS < 14 * 24 * 3600


def test_mute_is_within_discord_timeout_maximum():
    """Discord rejects a timeout longer than 28 days."""
    assert 0 < MUTE_DURATION_SECONDS <= 28 * 24 * 3600


def test_escalation_cooldown_is_long_enough_to_be_meaningful():
    """
    The cooldown exists so a burst cannot outrun the first punishment. Anything
    under a few seconds would be shorter than a paste-storm and the guarantee
    would be gone; anything over an hour would stop the trap from working.
    """
    assert 10 <= ESCALATION_COOLDOWN_SECONDS <= 3600


# --------------------------------------------------------------------------- #
# Escalation cooldown — pure part
# --------------------------------------------------------------------------- #


def test_first_ever_offence_always_counts():
    assert should_count_offense(None, now=1000.0, cooldown_seconds=60) is True


def test_offence_inside_the_cooldown_does_not_count():
    assert should_count_offense(1000.0, now=1002.0, cooldown_seconds=60) is False


def test_offence_exactly_at_the_cooldown_counts():
    """Boundary is inclusive — otherwise a stuck clock could never escalate."""
    assert should_count_offense(1000.0, now=1060.0, cooldown_seconds=60) is True


def test_offence_after_the_cooldown_counts():
    assert should_count_offense(1000.0, now=1200.0, cooldown_seconds=60) is True


def test_cooldown_remaining_counts_down_and_floors_at_zero():
    assert cooldown_remaining(1000.0, now=1010.0, cooldown_seconds=60) == 50.0
    assert cooldown_remaining(1000.0, now=9999.0, cooldown_seconds=60) == 0.0
    assert cooldown_remaining(None, now=1.0, cooldown_seconds=60) == 0.0


# --------------------------------------------------------------------------- #
# Staff permissions
# --------------------------------------------------------------------------- #


class _FakePerms:
    """A permissions-shaped object; every flag defaults to False."""

    def __init__(self, **flags):
        for flag in STAFF_PERMISSION_FLAGS:
            setattr(self, flag, False)
        for name, value in flags.items():
            setattr(self, name, value)


def test_no_permissions_object_is_not_staff():
    assert has_staff_permissions(None) is False


def test_plain_member_permissions_are_not_staff():
    assert has_staff_permissions(_FakePerms()) is False


@pytest.mark.parametrize("flag", STAFF_PERMISSION_FLAGS)
def test_each_staff_permission_counts(flag):
    assert has_staff_permissions(_FakePerms(**{flag: True})) is True


def test_administrator_is_among_the_staff_permissions():
    assert "administrator" in STAFF_PERMISSION_FLAGS


# --------------------------------------------------------------------------- #
# Cog-level fakes
# --------------------------------------------------------------------------- #

HONEYPOT_CHANNEL = 4242
BOT_USER_ID = 999


class _FakeRole:
    def __init__(self, rid):
        self.id = rid


class _FakeMember(discord.Member):
    """
    A real ``discord.Member`` subclass, because ``on_message`` decides whether
    it has a member at all with ``isinstance``. Member's proxied attributes are
    read-only properties, so they are re-declared here rather than assigned.
    """

    def __init__(self, uid=1, role_ids=(), perms=None):
        self._uid = uid
        self._role_ids = tuple(role_ids)
        self._perms = perms if perms is not None else _FakePerms()
        self.timeouts = []
        self.kicks = []
        self.dms = []

    id = property(lambda self: self._uid)
    bot = property(lambda self: False)
    mention = property(lambda self: f"<@{self._uid}>")
    roles = property(lambda self: [_FakeRole(r) for r in self._role_ids])
    guild_permissions = property(lambda self: self._perms)

    def __str__(self):
        return f"Fake#{self._uid}"

    async def timeout(self, until, reason=None):
        self.timeouts.append(reason)

    async def kick(self, reason=None):
        self.kicks.append(reason)

    async def send(self, **kwargs):
        self.dms.append(kwargs)


class _FakeGuild:
    def __init__(self, gid=1):
        self.id = gid
        self.name = "Testovací server"
        self.bans = []

    def get_channel_or_thread(self, _channel_id):
        return None

    async def ban(self, user, reason=None, delete_message_seconds=None):
        self.bans.append((getattr(user, "id", user), reason))


class _FakeChannel:
    def __init__(self, cid=HONEYPOT_CHANNEL):
        self.id = cid


class _FakeMessage:
    _next_id = 5000

    def __init__(self, author, guild, content="spam", channel_id=HONEYPOT_CHANNEL):
        type(self)._next_id += 1
        self.id = type(self)._next_id
        self.author = author
        self.guild = guild
        self.channel = _FakeChannel(channel_id)
        self.content = content
        self.webhook_id = None
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _FakeConfig:
    def __init__(self, admin_role_id=0, moderator_role_id=0):
        self.admin_role_id = admin_role_id
        self.moderator_role_id = moderator_role_id
        self.honeypot_channel_id = HONEYPOT_CHANNEL


class _CapturingLogger:
    def __init__(self):
        self.calls = []

    async def log_custom(self, **kwargs):
        self.calls.append(kwargs)


class _FakeBot:
    def __init__(self, config):
        self.config = config
        self.embed_logger = _CapturingLogger()
        self.user = type("U", (), {"id": BOT_USER_ID})()


def _fresh_cog(monkeypatch, *, admin_role_id=0, moderator_role_id=0):
    """
    A cog wired to fakes, with the DB counter replaced by an in-memory one.

    ``record_offense`` returns 1 whenever the pool is missing, which would hide
    every escalation bug — so it is stubbed with a real counter here.
    """
    bot = _FakeBot(_FakeConfig(admin_role_id, moderator_role_id))
    cog = HoneypotCog(bot)
    counters: dict[int, int] = {}

    async def _record(pool, *, guild_id, user_id, action):
        counters[user_id] = counters.get(user_id, 0) + 1
        return counters[user_id]

    monkeypatch.setattr(honeypot_cog.HoneypotQueries, "record_offense", _record)
    monkeypatch.setattr(honeypot_cog, "get_shame_reporter", lambda: None)
    cog.offense_counts = counters
    return cog, bot


def _burst(cog, member, guild, offsets, start=1_000_000.0):
    """Send one trap message per offset (seconds from ``start``), no real waiting."""
    messages = []

    async def _run():
        for offset in offsets:
            message = _FakeMessage(member, guild)
            messages.append(message)
            await cog._handle_trap_hit(message, member, now=start + offset)

    asyncio.run(_run())
    return messages


# --------------------------------------------------------------------------- #
# Escalation cooldown — through the cog
# --------------------------------------------------------------------------- #


def test_three_messages_within_seconds_never_reach_a_ban(monkeypatch):
    """
    The regression this whole thing is about: an accidental triple paste (or a
    client retrying a send) used to walk mute -> kick -> ban in under two
    seconds, before the victim had seen the timeout or the DM. A ban cannot be
    taken back, so the burst must stop at the first punishment.
    """
    cog, _bot = _fresh_cog(monkeypatch)
    guild = _FakeGuild()
    member = _FakeMember(uid=1)

    messages = _burst(cog, member, guild, [0.0, 0.4, 1.1])

    assert guild.bans == [], "a burst of three messages must never produce a ban"
    assert member.kicks == [], "a burst of three messages must never produce a kick"
    assert len(member.timeouts) == 1, "only the first message may punish"
    assert cog.offense_counts[1] == 1, "messages inside the cooldown must not count"
    assert all(m.deleted for m in messages), "every trap message is still deleted"


def test_messages_inside_the_cooldown_are_logged(monkeypatch):
    """Swallowing them silently would hide an active spam wave from the mods."""
    cog, bot = _fresh_cog(monkeypatch)
    _burst(cog, _FakeMember(uid=2), _FakeGuild(), [0.0, 0.5])

    titles = [c.get("title", "") for c in bot.embed_logger.calls]
    assert any("prodlev" in t.lower() for t in titles), titles


def test_spaced_out_messages_still_escalate_to_a_ban(monkeypatch):
    """
    The cooldown delays escalation, it does not remove it — a genuinely
    compromised account that keeps posting still ends up banned.
    """
    cog, _bot = _fresh_cog(monkeypatch)
    guild = _FakeGuild()
    member = _FakeMember(uid=3)
    gap = ESCALATION_COOLDOWN_SECONDS + 1

    _burst(cog, member, guild, [0.0, gap, 2 * gap])

    assert len(member.timeouts) == 1
    assert len(member.kicks) == 1
    assert [uid for uid, _reason in guild.bans] == [3]
    assert cog.offense_counts[3] == 3


def test_cooldown_is_per_user(monkeypatch):
    """One person tripping the trap must not shield the next one."""
    cog, _bot = _fresh_cog(monkeypatch)
    guild = _FakeGuild()
    first = _FakeMember(uid=11)
    second = _FakeMember(uid=12)

    _burst(cog, first, guild, [0.0])
    _burst(cog, second, guild, [0.2])

    assert cog.offense_counts == {11: 1, 12: 1}
    assert len(first.timeouts) == 1
    assert len(second.timeouts) == 1


def test_cooldown_stamps_are_pruned(monkeypatch):
    """Otherwise the dict grows for every trap hit the bot ever sees."""
    cog, _bot = _fresh_cog(monkeypatch)
    _burst(cog, _FakeMember(uid=21), _FakeGuild(), [0.0])
    assert cog._last_offense_at

    cog.prune_cooldowns(now=1_000_000.0 + ESCALATION_COOLDOWN_SECONDS + 1)
    assert cog._last_offense_at == {}


# --------------------------------------------------------------------------- #
# Immunity — the producer, not a hand-made set
# --------------------------------------------------------------------------- #


def test_moderator_by_permission_is_immune_without_a_configured_role_id(monkeypatch):
    """
    MODERATOR_ROLE_ID defaults to "0" and the producer drops zeros, so on the
    production .env the moderator role contributes nothing to the privileged
    set. Without the permission fallback a moderator posting in the trap gets
    muted like a compromised account.
    """
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=0)
    guild = _FakeGuild()
    moderator = _FakeMember(
        uid=42,
        role_ids=(777,),  # some unrelated staff role that nobody configured
        perms=_FakePerms(moderate_members=True, manage_messages=True, kick_members=True),
    )
    message = _FakeMessage(moderator, guild)

    asyncio.run(cog.on_message(message))

    assert cog.offense_counts == {}, "a moderator must not be counted as an offender"
    assert moderator.timeouts == []
    assert moderator.kicks == []
    assert guild.bans == []
    assert message.deleted is False


def test_privileged_role_ids_drop_the_unset_zero(monkeypatch):
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=0)
    assert cog._privileged_role_ids() == {10}


def test_privileged_role_ids_keep_a_configured_moderator_role(monkeypatch):
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=20)
    assert cog._privileged_role_ids() == {10, 20}


def test_member_with_the_configured_moderator_role_is_immune(monkeypatch):
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=20)
    member = _FakeMember(uid=5, role_ids=(20,))
    assert cog.member_is_immune(_FakeMessage(member, _FakeGuild()), member) is True


def test_ordinary_member_is_still_punishable(monkeypatch):
    """The trap has to keep working — immunity must not widen to everybody."""
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=20)
    member = _FakeMember(uid=6, role_ids=(99,))
    assert cog.member_is_immune(_FakeMessage(member, _FakeGuild()), member) is False


def test_ordinary_member_posting_in_the_trap_is_still_punished(monkeypatch):
    cog, _bot = _fresh_cog(monkeypatch, admin_role_id=10, moderator_role_id=20)
    guild = _FakeGuild()
    member = _FakeMember(uid=8, role_ids=(99,))
    message = _FakeMessage(member, guild)

    asyncio.run(cog.on_message(message))

    assert cog.offense_counts == {8: 1}
    assert len(member.timeouts) == 1
    assert message.deleted is True
