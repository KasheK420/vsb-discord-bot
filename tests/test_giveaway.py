"""
Tests for the giveaway feature (bot/cogs/giveaway_cog.py).

What is actually exercised here:

  * GiveawayJoinView.join — the 🎉 button: entering, leaving, the refusal on an
    already-ended giveaway and the live entrant counter on the embed,
  * GiveawayCog._finalize — draws winners, announces them, marks the giveaway
    ended, and handles the nobody-entered case,
  * GiveawayCog.end_now / reroll — the admin gate and the "reroll only after the
    giveaway ended" rule, plus the announcement the reroll posts.

What is NOT exercised here, deliberately:

  * GiveawayQueries — plain SQL against Postgres with no branching logic. It is
    replaced by the in-memory _FakeQueries below; these tests therefore prove
    the cog calls the right query with the right arguments and reacts correctly
    to what comes back, NOT that the SQL itself is right. That needs a database.
  * draw_winners — lives in bot/utils/utility_logic.py and is covered directly
    in tests/test_utility.py. Only the CSPRNG fairness smoke test is repeated
    here, because giveaway fairness is the reason that helper exists.
  * GiveawayCog.start — building the embed and reading back
    itx.original_response() is almost entirely discord.py plumbing; faking it
    would test the fake, not the cog.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_giveaway.py -v
"""

import asyncio
import os
import sys
from collections import Counter

import discord
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bot.cogs.giveaway_cog as gw_mod  # noqa: E402
from bot.cogs.giveaway_cog import MAX_WINNERS, GiveawayCog, GiveawayJoinView  # noqa: E402
from bot.utils.utility_logic import draw_winners  # noqa: E402

# --------------------------------------------------------------------------- #
# Draw fairness (the helper itself is covered in tests/test_utility.py)
# --------------------------------------------------------------------------- #


def test_max_winners_is_sane():
    assert 1 < MAX_WINNERS <= 100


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
# Fakes. The DB layer is in-memory; everything else mimics the small slice of
# discord.py the cog touches and records what the cog did.
# --------------------------------------------------------------------------- #


class _FakeQueries:
    """In-memory stand-in for GiveawayQueries (same call surface)."""

    def __init__(self):
        self.giveaways: dict[int, dict] = {}
        self.entries: dict[int, list[int]] = {}

    def add(self, message_id, *, channel_id=777, prize="Steam klíč", winners=1, ended=False):
        self.giveaways[message_id] = {
            "message_id": message_id,
            "channel_id": channel_id,
            "prize": prize,
            "winners": winners,
            "ended": ended,
        }
        self.entries.setdefault(message_id, [])
        return self.giveaways[message_id]

    async def get(self, _pool, message_id):
        gw = self.giveaways.get(message_id)
        return dict(gw) if gw else None

    async def toggle_entry(self, _pool, message_id, user_id):
        pool = self.entries.setdefault(message_id, [])
        if user_id in pool:
            pool.remove(user_id)
            return False
        pool.append(user_id)
        return True

    async def entry_count(self, _pool, message_id):
        return len(self.entries.get(message_id, []))

    async def entrants(self, _pool, message_id):
        return list(self.entries.get(message_id, []))

    async def mark_ended(self, _pool, message_id):
        self.giveaways[message_id]["ended"] = True

    async def due(self, _pool):
        return [dict(g) for g in self.giveaways.values() if not g["ended"]]


class _FakeMember(discord.Member):
    """A real discord.Member subclass so the cog's isinstance() gate passes."""

    def __init__(self, uid=1, manage_guild=True, role_ids=()):
        self._uid = uid
        self._perms = discord.Permissions(manage_guild=manage_guild)
        self._role_list = [discord.Object(id=r) for r in role_ids]

    @property
    def id(self):
        return self._uid

    @property
    def guild_permissions(self):
        return self._perms

    @property
    def roles(self):
        return self._role_list


class _FakeMessage:
    def __init__(self, message_id, embeds=None):
        self.id = message_id
        self.embeds = list(embeds or [])
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "embed" in kwargs and kwargs["embed"] is not None:
            self.embeds = [kwargs["embed"]]


class _FakeChannel:
    def __init__(self, channel_id=777, messages=None):
        self.id = channel_id
        self.sent = []
        self.messages = {m.id: m for m in (messages or [])}

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})
        return _FakeMessage(999)

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise KeyError(message_id)
        return self.messages[message_id]


class _FakeResponse:
    def __init__(self):
        self.messages = []
        self.deferred = False

    async def send_message(self, content=None, **kwargs):
        self.messages.append(content)

    async def defer(self, **kwargs):
        self.deferred = True


class _FakeFollowup:
    def __init__(self):
        self.messages = []

    async def send(self, content=None, **kwargs):
        self.messages.append(content)


class _FakeInteraction:
    def __init__(self, user=None, message=None, guild_id=42):
        self.user = user or _FakeMember()
        self.message = message
        self.guild_id = guild_id
        self.response = _FakeResponse()
        self.followup = _FakeFollowup()


class _FakeBot:
    def __init__(self, channel=None):
        self._channel = channel

    def get_channel(self, _cid):
        return self._channel

    async def fetch_channel(self, _cid):
        if self._channel is None:
            raise RuntimeError("no channel")
        return self._channel


def _make_cog(channel=None, admin_role_id=0):
    cog = GiveawayCog.__new__(GiveawayCog)
    cog.bot = _FakeBot(channel)
    cog.embed_logger = None
    cog.admin_role_id = admin_role_id
    cog._view = GiveawayJoinView()
    return cog


def _giveaway_embed(count=0):
    emb = discord.Embed(title="🎉 Giveaway", description="test")
    emb.add_field(name="Účastníků", value=str(count), inline=True)
    emb.add_field(name="🏅 Výherců", value="1", inline=True)
    return emb


@pytest.fixture
def queries(monkeypatch):
    """Swap the SQL layer for the in-memory fake (see module docstring)."""
    fake = _FakeQueries()
    monkeypatch.setattr(gw_mod, "GiveawayQueries", fake)
    monkeypatch.setattr(gw_mod, "database_service", type("DS", (), {"pool": None})())
    return fake


# --------------------------------------------------------------------------- #
# The 🎉 join button
# --------------------------------------------------------------------------- #

_join = GiveawayJoinView.__dict__["join"]  # the raw coroutine behind the button


def test_join_button_enters_then_leaves_the_same_user(queries):
    queries.add(500)
    view = GiveawayJoinView()
    msg = _FakeMessage(500, embeds=[_giveaway_embed(0)])
    user = _FakeMember(uid=1234)

    itx = _FakeInteraction(user=user, message=msg)
    asyncio.run(_join(view, itx, None))
    assert queries.entries[500] == [1234]
    assert "Jsi v giveaway" in itx.response.messages[0]

    # Clicking again leaves the giveaway (toggle, not a second entry).
    itx2 = _FakeInteraction(user=user, message=msg)
    asyncio.run(_join(view, itx2, None))
    assert queries.entries[500] == []
    assert "Opustil" in itx2.response.messages[0]


def test_join_button_refreshes_the_entrant_counter_on_the_embed(queries):
    queries.add(501)
    view = GiveawayJoinView()
    msg = _FakeMessage(501, embeds=[_giveaway_embed(0)])

    for uid in (11, 22, 33):
        asyncio.run(_join(view, _FakeInteraction(user=_FakeMember(uid=uid), message=msg), None))

    assert msg.edits, "the giveaway message must be edited with the new count"
    field = next(f for f in msg.embeds[0].fields if f.name == "Účastníků")
    assert field.value == "3"


def test_join_button_refuses_an_ended_giveaway(queries):
    queries.add(502, ended=True)
    view = GiveawayJoinView()
    itx = _FakeInteraction(message=_FakeMessage(502, embeds=[_giveaway_embed()]))

    asyncio.run(_join(view, itx, None))

    assert queries.entries[502] == [], "an ended giveaway must accept no entries"
    assert "už skončil" in itx.response.messages[0]


def test_join_button_refuses_an_unknown_message(queries):
    view = GiveawayJoinView()
    itx = _FakeInteraction(message=_FakeMessage(999_999, embeds=[]))

    asyncio.run(_join(view, itx, None))

    assert queries.entries == {}
    assert "už skončil" in itx.response.messages[0]


# --------------------------------------------------------------------------- #
# _finalize — the end of a giveaway
# --------------------------------------------------------------------------- #


def test_finalize_marks_ended_and_announces_the_drawn_winners(queries):
    gw = queries.add(600, channel_id=777, prize="Steam klíč", winners=2)
    queries.entries[600] = [1, 2, 3, 4, 5]
    orig = _FakeMessage(600, embeds=[_giveaway_embed(5)])
    channel = _FakeChannel(777, messages=[orig])
    cog = _make_cog(channel)

    asyncio.run(cog._finalize(gw))

    assert queries.giveaways[600]["ended"] is True
    assert len(channel.sent) == 1
    text = channel.sent[0]["content"]
    assert "Steam klíč" in text
    assert "Výherci" in text  # plural label for 2 winners
    mentioned = [uid for uid in (1, 2, 3, 4, 5) if f"<@{uid}>" in text]
    assert len(mentioned) == 2, f"expected exactly 2 winners, got {mentioned}"
    # Winners are only ever pinged as users — never @everyone/@here/roles.
    allowed = channel.sent[0]["allowed_mentions"]
    assert allowed.everyone is False and allowed.roles is False and allowed.users is True
    # The original message is repainted as finished.
    assert orig.edits and orig.edits[-1]["view"] is None
    assert "skončil" in orig.embeds[0].title


def test_finalize_with_no_entrants_says_so_and_pings_nobody(queries):
    gw = queries.add(601, channel_id=777, prize="Nic", winners=1)
    channel = _FakeChannel(777)
    cog = _make_cog(channel)

    asyncio.run(cog._finalize(gw))

    assert queries.giveaways[601]["ended"] is True
    text = channel.sent[0]["content"]
    assert "nikdo se nezúčastnil" in text
    assert "<@" not in text


def test_finalize_marks_ended_even_when_the_channel_is_gone(queries):
    """The giveaway must not stay 'due' forever just because announcing failed."""
    gw = queries.add(602, channel_id=777, winners=1)
    queries.entries[602] = [7]
    cog = _make_cog(channel=None)  # get_channel + fetch_channel both fail

    asyncio.run(cog._finalize(gw))

    assert queries.giveaways[602]["ended"] is True


# --------------------------------------------------------------------------- #
# /giveaway end  and  /giveaway reroll
# --------------------------------------------------------------------------- #

_end_now = GiveawayCog.end_now.callback
_reroll = GiveawayCog.reroll.callback


def test_end_now_finalizes_the_giveaway(queries):
    queries.add(700, channel_id=777, prize="Mousepad", winners=1)
    queries.entries[700] = [55]
    channel = _FakeChannel(777)
    cog = _make_cog(channel)
    itx = _FakeInteraction()

    asyncio.run(_end_now(cog, itx, "700"))

    assert queries.giveaways[700]["ended"] is True
    assert "<@55>" in channel.sent[0]["content"]
    assert "ukončen" in itx.followup.messages[0]


def test_end_now_is_refused_for_a_non_admin(queries):
    queries.add(701, winners=1)
    queries.entries[701] = [55]
    channel = _FakeChannel(777)
    cog = _make_cog(channel, admin_role_id=8888)
    itx = _FakeInteraction(user=_FakeMember(uid=2, manage_guild=False, role_ids=[1234]))

    asyncio.run(_end_now(cog, itx, "701"))

    assert queries.giveaways[701]["ended"] is False, "a non-admin must not end a giveaway"
    assert channel.sent == []
    assert "Jen pro adminy" in itx.response.messages[0]


def test_end_now_accepts_a_member_holding_the_admin_role(queries):
    queries.add(702, channel_id=777, winners=1)
    queries.entries[702] = [55]
    channel = _FakeChannel(777)
    cog = _make_cog(channel, admin_role_id=8888)
    itx = _FakeInteraction(user=_FakeMember(uid=2, manage_guild=False, role_ids=[8888]))

    asyncio.run(_end_now(cog, itx, "702"))

    assert queries.giveaways[702]["ended"] is True


def test_reroll_is_refused_while_the_giveaway_is_still_running(queries):
    queries.add(710, channel_id=777, winners=1)
    queries.entries[710] = [1, 2, 3]
    channel = _FakeChannel(777)
    cog = _make_cog(channel)
    itx = _FakeInteraction()

    asyncio.run(_reroll(cog, itx, "710", 1))

    assert channel.sent == [], "a running giveaway must not be rerolled"
    assert "až po skončení" in itx.response.messages[0]


def test_reroll_draws_from_the_current_entrants_and_announces(queries):
    queries.add(711, channel_id=777, prize="Kupón", winners=1, ended=True)
    queries.entries[711] = [101, 202, 303, 404, 505]
    channel = _FakeChannel(777)
    cog = _make_cog(channel)
    itx = _FakeInteraction()

    asyncio.run(_reroll(cog, itx, "711", 2))

    assert len(channel.sent) == 1
    text = channel.sent[0]["content"]
    assert "Reroll" in text and "Kupón" in text
    winners = [uid for uid in queries.entries[711] if f"<@{uid}>" in text]
    assert len(winners) == 2 and len(set(winners)) == 2
    assert "Reroll proveden" in itx.response.messages[0]


def test_reroll_of_a_giveaway_nobody_entered_announces_nothing(queries):
    queries.add(712, channel_id=777, winners=1, ended=True)
    channel = _FakeChannel(777)
    cog = _make_cog(channel)
    itx = _FakeInteraction()

    asyncio.run(_reroll(cog, itx, "712", 1))

    assert channel.sent == []
    assert "žádné účastníky" in itx.response.messages[0]


def test_reroll_rejects_an_absurd_winner_count(queries):
    queries.add(713, channel_id=777, winners=1, ended=True)
    queries.entries[713] = [1, 2, 3]
    channel = _FakeChannel(777)
    cog = _make_cog(channel)
    itx = _FakeInteraction()

    asyncio.run(_reroll(cog, itx, "713", MAX_WINNERS + 1))

    assert channel.sent == []
    assert str(MAX_WINNERS) in itx.response.messages[0]


def test_reroll_rejects_a_non_numeric_message_id(queries):
    cog = _make_cog(_FakeChannel(777))
    itx = _FakeInteraction()

    asyncio.run(_reroll(cog, itx, "nope", 1))

    assert "Neplatné ID" in itx.response.messages[0]


# --------------------------------------------------------------------------- #
# Discord-level staff gating. The /giveaway group is pure-staff (start/end/
# reroll); members participate via the persistent 🎉 button, not a subcommand,
# so gating the whole group behind Manage Server is correct.
# --------------------------------------------------------------------------- #


def test_giveaway_group_guild_only_and_manage_guild_gated():
    from discord import app_commands

    grp = GiveawayCog.group
    assert isinstance(grp, app_commands.Group)
    assert grp.guild_only is True
    assert grp.default_permissions == discord.Permissions(manage_guild=True)
