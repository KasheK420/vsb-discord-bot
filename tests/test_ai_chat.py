"""
Unit tests for the reworked AI chat agent (bot.services.ai_service).

Covers pure / DB-free logic:
- language selection (cs default vs. auto-detection vs. fallback)
- unified VSB system prompt content (VSB + Czech directive present)
- persona gating in serious channels
- per-user conversation memory (history, TTL pruning, clear)
- budget hard cut-off raises BudgetExceededError before any HTTP call

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_chat.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import AIService, BudgetExceededError


@pytest.fixture
def svc():
    s = AIService()
    s.groq_api_key = "test-key"  # so generate_response passes the key check
    return s


# --------------------------------------------------------------------------- #
# Language selection
# --------------------------------------------------------------------------- #


def test_default_language_cs(svc):
    svc.config.default_language = "cs"
    assert svc._resolve_reply_language("anything at all") == "cs"


def test_default_language_explicit_overrides_detection(svc):
    svc.config.default_language = "pl"
    # Even an English message stays Polish when default is an explicit code.
    assert svc._resolve_reply_language("hello how are you") == "pl"


def test_auto_detects_polish(svc):
    svc.config.default_language = "auto"
    assert svc._resolve_reply_language("Dzień dobry, jak się masz?") == "pl"


def test_auto_detects_czech(svc):
    svc.config.default_language = "auto"
    assert svc._resolve_reply_language("Ahoj, jak se máš ve škole?") == "cs"


def test_auto_detects_english(svc):
    svc.config.default_language = "auto"
    assert svc._resolve_reply_language("hello what is the exam schedule") == "en"


def test_auto_empty_falls_back_to_cs(svc):
    svc.config.default_language = "auto"
    assert svc._resolve_reply_language("") == "cs"


# --------------------------------------------------------------------------- #
# Unified VSB system prompt
# --------------------------------------------------------------------------- #


def test_system_prompt_mentions_vsb_and_czech(svc):
    prompt = svc.build_vsb_chat_system_prompt(language_code="cs")
    assert "VŠB" in prompt
    # Czech language must be referenced in the language directive.
    assert "Czech" in prompt or "čeština" in prompt
    # No separate language-directive message: it is baked into this single prompt.
    assert "VŽDY odpovídej v jazyce uživatele" in prompt


def test_system_prompt_includes_persona_style_without_name(svc):
    persona = {"key": "pirate", "name": "Sarcastic Pirate", "style": "Answer like a witty pirate."}
    prompt = svc.build_vsb_chat_system_prompt(language_code="cs", persona=persona)
    assert "witty pirate" in prompt
    # The persona's visible name should NOT be surfaced as a label to the user.
    assert "Sarcastic Pirate" not in prompt


def test_system_prompt_includes_kb_facts(svc):
    facts = "- Knihovna VŠB → https://knihovna.vsb.cz"
    prompt = svc.build_vsb_chat_system_prompt(language_code="cs", kb_facts=facts)
    assert "knihovna.vsb.cz" in prompt


# --------------------------------------------------------------------------- #
# Persona gating in serious channels
# --------------------------------------------------------------------------- #


def test_channel_is_serious(svc):
    svc.serious_channel_ids = {123, 456}
    assert svc._channel_is_serious(123) is True
    assert svc._channel_is_serious(999) is False
    assert svc._channel_is_serious(None) is False


# --------------------------------------------------------------------------- #
# Per-user conversation memory
# --------------------------------------------------------------------------- #


def test_remember_and_get_history(svc):
    svc.remember_turn("u1", "user", "ahoj")
    svc.remember_turn("u1", "assistant", "Ahoj! Jak pomůžu?")
    hist = svc.get_chat_history("u1")
    assert hist == [
        {"role": "user", "content": "ahoj"},
        {"role": "assistant", "content": "Ahoj! Jak pomůžu?"},
    ]


def test_history_isolated_per_user(svc):
    svc.remember_turn("u1", "user", "a")
    svc.remember_turn("u2", "user", "b")
    assert svc.get_chat_history("u1") == [{"role": "user", "content": "a"}]
    assert svc.get_chat_history("u2") == [{"role": "user", "content": "b"}]


def test_history_respects_maxlen(svc):
    svc.chat_memory_maxlen = 4
    # re-create the deque factory so maxlen takes effect
    from collections import defaultdict, deque

    svc.chat_memory = defaultdict(lambda: deque(maxlen=svc.chat_memory_maxlen))
    for i in range(10):
        svc.remember_turn("u", "user", f"m{i}")
    hist = svc.get_chat_history("u")
    assert len(hist) == 4
    assert hist[-1]["content"] == "m9"


def test_history_ttl_prunes_old_turns(svc):
    import time

    svc.chat_memory_ttl_seconds = 0  # everything is instantly stale
    svc.remember_turn("u", "user", "old")
    time.sleep(0.01)
    assert svc.get_chat_history("u") == []


def test_clear_chat_history(svc):
    svc.remember_turn("u", "user", "x")
    svc.clear_chat_history("u")
    assert svc.get_chat_history("u") == []


# --------------------------------------------------------------------------- #
# Budget hard cut-off (no HTTP call when over budget)
# --------------------------------------------------------------------------- #


class _OverBudgetUsage:
    monthly_budget_usd = 12.0

    async def is_over_budget(self):
        return True

    async def record_usage(self, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("record_usage must not run when over budget")


@pytest.mark.asyncio
async def test_generate_response_blocks_when_over_budget(svc):
    svc.attach_usage_service(_OverBudgetUsage())
    with pytest.raises(BudgetExceededError):
        await svc.generate_response(
            messages=[{"role": "user", "content": "ahoj"}],
            system_prompt="x",
        )


@pytest.mark.asyncio
async def test_generate_chat_reply_blocks_when_over_budget(svc):
    svc.attach_usage_service(_OverBudgetUsage())
    with pytest.raises(BudgetExceededError):
        await svc.generate_chat_reply("ahoj", user_id="u1")


# --------------------------------------------------------------------------- #
# Language detection edge cases (Slovak, ties, diacritic-free)
# --------------------------------------------------------------------------- #


def test_detect_slovak_specific_letters(svc):
    assert svc._detect_language("Ľúbim ťa, ako sa máš?") == "sk"


def test_detect_polish_specific_letters(svc):
    assert svc._detect_language("Cześć, gdzie jesteś?") == "pl"


def test_detect_czech_diacritics(svc):
    assert svc._detect_language("Kde najdu rozvrh?") == "cs"  # 'r','o'... actually 'najdu' ascii


def test_detect_english_diacritic_free(svc):
    assert svc._detect_language("can you help me with the exam") == "en"


def test_detect_empty_defaults_cs(svc):
    assert svc._detect_language("   ") == "cs"


# --------------------------------------------------------------------------- #
# Per-user language preference
# --------------------------------------------------------------------------- #


def test_user_language_preference_overrides_config(svc):
    svc.config.default_language = "cs"
    svc.set_user_language("u1", "en")
    # Per-user preference wins over config default.
    assert svc._resolve_reply_language("ahoj jak se mas", user_id="u1") == "en"
    # Other users are unaffected.
    assert svc._resolve_reply_language("ahoj", user_id="u2") == "cs"


def test_user_language_auto_clears_preference(svc):
    svc.set_user_language("u1", "pl")
    assert svc.get_user_language("u1") == "pl"
    svc.set_user_language("u1", "auto")
    assert svc.get_user_language("u1") is None


def test_user_language_invalid_ignored(svc):
    svc.set_user_language("u1", "klingon")
    assert svc.get_user_language("u1") is None


# --------------------------------------------------------------------------- #
# Response cache (token savings)
# --------------------------------------------------------------------------- #


@pytest.fixture
def patched_svc(svc, monkeypatch):
    """AIService whose generate_response is replaced by a call counter."""
    calls = {"n": 0}

    async def fake_generate_response(*args, **kwargs):
        calls["n"] += 1
        return {"content": f"answer-{calls['n']}", "usage": {}, "model": "x"}

    monkeypatch.setattr(svc, "generate_response", fake_generate_response)
    svc._calls = calls
    return svc


@pytest.mark.asyncio
async def test_cache_hit_avoids_second_call(patched_svc):
    svc = patched_svc
    a = await svc.quick_prompt("Translate: ahoj", system_prompt="sys", temperature=0.0)
    b = await svc.quick_prompt("Translate: ahoj", system_prompt="sys", temperature=0.0)
    assert a == b == "answer-1"
    assert svc._calls["n"] == 1  # second call served from cache
    stats = svc.cache_stats()
    assert stats["hits"] >= 1


@pytest.mark.asyncio
async def test_cache_normalizes_whitespace_and_case(patched_svc):
    svc = patched_svc
    await svc.quick_prompt("Hello   World", system_prompt="s", temperature=0.0)
    await svc.quick_prompt("hello world", system_prompt="s", temperature=0.0)
    assert svc._calls["n"] == 1


@pytest.mark.asyncio
async def test_high_temperature_not_cached_by_default(patched_svc):
    svc = patched_svc
    await svc.quick_prompt("creative please", system_prompt="s", temperature=0.9)
    await svc.quick_prompt("creative please", system_prompt="s", temperature=0.9)
    assert svc._calls["n"] == 2  # creative calls bypass cache


@pytest.mark.asyncio
async def test_moderation_purpose_never_cached(patched_svc):
    svc = patched_svc
    await svc.quick_prompt("x", system_prompt="s", temperature=0.0, purpose="moderation")
    await svc.quick_prompt("x", system_prompt="s", temperature=0.0, purpose="moderation")
    assert svc._calls["n"] == 2


@pytest.mark.asyncio
async def test_cache_ttl_expiry(patched_svc):
    svc = patched_svc
    svc.cache_ttl_seconds = 0  # everything immediately stale
    await svc.quick_prompt("q", system_prompt="s", temperature=0.0)
    await svc.quick_prompt("q", system_prompt="s", temperature=0.0)
    assert svc._calls["n"] == 2


def test_zero_cache_ttl_expires_even_with_identical_clock_tick(svc, monkeypatch):
    from datetime import UTC, datetime

    import bot.services.ai_service as module

    class FrozenClock:
        @staticmethod
        def now(_tz):
            return datetime(2026, 10, 29, tzinfo=UTC)

    monkeypatch.setattr(module, "datetime", FrozenClock)
    svc.cache_ttl_seconds = 0
    svc._cache_put("key", "value")
    assert svc._cache_get("key") is None


@pytest.mark.asyncio
async def test_cache_can_be_disabled(patched_svc):
    svc = patched_svc
    svc.cache_enabled = False
    await svc.quick_prompt("q", system_prompt="s", temperature=0.0)
    await svc.quick_prompt("q", system_prompt="s", temperature=0.0)
    assert svc._calls["n"] == 2


def test_clear_cache(svc):
    svc._cache_put("k", "v")
    assert svc._cache_get("k") == "v"
    svc.clear_cache()
    assert svc._cache_get("k") is None


# --------------------------------------------------------------------------- #
# Input truncation (token budget protection)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_quick_prompt_truncates_long_input(patched_svc):
    svc = patched_svc
    svc.max_input_chars = 100
    captured = {}

    async def fake_generate_response(*, messages, **kwargs):
        captured["len"] = len(messages[-1]["content"])
        return {"content": "ok", "usage": {}, "model": "x"}

    svc.generate_response = fake_generate_response
    await svc.quick_prompt("x" * 5000, temperature=0.9)
    assert captured["len"] == 100


# --------------------------------------------------------------------------- #
# quick_vsb_reply: stateless VSB-grade answer (no memory writes)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_quick_vsb_reply_uses_vsb_prompt_and_no_memory(patched_svc):
    svc = patched_svc
    captured = {}

    async def fake_generate_response(*, messages, system_prompt, **kwargs):
        captured["system"] = system_prompt
        captured["messages"] = messages
        return {"content": "odpoved", "usage": {}, "model": "x"}

    svc.generate_response = fake_generate_response
    out = await svc.quick_vsb_reply("Jak na rekurzi?", user_id="u1")
    assert out == "odpoved"
    assert "VŠB" in captured["system"]
    # Stateless: nothing written to per-user memory.
    assert svc.get_chat_history("u1") == []


@pytest.mark.asyncio
async def test_quick_vsb_reply_appends_instruction(patched_svc):
    svc = patched_svc
    captured = {}

    async def fake_generate_response(*, system_prompt, **kwargs):
        captured["system"] = system_prompt
        return {"content": "x", "usage": {}, "model": "x"}

    svc.generate_response = fake_generate_response
    await svc.quick_vsb_reply("text", instruction="Shrň to v 1 větě")
    assert "Shrň to v 1 větě" in captured["system"]


# --------------------------------------------------------------------------- #
# Logging cleanup: per-request AI activity is AGGREGATED (bump), not a
# per-request "AI Request Completed" embed. See logging_service EmbedLogger v2.
# --------------------------------------------------------------------------- #


from bot.services.logging_service import LogCategory


class _FakeAggLogger:
    """
    Minimal stand-in for EmbedLogger v2 exposing exactly the methods the AI
    service relies on for aggregation. Records bumps and any log_custom calls so
    tests can assert that NO per-request embed is emitted.
    """

    def __init__(self):
        self.counters: dict[tuple[str, str], int] = {}
        self.flush_jobs: list[tuple] = []
        self.custom_logs: list[dict] = []
        self.errors: list[dict] = []

    def bump(self, category, metric, n=1):
        key = (category.name, metric)
        self.counters[key] = self.counters.get(key, 0) + int(n)
        return self.counters[key]

    def register_flush_job(self, category, key, title):
        self.flush_jobs.append((category, key, title))

    async def log_custom(self, **kwargs):
        self.custom_logs.append(kwargs)

    async def log_system_event(self, **kwargs):
        self.custom_logs.append({"title": kwargs.get("title")})

    async def log_error(self, **kwargs):
        self.errors.append(kwargs)


class _FakeResp:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    async def json(self):
        return self._payload

    async def text(self):  # pragma: no cover - only on error paths
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    def __init__(self, payload):
        self._payload = payload

    def post(self, *a, **k):
        return _FakeResp(self._payload)

    def get(self, *a, **k):  # pragma: no cover - not used here
        return _FakeResp({"data": []})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _attach_transport_budget(svc):
    """The HTTP logger tests inject accounting explicitly; production fails closed."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ledger = SimpleNamespace(
        policy_spend=AsyncMock(return_value=0),
        claim_provider=AsyncMock(return_value=True),
        reserve=AsyncMock(return_value="synthetic-attempt"),
        settle=AsyncMock(),
        set_provider_state=AsyncMock(return_value=False),
    )
    svc.attach_budget_service(ledger)
    svc.supported_api_models = {"openai/gpt-oss-120b"}
    return ledger


@pytest.mark.asyncio
async def test_generate_response_aggregates_instead_of_per_request_embed(svc, monkeypatch):
    """generate_response must bump AI counters and NOT emit a per-request embed."""
    logger_fake = _FakeAggLogger()
    svc.embed_logger = logger_fake
    # Pretend the requested model is supported (skip the fallback log path).
    ledger = _attach_transport_budget(svc)

    payload = {
        "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 42, "prompt_tokens": 30, "completion_tokens": 12},
        "model": "openai/gpt-oss-120b",
    }

    import bot.services.ai_service as ai_mod

    # `*_a, **kw` is required: production code passes `timeout=ClientTimeout(...)`
    # so a stuck Groq request does not hold the bot for 300 s (the aiohttp default).
    # A fake that does not accept the arguments would test a different signature
    # than reality.
    monkeypatch.setattr(ai_mod.aiohttp, "ClientSession", lambda *_a, **_kw: _FakeSession(payload))

    out = await svc.generate_response(messages=[{"role": "user", "content": "hi"}])
    assert out["content"] == "hello"
    ledger.reserve.assert_awaited_once()
    ledger.settle.assert_awaited_once()

    # Aggregated: one request + 42 tokens bumped into the AI category.
    assert logger_fake.counters[(LogCategory.AI.name, "requests")] == 1
    assert logger_fake.counters[(LogCategory.AI.name, "tokens")] == 42
    # No per-request "AI Request Completed" embed was emitted.
    titles = [c.get("title") for c in logger_fake.custom_logs]
    assert "AI Request Completed" not in titles


@pytest.mark.asyncio
async def test_setup_registers_ai_activity_flush_job():
    s = AIService()
    logger_fake = _FakeAggLogger()
    # No API key -> setup returns early after registering the flush job.
    s.config.groq_api_key = None
    await s.setup(logger_fake)
    assert any(job[1] == "ai_activity_summary" for job in logger_fake.flush_jobs)
    assert logger_fake.flush_jobs[0][0] is LogCategory.AI


@pytest.mark.asyncio
async def test_generate_response_graceful_without_bump(svc, monkeypatch):
    """A legacy logger without bump() must not break response generation."""

    class _LegacyLogger:
        async def log_custom(self, **kwargs):
            pass

        async def log_error(self, **kwargs):
            pass

    svc.embed_logger = _LegacyLogger()
    ledger = _attach_transport_budget(svc)

    payload = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 5, "prompt_tokens": 3, "completion_tokens": 2},
        "model": "openai/gpt-oss-120b",
    }
    import bot.services.ai_service as ai_mod

    # `*_a, **kw` is required: production code passes `timeout=ClientTimeout(...)`
    # so a stuck Groq request does not hold the bot for 300 s (the aiohttp default).
    # A fake that does not accept the arguments would test a different signature
    # than reality.
    monkeypatch.setattr(ai_mod.aiohttp, "ClientSession", lambda *_a, **_kw: _FakeSession(payload))

    out = await svc.generate_response(messages=[{"role": "user", "content": "hi"}])
    assert out["content"] == "ok"
    ledger.reserve.assert_awaited_once()
    ledger.settle.assert_awaited_once()


# --------------------------------------------------------------------------- #
# ai_helper: no duplicate logging (AI Question Processed / Content Moderation
# Alert removed; aggregation/moderation handled elsewhere).
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ask_ai_does_not_log_per_question_embed(svc, monkeypatch):
    import bot.utils.ai_helper as helper

    logger_fake = _FakeAggLogger()
    svc.embed_logger = logger_fake

    async def fake_quick_prompt(**kwargs):
        return "answer"

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    monkeypatch.setattr(helper, "_ai_service_instance", svc)

    out = await helper.ask_ai("question")
    assert out == "answer"
    titles = [c.get("title") for c in logger_fake.custom_logs]
    assert "AI Question Processed" not in titles


@pytest.mark.asyncio
async def test_moderate_message_does_not_log_duplicate_alert(svc, monkeypatch):
    import bot.utils.ai_helper as helper

    logger_fake = _FakeAggLogger()
    svc.embed_logger = logger_fake

    async def fake_moderate_content(content):
        # Flagged content: ai_helper must NOT add its own "Content Moderation Alert".
        return {
            "is_appropriate": False,
            "categories": ["harassment"],
            "violations": ["harassment"],
            "severity": "high",
            "confidence": 0.9,
            "reason": "bad",
            "language": "en",
        }

    monkeypatch.setattr(svc, "moderate_content", fake_moderate_content)
    monkeypatch.setattr(helper, "_ai_service_instance", svc)

    res = await helper.moderate_message("nasty text")
    assert res["is_appropriate"] is False
    titles = [c.get("title") for c in logger_fake.custom_logs]
    assert "Content Moderation Alert" not in titles
