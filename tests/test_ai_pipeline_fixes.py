"""
Unit tests for the AI-response pipeline bugfixes (2026-06):

- per-(user, channel) conversation memory (no cross-channel pollution)
- message ordering: channel-context system block BEFORE memory turns
- usage-slot rollback when the Groq call fails (rollback_user_count)
- RateLimitError raised on the internal RPM limit (never a silent swallow)
- eviction of empty user_events / chat_memory entries (no unbounded growth)
- improve_text max_tokens cap
- explain_concept re-raises instead of returning an error string
- random-GIF question gate (_looks_like_question)
- per-user language preference persistence (write-through + lazy DB load)

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_pipeline_fixes.py -v
"""

import os
import sys
from datetime import UTC, datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import AIService, RateLimitError


@pytest.fixture
def svc():
    s = AIService()
    s.groq_api_key = "test-key"
    return s


@pytest.fixture
def patched_svc(svc, monkeypatch):
    """AIService whose generate_response records the messages it was given."""
    captured = {"calls": []}

    async def fake_generate_response(*args, **kwargs):
        captured["calls"].append(kwargs)
        return {"content": "odpoved", "usage": {}, "model": "x"}

    monkeypatch.setattr(svc, "generate_response", fake_generate_response)
    svc._captured = captured
    return svc


# --------------------------------------------------------------------------- #
# 1) Per-channel conversation memory
# --------------------------------------------------------------------------- #


def test_memory_isolated_per_channel(svc):
    svc.remember_turn("u1", "user", "otazka v obecnem", channel_id=111)
    svc.remember_turn("u1", "user", "otazka v technice", channel_id=222)
    assert svc.get_chat_history("u1", 111) == [{"role": "user", "content": "otazka v obecnem"}]
    assert svc.get_chat_history("u1", 222) == [{"role": "user", "content": "otazka v technice"}]
    # Channel-less bucket (slash-command style callers) is separate too.
    assert svc.get_chat_history("u1") == []


def test_clear_chat_history_single_channel(svc):
    svc.remember_turn("u1", "user", "a", channel_id=111)
    svc.remember_turn("u1", "user", "b", channel_id=222)
    svc.clear_chat_history("u1", 111)
    assert svc.get_chat_history("u1", 111) == []
    assert svc.get_chat_history("u1", 222) == [{"role": "user", "content": "b"}]


def test_clear_chat_history_all_channels(svc):
    """/ai reset (no channel_id) must wipe ALL channels of the user."""
    svc.remember_turn("u1", "user", "a", channel_id=111)
    svc.remember_turn("u1", "user", "b", channel_id=222)
    svc.remember_turn("u1", "user", "c")  # channel-less bucket
    svc.remember_turn("u2", "user", "other-user", channel_id=111)
    svc.clear_chat_history("u1")
    assert svc.get_chat_history("u1", 111) == []
    assert svc.get_chat_history("u1", 222) == []
    assert svc.get_chat_history("u1") == []
    # Other users untouched.
    assert svc.get_chat_history("u2", 111) == [{"role": "user", "content": "other-user"}]


@pytest.mark.asyncio
async def test_generate_chat_reply_uses_per_channel_memory(patched_svc):
    svc = patched_svc
    # Old conversation in channel 111 must NOT leak into channel 222.
    svc.remember_turn("u1", "user", "stara otazka", channel_id=111)
    svc.remember_turn("u1", "assistant", "stara odpoved", channel_id=111)

    await svc.generate_chat_reply("nova otazka", user_id="u1", channel_id=222)
    msgs = svc._captured["calls"][0]["messages"]
    contents = [m["content"] for m in msgs]
    assert "stara otazka" not in contents
    assert "stara odpoved" not in contents

    # Same channel DOES include its own memory.
    await svc.generate_chat_reply("dalsi otazka", user_id="u1", channel_id=111)
    msgs = svc._captured["calls"][1]["messages"]
    contents = [m["content"] for m in msgs]
    assert "stara otazka" in contents
    assert "stara odpoved" in contents


@pytest.mark.asyncio
async def test_generate_chat_reply_remembers_into_channel_bucket(patched_svc):
    svc = patched_svc
    await svc.generate_chat_reply("ahoj", user_id="u1", channel_id=333)
    assert svc.get_chat_history("u1", 333) == [
        {"role": "user", "content": "ahoj"},
        {"role": "assistant", "content": "odpoved"},
    ]
    assert svc.get_chat_history("u1", 999) == []


# --------------------------------------------------------------------------- #
# 2) Message ordering: no system message mid-conversation
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_channel_context_precedes_memory_turns(patched_svc):
    svc = patched_svc
    svc.remember_turn("u1", "user", "drive", channel_id=1)
    svc.remember_turn("u1", "assistant", "drive-odpoved", channel_id=1)

    await svc.generate_chat_reply(
        "ted",
        conversation_context=["Pepa: neco", "Jana: neco jineho"],
        user_id="u1",
        channel_id=1,
    )
    msgs = svc._captured["calls"][0]["messages"]
    # Channel context is the FIRST message; after the first user/assistant
    # turn there must be no further system messages.
    assert msgs[0]["role"] == "system"
    assert "Nedávný kontext kanálu" in msgs[0]["content"]
    seen_non_system = False
    for m in msgs[1:]:
        if m["role"] in ("user", "assistant"):
            seen_non_system = True
        elif m["role"] == "system":
            assert not seen_non_system, "system message found mid-conversation"
    # Last message is the fresh user turn.
    assert msgs[-1] == {"role": "user", "content": "ted"}


# --------------------------------------------------------------------------- #
# 3) Usage-slot rollback on failed AI calls
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rollback_user_count_restores_slot(svc):
    allowed, counters = svc.check_and_count_user("u1")
    assert allowed is True
    assert counters == {"hour": 1, "day": 1, "week": 1}

    svc.rollback_user_count("u1")
    snap = await svc.get_user_limit_snapshot("u1")
    assert snap == {"hour": 0, "day": 0, "week": 0}
    # Entry fully evicted (no unbounded growth).
    assert "u1" not in svc.user_events


def test_rollback_user_count_unknown_user_is_noop(svc):
    svc.rollback_user_count("ghost")  # must not raise
    assert "ghost" not in svc.user_events


def test_rollback_only_pops_one_slot(svc):
    svc.check_and_count_user("u1")
    svc.check_and_count_user("u1")
    svc.rollback_user_count("u1")
    ev = svc.user_events["u1"]
    assert (len(ev["hour"]), len(ev["day"]), len(ev["week"])) == (1, 1, 1)


# --------------------------------------------------------------------------- #
# 4) Internal rate limit raises RateLimitError (not a generic Exception)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_generate_response_raises_rate_limit_error(svc):
    svc.requests_made = [datetime.now(UTC)] * svc.requests_per_minute
    with pytest.raises(RateLimitError):
        await svc.generate_response(messages=[{"role": "user", "content": "ahoj"}])


# --------------------------------------------------------------------------- #
# 5) Eviction of empty entries (no unbounded dict growth)
# --------------------------------------------------------------------------- #


def test_chat_memory_evicts_empty_entries_after_ttl(svc):
    import time

    svc.chat_memory_ttl_seconds = 0
    svc.remember_turn("u1", "user", "stale", channel_id=5)
    time.sleep(0.01)
    assert svc.get_chat_history("u1", 5) == []
    assert ("u1", 5) not in svc.chat_memory


@pytest.mark.asyncio
async def test_user_events_evicted_after_window_expiry(svc):
    from collections import deque

    # Simulate a user whose last request is older than every window.
    old = datetime.now(UTC).timestamp() - 8 * 86400
    svc.user_events["u1"] = {
        "hour": deque([old]),
        "day": deque([old]),
        "week": deque([old]),
    }
    snap = await svc.get_user_limit_snapshot("u1")
    assert snap == {"hour": 0, "day": 0, "week": 0}
    assert "u1" not in svc.user_events


# --------------------------------------------------------------------------- #
# 6) ai_helper: improve_text token cap + explain_concept re-raise
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_improve_text_max_tokens_capped(svc, monkeypatch):
    import bot.utils.ai_helper as helper

    captured = {}

    async def fake_quick_prompt(**kwargs):
        captured["max_tokens"] = kwargs["max_tokens"]
        return "improved"

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    monkeypatch.setattr(helper, "_ai_service_instance", svc)

    await helper.improve_text("x" * 2000)
    assert captured["max_tokens"] == 1500  # capped, not 4000

    await helper.improve_text("x" * 50)
    assert captured["max_tokens"] == 100  # small inputs unaffected


@pytest.mark.asyncio
async def test_explain_concept_reraises_instead_of_string(svc, monkeypatch):
    import bot.utils.ai_helper as helper

    svc.embed_logger = None

    async def boom(text, context):
        raise RuntimeError("groq down")

    monkeypatch.setattr(svc, "explain_text", boom)
    monkeypatch.setattr(helper, "_ai_service_instance", svc)

    with pytest.raises(RuntimeError):
        await helper.explain_concept("rekurze")


# --------------------------------------------------------------------------- #
# 7) Random-GIF question gate
# --------------------------------------------------------------------------- #


def test_looks_like_question_detection():
    from bot.cogs.ai import _looks_like_question

    assert _looks_like_question("Jak funguje rekurze?") is True
    assert _looks_like_question("jak na zapocet z matiky") is True
    assert _looks_like_question("co je EDISON") is True
    assert _looks_like_question("what is a pointer") is True
    assert _looks_like_question("muzes mi pomoct s ukolem") is True
    assert _looks_like_question("je tohle spravne?") is True
    # Casual chatter keeps the GIF fun.
    assert _looks_like_question("lol to je dobry") is False
    assert _looks_like_question("ahoj bote") is False
    assert _looks_like_question("") is False


# --------------------------------------------------------------------------- #
# 8) Language preference persistence (write-through + lazy load)
# --------------------------------------------------------------------------- #


class _FakePrefConn:
    """Minimal asyncpg connection stub backed by a dict store."""

    def __init__(self, store: dict):
        self.store = store

    async def execute(self, q, *args):
        if "INSERT INTO ai_user_prefs" in q:
            self.store[str(args[0])] = str(args[1])
        elif "SET language = NULL" in q:
            # Since 2026-07-30 the language is cleared with UPDATE, not DELETE - the
            # row also holds the long-term chat memory, which MUST survive clearing
            # the language.
            if str(args[0]) in self.store:
                self.store[str(args[0])] = None
        elif "DELETE FROM ai_user_prefs" in q:
            self.store.pop(str(args[0]), None)
        return ""

    async def fetchval(self, q, *args):
        return self.store.get(str(args[0]))


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePrefPool:
    def __init__(self, store: dict):
        self.store = store

    def acquire(self):
        return _AcquireCtx(_FakePrefConn(self.store))


@pytest.mark.asyncio
async def test_set_user_language_persistent_writes_through(svc):
    store: dict = {}
    svc._db_pool = lambda: _FakePrefPool(store)  # instance override

    await svc.set_user_language_persistent("u1", "en")
    assert svc.get_user_language("u1") == "en"
    assert store == {"u1": "en"}

    # 'auto' clears memory and NULLs the DB column (row survives - it also
    # carries the long-term chat memory since 2026-07-30).
    await svc.set_user_language_persistent("u1", "auto")
    assert svc.get_user_language("u1") is None
    assert store == {"u1": None}


@pytest.mark.asyncio
async def test_load_user_language_reads_db_once(svc):
    store = {"u9": "pl"}
    svc._db_pool = lambda: _FakePrefPool(store)

    # Fresh process (e.g. after redeploy): memory empty, DB has the pref.
    assert svc.get_user_language("u9") is None
    assert await svc.load_user_language("u9") == "pl"
    assert svc.get_user_language("u9") == "pl"

    # Second access is served from memory even if the DB row disappears.
    store.clear()
    assert await svc.load_user_language("u9") == "pl"


@pytest.mark.asyncio
async def test_language_pref_memory_fallback_without_pool(svc):
    svc._db_pool = lambda: None  # DB down
    await svc.set_user_language_persistent("u1", "sk")
    assert svc.get_user_language("u1") == "sk"
    assert await svc.load_user_language("u1") == "sk"


@pytest.mark.asyncio
async def test_generate_chat_reply_loads_persisted_language(patched_svc):
    svc = patched_svc
    store = {"u7": "en"}
    svc._db_pool = lambda: _FakePrefPool(store)
    svc.config.default_language = "cs"

    await svc.generate_chat_reply("ahoj jak se mas", user_id="u7", channel_id=1)
    system_prompt = svc._captured["calls"][0]["system_prompt"]
    assert "English" in system_prompt  # DB pref won over the cs default
