"""
Unit tests for the admin GIF pool feature.

Covers:
- looks_like_gif_url           — pure URL validation (tenor/giphy/discord/.gif vs junk)
- GifPoolQueries               — graceful ``pool is None`` on every method
- AICog._maybe_random_gif      — probability gate (roll under/over threshold),
                                 empty pool, pool=None, chance<=0, send + return True
- on_message random-gif branch — serious message/channel always skip the gif and
                                 go to a normal AI reply (no gif sent)

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_gifpool.py -v
"""

import os
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bot.cogs.ai as ai_mod  # noqa: E402
from bot.cogs.ai import AICog  # noqa: E402
from bot.cogs.gifpool_cog import looks_like_gif_url  # noqa: E402
from bot.database.queries.gifpool_queries import GifPoolQueries  # noqa: E402


# --------------------------------------------------------------------------- #
# looks_like_gif_url (pure)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        "https://tenor.com/view/funny-cat-gif-12345",
        "https://media.tenor.com/abc/x.gif",
        "https://giphy.com/gifs/something-123",
        "https://media.giphy.com/media/abc/giphy.gif",
        "https://cdn.discordapp.com/attachments/1/2/cat.gif",
        "https://media.discordapp.net/attachments/1/2/cat.gif?width=100",
        "http://example.com/animation.gif",
        "https://example.com/path/x.GIF?v=2",
    ],
)
def test_looks_like_gif_url_accepts(url):
    assert looks_like_gif_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        None,
        "not a url",
        "ftp://example.com/x.gif",          # wrong scheme
        "https://example.com/photo.png",    # not a gif, unknown host
        "javascript:alert(1)",
        "tenor.com/view/x",                 # no scheme/netloc
        "https://",                         # no netloc
    ],
)
def test_looks_like_gif_url_rejects(url):
    assert looks_like_gif_url(url) is False


# --------------------------------------------------------------------------- #
# GifPoolQueries graceful pool=None
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_queries_graceful_when_pool_none():
    assert await GifPoolQueries.ensure_schema(None) is None
    assert await GifPoolQueries.add(None, 1, "https://x/y.gif", 7) is None
    assert await GifPoolQueries.remove(None, gif_id=1) == 0
    assert await GifPoolQueries.remove(None, url="https://x/y.gif") == 0
    assert await GifPoolQueries.list(None, 1) == []
    assert await GifPoolQueries.random(None, 1) is None
    assert await GifPoolQueries.count(None, 1) == 0


@pytest.mark.asyncio
async def test_remove_without_id_or_url_is_noop():
    # Even with a (None) pool, passing neither id nor url must not crash.
    assert await GifPoolQueries.remove(None) == 0


# --------------------------------------------------------------------------- #
# AICog._maybe_random_gif — probability gate + pool handling
# --------------------------------------------------------------------------- #


class _FakeConfig:
    def __init__(self, **kw):
        self.guild_id = 999
        self.ai_reply_on_mention = True
        self.ai_personas_enabled = True
        self.ai_random_gif_chance = 0.05
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeBot:
    def __init__(self, config):
        self.config = config
        self.user = types.SimpleNamespace(id=4242, mention="<@4242>")
        self.embed_logger = None


class _FakeChannel:
    def __init__(self):
        self.id = 555
        self.mention = "#chan"
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class _FakeMessage:
    def __init__(self, guild_id=123, channel=None):
        self.guild = types.SimpleNamespace(id=guild_id)
        self.channel = channel or _FakeChannel()
        self.author = types.SimpleNamespace(id=7, bot=False)

    def to_reference(self, fail_if_not_exists=True):
        return ("ref", fail_if_not_exists)


@pytest.fixture
def cog():
    return AICog(_FakeBot(_FakeConfig()))


def _patch_random_pool(monkeypatch, *, roll, gif_url):
    """Force random.random()->roll and GifPoolQueries.random()->gif_url."""
    monkeypatch.setattr(ai_mod.random, "random", lambda: roll)

    async def fake_random(pool, guild_id):
        return gif_url

    monkeypatch.setattr(
        "bot.database.queries.gifpool_queries.GifPoolQueries.random", fake_random
    )


@pytest.mark.asyncio
async def test_maybe_random_gif_roll_under_threshold_sends(cog, monkeypatch):
    msg = _FakeMessage()
    # roll 0.01 < chance 0.05 → fires; pool returns a gif.
    _patch_random_pool(monkeypatch, roll=0.01, gif_url="https://t/x.gif")
    assert await cog._maybe_random_gif(msg) is True
    assert msg.channel.sent and msg.channel.sent[0]["content"] == "https://t/x.gif"


@pytest.mark.asyncio
async def test_maybe_random_gif_roll_over_threshold_skips(cog, monkeypatch):
    msg = _FakeMessage()
    # roll 0.50 >= chance 0.05 → does NOT fire (pool never consulted).
    _patch_random_pool(monkeypatch, roll=0.50, gif_url="https://t/x.gif")
    assert await cog._maybe_random_gif(msg) is False
    assert msg.channel.sent == []


@pytest.mark.asyncio
async def test_maybe_random_gif_empty_pool_falls_through(cog, monkeypatch):
    msg = _FakeMessage()
    # roll fires, but pool is empty → returns False (caller → AI reply).
    _patch_random_pool(monkeypatch, roll=0.0, gif_url=None)
    assert await cog._maybe_random_gif(msg) is False
    assert msg.channel.sent == []


@pytest.mark.asyncio
async def test_maybe_random_gif_chance_zero_never_fires(monkeypatch):
    cog = AICog(_FakeBot(_FakeConfig(ai_random_gif_chance=0.0)))
    msg = _FakeMessage()
    called = {"n": 0}

    async def fake_random(pool, guild_id):
        called["n"] += 1
        return "https://t/x.gif"

    monkeypatch.setattr(
        "bot.database.queries.gifpool_queries.GifPoolQueries.random", fake_random
    )
    monkeypatch.setattr(ai_mod.random, "random", lambda: 0.0)
    assert await cog._maybe_random_gif(msg) is False
    assert called["n"] == 0  # short-circuited before any pool query


@pytest.mark.asyncio
async def test_maybe_random_gif_default_chance_when_config_missing(monkeypatch):
    # Config object without the attr → getattr default 0.05 is used.
    cfg = _FakeConfig()
    del cfg.ai_random_gif_chance
    cog = AICog(_FakeBot(cfg))
    msg = _FakeMessage()
    _patch_random_pool(monkeypatch, roll=0.0, gif_url="https://t/x.gif")
    assert await cog._maybe_random_gif(msg) is True


# --------------------------------------------------------------------------- #
# on_message: serious messages / channels skip the gif branch entirely
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_serious_message_never_sends_random_gif(cog, monkeypatch):
    """A serious (technical) message must go straight to the AI reply path —
    the random-gif easter egg must not fire even on a guaranteed roll."""
    # If _maybe_random_gif were called it would send; assert it is NOT.
    fired = {"gif": False}

    async def boom(message):
        fired["gif"] = True
        return True

    monkeypatch.setattr(cog, "_maybe_random_gif", boom)

    # Make generate_chat_reply observable & cheap (this proves we reached the AI path).
    ai_called = {"n": 0}

    class _FakeAI:
        user_limits = {"per_hour": 1, "per_day": 1, "per_week": 1}

        def check_and_count_user(self, uid):
            return True, {"hour": 0, "day": 0, "week": 0}

        def rollback_user_count(self, uid):
            pass

        def match_topic_persona(self, text):
            return None

        async def generate_chat_reply(self, **kwargs):
            ai_called["n"] += 1
            return "odpoved"

    monkeypatch.setattr(ai_mod, "get_ai_service", lambda: _FakeAI())

    # Build a serious message that mentions the bot.
    channel = _FakeChannel()

    class _HistChannel(_FakeChannel):
        def typing(self):
            class _Cm:
                async def __aenter__(self_):
                    return None

                async def __aexit__(self_, *a):
                    return False

            return _Cm()

        def history(self, **kwargs):
            async def _agen():
                if False:
                    yield None

            return _agen()

    channel = _HistChannel()
    msg = _FakeMessage(channel=channel)
    msg.content = "@bot mám tady python traceback exception, pomoz"
    msg.mentions = [cog.bot.user]
    msg.reference = None
    # to_reference already provided by _FakeMessage

    await cog.on_message(msg)

    assert fired["gif"] is False  # serious → gif branch skipped
    assert ai_called["n"] == 1    # normal AI reply produced
