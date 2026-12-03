"""
Unit tests for EmbedLogger v2 (bot/services/logging_service.py).

Covers the *pure* logic (no Discord / DB / network):

  * infer_category   — service-string -> LogCategory mapping (backwards-compat
                       routing for log_custom),
  * compute_dedup_key — stable key from (category, title, fields) or explicit
                       dedup_key, with per-category isolation,
  * _DedupCache      — TTL duplicate suppression with an injectable clock,
  * _CounterStore    — in-memory aggregation counters (bump/snapshot/reset),
  * _env_flag        — LOG_USE_THREADS / flag parsing.

Plus light async integration tests that drive EmbedLogger against fake
channel/thread objects (no real Discord) to verify:

  * per-category threads are created in setup() and events route into them,
  * dedup suppresses repeated events,
  * update_status edits a single message per key (and re-posts if deleted),
  * bump + flush_summary aggregate and reset counters,
  * log_custom routes through the inferred category's thread,
  * graceful fallback to the main channel when threads are unavailable.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_logging.py -v
"""

import asyncio
import logging
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.incident_service import IncidentTracker
from bot.services.logging_service import (
    DEFAULT_DEDUP_TTL,
    EmbedLogger,
    LogCategory,
    LogLevel,
    _CounterStore,
    _DedupCache,
    _env_flag,
    compute_dedup_key,
    infer_category,
)

# --------------------------------------------------------------------------- #
# infer_category — service -> LogCategory mapping
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "service,expected",
    [
        ("AI", LogCategory.AI),
        ("AI Service", LogCategory.AI),
        ("AI Chat", LogCategory.AI),
        ("ai usage", LogCategory.AI),
        ("AI Moderation", LogCategory.MODERATION),
        ("Smart Moderation", LogCategory.MODERATION),
        ("Moderation", LogCategory.MODERATION),
        ("Bot Startup", LogCategory.STARTUP),
        ("Onboarding", LogCategory.STARTUP),
        ("Config Validator", LogCategory.STARTUP),
        ("Bot Status", LogCategory.STARTUP),
        ("Auth", LogCategory.AUTH),
        ("Auth Service", LogCategory.AUTH),
        ("Verification", LogCategory.AUTH),
        ("Economy", LogCategory.ECONOMY),
        ("Shop", LogCategory.ECONOMY),
        ("Casino", LogCategory.ECONOMY),
        ("Web Server", LogCategory.SECURITY),
        ("Member", LogCategory.MEMBER),
        ("Member Events", LogCategory.MEMBER),
        ("Totally Unknown Service", LogCategory.SYSTEM),
        ("Logging System", LogCategory.SYSTEM),
        ("", LogCategory.SYSTEM),
        (None, LogCategory.SYSTEM),
    ],
)
def test_infer_category(service, expected):
    assert infer_category(service) is expected


def test_infer_category_case_insensitive():
    assert infer_category("ECONOMY") is LogCategory.ECONOMY
    assert infer_category("aI mOdErAtIoN") is LogCategory.MODERATION


# --------------------------------------------------------------------------- #
# compute_dedup_key
# --------------------------------------------------------------------------- #


def test_dedup_key_explicit_is_prefixed_by_category():
    k = compute_dedup_key(LogCategory.AI, "title", None, dedup_key="my-key")
    assert k == "AI:my-key"


def test_dedup_key_same_inputs_are_equal():
    a = compute_dedup_key(LogCategory.AI, "Hello", {"a": 1, "b": 2})
    b = compute_dedup_key(LogCategory.AI, "Hello", {"b": 2, "a": 1})  # order-insensitive
    assert a == b


def test_dedup_key_differs_on_title():
    a = compute_dedup_key(LogCategory.AI, "Hello", None)
    b = compute_dedup_key(LogCategory.AI, "World", None)
    assert a != b


def test_dedup_key_differs_on_category():
    a = compute_dedup_key(LogCategory.AI, "Hello", None)
    b = compute_dedup_key(LogCategory.SYSTEM, "Hello", None)
    assert a != b


def test_dedup_key_differs_on_fields():
    a = compute_dedup_key(LogCategory.AI, "Hello", {"x": 1})
    b = compute_dedup_key(LogCategory.AI, "Hello", {"x": 2})
    assert a != b


def test_dedup_key_list_and_dict_fields_equivalent():
    a = compute_dedup_key(LogCategory.AI, "Hello", {"x": "1", "y": "2"})
    b = compute_dedup_key(LogCategory.AI, "Hello", [("x", "1"), ("y", "2")])
    assert a == b


# --------------------------------------------------------------------------- #
# _DedupCache
# --------------------------------------------------------------------------- #


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def test_dedup_cache_first_is_not_duplicate():
    clock = _Clock(0.0)
    cache = _DedupCache(ttl=30.0, time_func=clock)
    assert cache.is_duplicate("k") is False


def test_dedup_cache_within_ttl_is_duplicate():
    clock = _Clock(0.0)
    cache = _DedupCache(ttl=30.0, time_func=clock)
    assert cache.is_duplicate("k") is False
    clock.t = 29.9
    assert cache.is_duplicate("k") is True


def test_dedup_cache_after_ttl_is_not_duplicate():
    clock = _Clock(0.0)
    cache = _DedupCache(ttl=30.0, time_func=clock)
    assert cache.is_duplicate("k") is False
    clock.t = 30.0
    assert cache.is_duplicate("k") is False  # window expired exactly at ttl


def test_dedup_cache_distinct_keys_independent():
    clock = _Clock(0.0)
    cache = _DedupCache(ttl=30.0, time_func=clock)
    assert cache.is_duplicate("a") is False
    assert cache.is_duplicate("b") is False
    assert cache.is_duplicate("a") is True


def test_dedup_cache_prunes_expired_entries():
    clock = _Clock(0.0)
    cache = _DedupCache(ttl=10.0, time_func=clock)
    cache.is_duplicate("old")
    clock.t = 100.0
    cache.is_duplicate("new")
    assert "old" not in cache._seen
    assert "new" in cache._seen


# --------------------------------------------------------------------------- #
# _CounterStore
# --------------------------------------------------------------------------- #


def test_counter_bump_accumulates():
    store = _CounterStore()
    assert store.bump(LogCategory.AI, "requests") == 1
    assert store.bump(LogCategory.AI, "requests") == 2
    assert store.bump(LogCategory.AI, "requests", 5) == 7


def test_counter_categories_independent():
    store = _CounterStore()
    store.bump(LogCategory.AI, "x", 3)
    store.bump(LogCategory.ECONOMY, "x", 1)
    assert store.snapshot(LogCategory.AI) == {"x": 3}
    assert store.snapshot(LogCategory.ECONOMY) == {"x": 1}


def test_counter_reset_returns_and_zeros():
    store = _CounterStore()
    store.bump(LogCategory.AI, "tokens", 100)
    store.bump(LogCategory.AI, "requests", 4)
    snap = store.reset(LogCategory.AI)
    assert snap == {"tokens": 100, "requests": 4}
    assert store.is_empty(LogCategory.AI) is True
    assert store.snapshot(LogCategory.AI) == {}


def test_counter_is_empty_default():
    store = _CounterStore()
    assert store.is_empty(LogCategory.SYSTEM) is True
    store.bump(LogCategory.SYSTEM, "m")
    assert store.is_empty(LogCategory.SYSTEM) is False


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
    monkeypatch.setenv("LOG_TEST_FLAG", raw)
    assert _env_flag("LOG_TEST_FLAG") is expected


def test_env_flag_default(monkeypatch):
    monkeypatch.delenv("LOG_TEST_FLAG", raising=False)
    assert _env_flag("LOG_TEST_FLAG", default=True) is True
    assert _env_flag("LOG_TEST_FLAG", default=False) is False


# --------------------------------------------------------------------------- #
# Async integration with fakes (no real Discord)
# --------------------------------------------------------------------------- #

import discord


class FakeMessage:
    _counter = 0

    def __init__(self, channel, embed):
        FakeMessage._counter += 1
        self.id = FakeMessage._counter
        self.channel = channel
        self.embed = embed
        self.edits = 0
        self.deleted = False

    async def edit(self, embed=None):
        if self.deleted:
            raise discord.NotFound(_FakeResp(404), "gone")
        self.embed = embed
        self.edits += 1

    async def delete(self):
        self.deleted = True


class _FakeResp:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


class FakeThread:
    """Minimal stand-in for discord.Thread."""

    _id_counter = 10_000

    def __init__(self, name):
        FakeThread._id_counter += 1
        self.id = FakeThread._id_counter
        self.name = name
        self.sent = []
        self._by_id = {}

    async def send(self, embed=None):
        msg = FakeMessage(self, embed)
        self.sent.append(msg)
        self._by_id[msg.id] = msg
        return msg

    async def fetch_message(self, message_id):
        msg = self._by_id.get(message_id)
        if msg is None or msg.deleted:
            raise discord.NotFound(_FakeResp(404), "gone")
        return msg


class FakeTextChannel:
    """Minimal stand-in for discord.TextChannel."""

    def __init__(self):
        self.threads = []
        self.sent = []
        self._by_id = {}
        self.created_thread_names = []

    async def send(self, embed=None):
        msg = FakeMessage(self, embed)
        self.sent.append(msg)
        self._by_id[msg.id] = msg
        return msg

    async def fetch_message(self, message_id):
        msg = self._by_id.get(message_id)
        if msg is None or msg.deleted:
            raise discord.NotFound(_FakeResp(404), "gone")
        return msg

    async def create_thread(self, name, type=None, auto_archive_duration=None):
        th = FakeThread(name)
        self.threads.append(th)
        self.created_thread_names.append(name)
        return th

    def archived_threads(self, limit=100):
        async def _gen():
            return
            yield  # pragma: no cover

        return _gen()


def _make_logger(channel, use_threads=True, monkeypatch=None):
    """Build an EmbedLogger wired to a fake channel, bypassing setup()."""
    if monkeypatch is not None:
        monkeypatch.setenv("LOG_USE_THREADS", "true" if use_threads else "false")
        monkeypatch.setenv("LOG_FLUSH_INTERVAL", "0")  # disable flush loop
    el = EmbedLogger.__new__(EmbedLogger)
    # Manually init enough state (avoid touching real discord client).
    el.bot = object()
    el.admin_channel_id = 123
    el.admin_channel = channel
    el.pending_embeds = {}
    el._setup_done = True
    el._setup_attempted = True
    el._retry_task = None
    from datetime import UTC as _dt_utc
    from datetime import datetime as _dt

    el.stats = {
        "logs_sent": 0,
        "logs_failed": 0,
        "logs_by_level": {lvl.name: 0 for lvl in LogLevel},
        "logs_by_service": {},
        "start_time": _dt.now(_dt_utc).replace(tzinfo=None),
    }
    el.rate_limit = {"messages": [], "max_per_minute": 30, "similar_message_cache": {}}
    el.use_threads = use_threads
    el._threads = {}
    el._persisted_thread_ids = {}
    el._thread_locks = {}
    el._forbidden_warned = False
    el._dedup = _DedupCache(ttl=DEFAULT_DEDUP_TTL)
    el._status_messages = {}
    el._counters = _CounterStore()
    el._flush_task = None
    el._flush_interval = 0.0
    el._flush_jobs = []
    # These tests examine ROUTING (threads, dedup), not the filtering policy.
    # With the default `essential` profile, informational entries would never
    # reach Discord and the tests would measure something other than intended.
    # The policy has its own tests below.
    el.log_profile = "full"
    el._incidents = IncidentTracker(threshold=10**6)
    return el


def test_ensure_threads_does_not_create_eagerly():
    """LAZY: setup()/_ensure_threads must NOT create any thread up front.

    Threads are created on the first log of each category instead, so the 9
    create_thread calls are spread out over time (no 429 burst at startup).
    """
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    # Nothing created during setup.
    assert chan.created_thread_names == []
    assert el._threads == {}


def test_lazy_create_on_first_log_only():
    """A category thread is created exactly once, on the first log for it."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())

    # First AI log creates exactly one (AI) thread.
    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    ai_name = EmbedLogger._thread_name(LogCategory.AI)
    assert chan.created_thread_names == [ai_name]

    # Second AI log reuses the same thread (no new create).
    asyncio.run(el.log_event(LogCategory.AI, "Req2", "desc2"))
    assert chan.created_thread_names == [ai_name]

    # A different category lazily creates its own thread.
    asyncio.run(el.log_event(LogCategory.ECONOMY, "Buy", "desc"))
    assert set(chan.created_thread_names) == {
        ai_name,
        EmbedLogger._thread_name(LogCategory.ECONOMY),
    }


def test_log_event_routes_into_category_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    ai_thread = el._threads[LogCategory.AI]
    assert len(ai_thread.sent) == 1
    # Main channel got nothing.
    assert len(chan.sent) == 0


def test_log_event_dedup_suppresses_repeat():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_event(LogCategory.AI, "Same", "d", dedup_key="x"))
    asyncio.run(el.log_event(LogCategory.AI, "Same", "d", dedup_key="x"))
    ai_thread = el._threads[LogCategory.AI]
    assert len(ai_thread.sent) == 1  # second was deduped


def test_log_event_fallback_to_main_when_threads_disabled():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=False)
    asyncio.run(el._ensure_threads())  # no-op when disabled
    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    assert el._threads == {}
    assert len(chan.sent) == 1  # landed on main channel


def test_update_status_edits_single_message():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.update_status("k1", LogCategory.STARTUP, "Boot", "starting"))
    asyncio.run(el.update_status("k1", LogCategory.STARTUP, "Boot", "ready"))
    thread = el._threads[LogCategory.STARTUP]
    assert len(thread.sent) == 1  # only one message ever posted
    assert thread.sent[0].edits == 1  # it was edited once
    assert thread.sent[0].embed.description == "ready"


def test_update_status_reposts_if_deleted():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.update_status("k1", LogCategory.STARTUP, "Boot", "first"))
    thread = el._threads[LogCategory.STARTUP]
    # Simulate the message being deleted out from under us.
    asyncio.run(thread.sent[0].delete())
    asyncio.run(el.update_status("k1", LogCategory.STARTUP, "Boot", "second"))
    # A new message was posted.
    assert len(thread.sent) == 2
    assert thread.sent[1].embed.description == "second"


def test_bump_and_flush_summary_aggregates_and_resets():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    el.bump(LogCategory.AI, "requests", 3)
    el.bump(LogCategory.AI, "tokens", 1500)
    msg = asyncio.run(el.flush_summary(LogCategory.AI, "ai-daily", "AI Daily"))
    assert msg is not None
    # Counters reset.
    assert el._counters.is_empty(LogCategory.AI) is True
    # Second flush with nothing to report is a no-op.
    msg2 = asyncio.run(el.flush_summary(LogCategory.AI, "ai-daily", "AI Daily"))
    assert msg2 is None
    # Summary went to the AI thread and used the field counters.
    thread = el._threads[LogCategory.AI]
    field_names = {f.name for f in thread.sent[0].embed.fields}
    assert {"requests", "tokens"} <= field_names


def test_log_custom_routes_via_inferred_category():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_custom("Economy", "Purchase", "user bought item"))
    eco_thread = el._threads[LogCategory.ECONOMY]
    assert len(eco_thread.sent) == 1
    # Stats still tracked under the original service name (backwards compat).
    assert el.stats["logs_by_service"]["Economy"] == 1


def test_log_system_event_routes_to_system_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_system_event("Tick", "system tick"))
    sys_thread = el._threads[LogCategory.SYSTEM]
    assert len(sys_thread.sent) == 1


def test_log_error_routes_to_error_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_error("AuthService", ValueError("boom"), context="ctx"))
    err_thread = el._threads[LogCategory.ERROR]
    assert len(err_thread.sent) == 1


# --------------------------------------------------------------------------- #
# v2 consolidation: specialised log_* methods must route into category threads
# (regression: they used the legacy _safe_send -> MAIN channel).
# --------------------------------------------------------------------------- #


def test_log_moderation_action_routes_to_moderation_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_moderation_action("1", "ban", "2", reason="spam"))
    assert len(chan.sent) == 0  # NOT the main channel
    assert len(el._threads[LogCategory.MODERATION].sent) == 1


def test_log_security_event_routes_to_security_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_security_event("intrusion", "suspicious login", severity="high"))
    assert len(chan.sent) == 0
    assert len(el._threads[LogCategory.SECURITY].sent) == 1


def test_log_auth_success_routes_to_auth_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(
        el.log_auth_success("42", {"uid": "abc", "mail": "x@vsb.cz", "givenName": "A", "sn": "B"})
    )
    assert len(chan.sent) == 0
    assert len(el._threads[LogCategory.AUTH].sent) == 1


def test_log_command_routes_to_thread_not_main():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_command(42, "ping"))
    assert len(chan.sent) == 0
    assert LogCategory.COMMAND in el._threads
    assert len(el._threads[LogCategory.COMMAND].sent) == 1


def test_log_database_operation_routes_to_database_thread():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_database_operation("INSERT", "users", affected_rows=1))
    assert len(chan.sent) == 0
    assert LogCategory.DATABASE in el._threads
    assert len(el._threads[LogCategory.DATABASE].sent) == 1


def test_reuse_existing_thread_by_name_instead_of_creating():
    """A persisted-id miss must re-bind to an existing same-named thread (created
    by a previous run) instead of spawning a duplicate and abandoning the old."""
    chan = FakeTextChannel()
    existing = FakeThread(EmbedLogger._thread_name(LogCategory.AI))
    chan.threads.append(existing)
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    assert chan.created_thread_names == []  # no new thread created
    assert el._threads[LogCategory.AI] is existing  # re-bound to the old one
    assert len(existing.sent) == 1


def test_startup_cascade_collapses_into_single_status_embed():
    """
    The startup cascade (services -> cogs -> commands -> onboarding -> ready)
    must collapse into ONE self-updating embed under a single status key,
    accumulating fields phase by phase instead of posting many embeds.
    """
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())

    phases = [
        ("Post-login init", {"Bot User": "vsb#0001"}),
        ("Core services ready", {"Database": "✅"}),
        ("Cogs loaded", {"Cogs Loaded": "14"}),
        ("Commands synced", {"Commands Synced": "20"}),
        ("Bot ready 🟢", {"Guilds": "1"}),
    ]
    for phase, fields in phases:
        asyncio.run(
            el.update_status(
                key="bot_startup",
                category=LogCategory.STARTUP,
                title="🚀 Bot Startup",
                description=f"Phase: {phase}",
                fields=fields,
            )
        )

    thread = el._threads[LogCategory.STARTUP]
    # Exactly one embed ever posted for the whole cascade.
    assert len(thread.sent) == 1
    # Edited once per phase after the initial post.
    assert thread.sent[0].edits == len(phases) - 1
    # Final phase reflected.
    assert "Bot ready" in thread.sent[0].embed.description


# --------------------------------------------------------------------------- #
# Lazy creation + persistence + Forbidden diagnostics + reuse-by-id
# --------------------------------------------------------------------------- #


class FakeForbiddenResp(_FakeResp):
    def __init__(self):
        super().__init__(403)


class ForbiddenTextChannel(FakeTextChannel):
    """A TextChannel whose create_thread always raises discord.Forbidden."""

    async def create_thread(self, name, type=None, auto_archive_duration=None):
        raise discord.Forbidden(FakeForbiddenResp(), "missing Create Public Threads")


class FakePool:
    """In-memory stand-in for an asyncpg pool backing log_threads_queries.

    log_threads_queries acquires a connection and runs SQL; rather than parse
    SQL we shortcut by having EmbedLogger talk to a tiny in-memory store via a
    monkeypatched LogThreadsQueries. So this pool only needs to be non-None.
    """


class FakeBot:
    """Minimal bot exposing get_channel/fetch_channel for reuse-by-id."""

    def __init__(self, channels=None):
        self._channels = dict(channels or {})

    def get_channel(self, cid):
        return self._channels.get(cid)

    async def fetch_channel(self, cid):
        ch = self._channels.get(cid)
        if ch is None:
            raise discord.NotFound(_FakeResp(404), "gone")
        return ch


class _MemLogThreadsQueries:
    """Drop-in replacement for LogThreadsQueries backed by a dict."""

    store: dict[str, dict[str, int]] = {}

    @classmethod
    async def ensure_schema(cls, pool):
        return None

    @classmethod
    async def get_all(cls, pool):
        if pool is None:
            return {}
        return {k: dict(v) for k, v in cls.store.items()}

    @classmethod
    async def upsert(cls, pool, *, category, thread_id, channel_id):
        if pool is None:
            return
        cls.store[category] = {
            "thread_id": int(thread_id),
            "channel_id": int(channel_id),
        }

    @classmethod
    async def delete(cls, pool, category):
        if pool is None:
            return
        cls.store.pop(category, None)


def _patch_persistence(monkeypatch, pool):
    """Wire EmbedLogger persistence to an in-memory store + given pool."""
    _MemLogThreadsQueries.store = {}
    import bot.database.queries.log_threads_queries as ltq

    monkeypatch.setattr(ltq, "LogThreadsQueries", _MemLogThreadsQueries)
    monkeypatch.setattr(EmbedLogger, "_get_pool", staticmethod(lambda: pool))
    return _MemLogThreadsQueries


def test_forbidden_create_thread_warns_and_falls_back_to_main(caplog):
    chan = ForbiddenTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())
    with caplog.at_level("WARNING"):
        asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    # No thread cached; the event landed on the main channel.
    assert el._threads == {}
    assert len(chan.sent) == 1
    # A WARNING about the missing permission was emitted exactly once-ish.
    assert el._forbidden_warned is True
    assert any(
        "Create Public Threads" in r.getMessage() and r.levelname == "WARNING"
        for r in caplog.records
    )


def test_lazy_create_persists_thread_id(monkeypatch):
    pool = FakePool()
    mem = _patch_persistence(monkeypatch, pool)
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    asyncio.run(el._ensure_threads())  # loads (empty) persisted ids

    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    # The created thread id was persisted under the category name.
    ai_thread = el._threads[LogCategory.AI]
    assert mem.store["AI"]["thread_id"] == ai_thread.id
    assert mem.store["AI"]["channel_id"] == el.admin_channel_id


def test_reuse_persisted_thread_id_without_recreating(monkeypatch):
    pool = FakePool()
    mem = _patch_persistence(monkeypatch, pool)

    # Pre-seed the store as if a previous run created the AI thread.
    existing_thread = FakeThread(EmbedLogger._thread_name(LogCategory.AI))
    mem.store["AI"] = {
        "thread_id": existing_thread.id,
        "channel_id": 123,
    }

    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    # Bot can resolve the persisted thread id back to the live thread.
    el.bot = FakeBot({existing_thread.id: existing_thread})
    asyncio.run(el._ensure_threads())  # loads persisted ids from store
    assert el._persisted_thread_ids["AI"] == existing_thread.id

    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    # Reused the existing thread — NO new thread was created.
    assert chan.created_thread_names == []
    assert el._threads[LogCategory.AI] is existing_thread
    assert len(existing_thread.sent) == 1


# --------------------------------------------------------------------------- #
# Bugfix regressions: eviction by id, fallback rate-limit, cache prune,
# log_event delegation, unarchive keeps 7d, owner-preferred re-bind,
# concurrency-safe persisted load, auth pending-embed repost.
# --------------------------------------------------------------------------- #


class DeadThread:
    """A thread whose send always fails (deleted/archived on Discord's side)."""

    def __init__(self, id):
        self.id = id

    async def send(self, embed=None):
        raise discord.HTTPException(_FakeResp(404), "unknown channel")


def test_dead_thread_evicted_by_id_not_identity():
    """Eviction must compare thread IDs — the failing target may be a different
    object than the cached one (fetch vs cache) and `is` would never match."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    el._threads[LogCategory.AI] = DeadThread(555)  # cached reference
    target = DeadThread(555)  # same id, different object
    embed = discord.Embed(title="t", description="d")
    msg = asyncio.run(el._safe_send_to(target, embed))
    assert LogCategory.AI not in el._threads  # evicted by id
    assert msg is not None  # fell back to main channel
    assert len(chan.sent) == 1


def test_fallback_to_root_is_rate_limited_for_identical_embeds():
    """A dead thread must not turn repeated identical logs into a burst on the
    root channel — the fallback path applies the similar-message rate limit."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    dead = DeadThread(777)
    embed = discord.Embed(title="same", description="same")
    asyncio.run(el._safe_send_to(dead, embed))
    asyncio.run(el._safe_send_to(dead, embed))
    assert len(chan.sent) == 1  # second identical fallback was suppressed


def test_similar_message_cache_pruned():
    """similar_message_cache must not grow without bound."""
    from datetime import UTC, datetime, timedelta

    el = _make_logger(FakeTextChannel())
    el.rate_limit["similar_message_cache"]["stale"] = datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(seconds=120)
    el._should_rate_limit("fresh")
    assert "stale" not in el.rate_limit["similar_message_cache"]
    assert "fresh" in el.rate_limit["similar_message_cache"]


def test_log_event_delegates_to_route():
    """log_event must go through _route (consistent dedup + routing)."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    calls = {}

    # `**kwargs` on purpose: `_route` gained the `level` and `vzdy` parameters
    # when the gate moved into it, and a narrow stub would fail because the method
    # under test passed an extra argument, which is unrelated to what the test checks.
    async def fake_route(
        category, embed, *, dedup_title="", dedup_fields=None, dedup_key=None, dedup=True, **kwargs
    ):
        calls["category"] = category
        calls["dedup_title"] = dedup_title
        calls["dedup_key"] = dedup_key
        calls["dedup"] = dedup
        calls["level"] = kwargs.get("level")
        return None

    el._route = fake_route
    asyncio.run(el.log_event(LogCategory.ECONOMY, "Buy", "desc", dedup_key="k"))
    assert calls["category"] is LogCategory.ECONOMY
    assert calls["dedup_title"] == "Buy"
    assert calls["dedup_key"] == "k"
    assert calls["dedup"] is True


class ArchivedFakeThread(FakeThread):
    def __init__(self, name):
        super().__init__(name)
        self.archived = True
        self.locked = False
        self.edit_kwargs = None

    async def edit(self, **kwargs):
        self.edit_kwargs = kwargs
        self.archived = False
        return self


def test_reactivate_thread_keeps_7day_auto_archive():
    """Unarchiving must re-apply auto_archive_duration=10080, otherwise Discord
    resets the timer to the guild default and the thread re-archives hourly."""
    el = _make_logger(FakeTextChannel())
    th = ArchivedFakeThread("x")
    out = asyncio.run(el._reactivate_thread(th))
    assert out is th
    assert th.edit_kwargs == {"archived": False, "auto_archive_duration": 10080}


def test_find_thread_by_name_prefers_bot_owned():
    """When several threads share the name, the bot's own thread wins (don't
    bind to a manually-created look-alike)."""
    chan = FakeTextChannel()
    name = EmbedLogger._thread_name(LogCategory.AI)
    foreign = FakeThread(name)
    foreign.owner_id = 111
    own = FakeThread(name)
    own.owner_id = 999
    chan.threads = [foreign, own]

    el = _make_logger(chan)
    el.bot = type("B", (), {"user": type("U", (), {"id": 999})()})()
    found = asyncio.run(el._find_thread_by_name(chan, name))
    assert found is own


def test_ensure_persisted_loaded_single_db_load(monkeypatch):
    """Concurrent early logs must result in exactly ONE DB load."""
    pool = FakePool()
    _patch_persistence(monkeypatch, pool)
    calls = {"n": 0}

    async def slow_get_all(pool):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return {}

    monkeypatch.setattr(_MemLogThreadsQueries, "get_all", staticmethod(slow_get_all))

    el = _make_logger(FakeTextChannel())

    async def main():
        await asyncio.gather(*(el._ensure_persisted_loaded() for _ in range(5)))

    asyncio.run(main())
    assert calls["n"] == 1
    assert el._persisted_loaded is True


def test_auth_finalize_reposts_when_pending_message_in_wrong_channel():
    """A pending auth embed that landed in the ROOT channel (before the AUTH
    thread existed) must be reposted into the thread, not edited in place."""
    chan = FakeTextChannel()
    chan.id = 123
    el = _make_logger(chan, use_threads=True)
    auth_thread = FakeThread(EmbedLogger._thread_name(LogCategory.AUTH))
    el._threads[LogCategory.AUTH] = auth_thread

    pending = asyncio.run(chan.send(embed=discord.Embed(title="pending")))
    el.pending_embeds["42"] = pending

    asyncio.run(el.log_auth_success("42", {"uid": "abc"}))
    assert pending.deleted is True  # old root message removed
    assert len(auth_thread.sent) == 1  # final embed in the AUTH thread
    assert "42" not in el.pending_embeds


def test_auth_finalize_edits_in_place_when_same_channel():
    """When the pending message already lives in the AUTH target, edit it."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    auth_thread = FakeThread(EmbedLogger._thread_name(LogCategory.AUTH))
    el._threads[LogCategory.AUTH] = auth_thread

    pending = asyncio.run(auth_thread.send(embed=discord.Embed(title="pending")))
    el.pending_embeds["7"] = pending

    asyncio.run(el.log_auth_failure("7", "bad credentials"))
    assert pending.deleted is False
    assert pending.edits == 1
    assert len(auth_thread.sent) == 1  # no extra message posted
    assert "7" not in el.pending_embeds


def test_stale_persisted_thread_id_recreated_once(monkeypatch):
    pool = FakePool()
    mem = _patch_persistence(monkeypatch, pool)

    # Persisted id points at a thread the bot can no longer resolve (deleted).
    mem.store["AI"] = {"thread_id": 999999, "channel_id": 123}

    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=True)
    el.bot = FakeBot({})  # get_channel/fetch_channel return nothing
    asyncio.run(el._ensure_threads())

    asyncio.run(el.log_event(LogCategory.AI, "Req", "desc"))
    # Stale id dropped, a fresh thread created exactly once and re-persisted.
    ai_name = EmbedLogger._thread_name(LogCategory.AI)
    assert chan.created_thread_names == [ai_name]
    assert mem.store["AI"]["thread_id"] == el._threads[LogCategory.AI].id
    assert mem.store["AI"]["thread_id"] != 999999


# --------------------------------------------------------------------------- #
# Gate at the bottleneck
#
# Until 2026-08-04 `discord_log_policy` was applied in only two of eighteen
# entry points; the others called `_route` directly and bypassed the
# DISCORD_LOG_PROFILE setting. The worst was ServerLogCog, which reaches into
# `_route` from outside as a private method and sent 784 messages a day in a
# category the profile is supposed to drop.
#
# Note: `_make_logger` sets the profile to "full", so the rest of the tests in
# this file never hit the gate. That is why the profile is overridden by hand here.
# --------------------------------------------------------------------------- #


def _logger_essential(channel):
    el = _make_logger(channel, use_threads=False)
    el.log_profile = "essential"
    return el


def test_route_zahodi_co_profil_nepousti():
    """The core of the fix: the check lives in `_route`, not in the callers."""
    chan = FakeTextChannel()
    el = _logger_essential(chan)
    emb = el._create_base_embed("Člen upraven", "přezdívka", LogLevel.INFO)

    asyncio.run(el._route(LogCategory.SERVER, emb, level=LogLevel.INFO))

    assert len(chan.sent) == 0


def test_route_pousti_to_co_si_zada_pozornost():
    """The other side: the gate must not cut what people have the channel for."""
    chan = FakeTextChannel()
    el = _logger_essential(chan)
    emb = el._create_base_embed("Ban", "spam", LogLevel.WARNING)

    asyncio.run(el._route(LogCategory.MODERATION, emb, level=LogLevel.WARNING))

    assert len(chan.sent) == 1


def test_vzdy_je_jedina_cesta_kolem():
    """
    An exception exists (errors and panels), but it must be written out, i.e.
    visible in the code and in the diff, not arise by omission.
    """
    chan = FakeTextChannel()
    el = _logger_essential(chan)
    emb = el._create_base_embed("Panel", "přehled", LogLevel.INFO)

    asyncio.run(el._route(LogCategory.SERVER, emb, level=LogLevel.INFO, vzdy=True))

    assert len(chan.sent) == 1


def test_volani_zvenci_uz_branu_neobejde():
    """
    Exactly the ServerLogCog case: foreign code calls `_route` directly. It used
    to bypass the policy that way, now it does not, which is the whole point of
    moving the gate to the bottleneck.
    """
    chan = FakeTextChannel()
    el = _logger_essential(chan)
    emb = el._create_base_embed("Člen upraven", "role", LogLevel.INFO)

    # the way server_log_cog.py does it
    asyncio.run(el._route(LogCategory.SERVER, emb, dedup=False, level=LogLevel.INFO))

    assert len(chan.sent) == 0


def test_zahozene_neni_ztracene(caplog):
    """
    Whatever does not go to Discord must end up in `bot_logs` via the web_only
    logger; otherwise tightening the profile would become silent data loss.
    """
    chan = FakeTextChannel()
    el = _logger_essential(chan)
    emb = el._create_base_embed("Člen upraven", "přezdívka změněna", LogLevel.INFO)

    with caplog.at_level(logging.INFO, logger="bot.log.web_only"):
        asyncio.run(el._route(LogCategory.SERVER, emb, level=LogLevel.INFO))

    assert any("Člen upraven" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# Login debug traces
#
# A single CAS login produced eight messages: six intermediate steps plus the
# start and the result. The intermediate steps are a debug trace; they are useful
# when investigating "why did this person fail to verify", not in a channel for
# humans.
# --------------------------------------------------------------------------- #


def test_jen_web_neposila_do_discordu():
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=False)  # profile "full", and it still must not pass

    asyncio.run(
        el.log_custom(
            service="Authentication",
            title="CAS Ticket Validation",
            description="ověřuji lístek",
            jen_web=True,
        )
    )

    assert len(chan.sent) == 0


def test_jen_web_ale_do_databaze_ano(caplog):
    """
    This must not be silent loss: the trace has to end up in `bot_logs`, where
    the web shows it. That is exactly how a failed verification can be traced
    to where it broke.
    """
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=False)

    with caplog.at_level(logging.INFO, logger="bot.log.web_only"):
        asyncio.run(
            el.log_custom(
                service="Authentication",
                title="CAS Response Parsed",
                description="abc0123",
                fields={"Typ": "Student"},
                jen_web=True,
            )
        )

    zpravy = " ".join(r.getMessage() for r in caplog.records)
    assert "CAS Response Parsed" in zpravy
    assert "abc0123" in zpravy


def test_bez_jen_web_se_chova_jako_driv():
    """The other side: the switch must not cut off regular calls."""
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=False)

    asyncio.run(el.log_custom(service="Authentication", title="Ověření selhalo", description="x"))

    assert len(chan.sent) == 1


def test_log_custom_prochazi_branou():
    """
    `log_custom` used to send via `_safe_send_to`, i.e. around the bottleneck.
    With a tightened profile, categories meant for the web only would keep
    flowing through it.
    """
    chan = FakeTextChannel()
    el = _make_logger(chan, use_threads=False)
    el.log_profile = "essential"

    asyncio.run(el.log_custom(service="Economy", title="Nákup", description="někdo koupil roli"))

    assert len(chan.sent) == 0
