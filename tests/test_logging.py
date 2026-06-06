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
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.logging_service import (  # noqa: E402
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

import discord  # noqa: E402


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
    from datetime import datetime as _dt

    el.stats = {
        "logs_sent": 0,
        "logs_failed": 0,
        "logs_by_level": {lvl.name: 0 for lvl in LogLevel},
        "logs_by_service": {},
        "start_time": _dt.utcnow(),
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
    assert chan.created_thread_names == []           # no new thread created
    assert el._threads[LogCategory.AI] is existing    # re-bound to the old one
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
