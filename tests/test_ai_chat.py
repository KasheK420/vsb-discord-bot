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

from bot.services.ai_service import AIService, BudgetExceededError  # noqa: E402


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
