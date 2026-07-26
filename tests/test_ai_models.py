"""
Regression tests for the Groq model registry (bot.services.ai_service).

Background: on 2026-07-17 Groq decommissioned Llama 4 Scout, which was the
bot's hardcoded default model. Every chat / help-center / welcome-poem call
started returning `404 model_not_found`, and the "unsupported model" guard in
generate_response() made it worse by falling back to the default -- i.e. to the
very model that had just been retired.

These tests pin down three invariants so the next decommission is a failing
test instead of a production incident:

1. No retired model IDs may appear in the registry.
2. The default model and every fallback-chain entry must resolve to a model
   ID that is still served by Groq.
3. Retired keys must still resolve (via alias) to a live model, so stale env
   vars like WELCOME_POEM_MODEL=llama4-scout degrade instead of 404-ing.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_models.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import (  # noqa: E402
    DEFAULT_MODEL_KEY,
    FALLBACK_CHAIN,
    MODEL_REGISTRY,
    RETIRED_MODEL_ALIASES,
    AIService,
)

# Model IDs verified live against GET https://api.groq.com/openai/v1/models
# on 2026-07-26. Text-generation models only (Whisper/Orpheus are audio and are
# deliberately not in the registry -- this bot never calls them).
LIVE_GROQ_TEXT_MODELS = {
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-safeguard-20b",
    "qwen/qwen3.6-27b",
    "meta-llama/llama-prompt-guard-2-22m",
    "meta-llama/llama-prompt-guard-2-86m",
    "groq/compound",
    "groq/compound-mini",
    "allam-2-7b",
}

# Retired on Groq. Kept as an explicit list so the intent is obvious to the
# next person reading this: these must never come back into the registry.
RETIRED_GROQ_MODELS = {
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-guard-4-12b",
    "deepseek-r1-distill-llama-70b",
    "qwen/qwen3-32b",
    "llama3-8b-8192",
    "llama3-70b-8192",
    "mixtral-8x7b-32768",
    "gemma-7b-it",
}


def test_registry_contains_no_retired_models():
    offenders = {
        key: meta["api_name"]
        for key, meta in MODEL_REGISTRY.items()
        if meta["api_name"] in RETIRED_GROQ_MODELS
    }
    assert not offenders, f"Registry still offers decommissioned models: {offenders}"


def test_every_registry_model_is_live():
    unknown = {
        key: meta["api_name"]
        for key, meta in MODEL_REGISTRY.items()
        if meta["api_name"] not in LIVE_GROQ_TEXT_MODELS
    }
    assert not unknown, f"Registry offers models Groq does not serve: {unknown}"


def test_default_model_is_registered_and_live():
    assert DEFAULT_MODEL_KEY in MODEL_REGISTRY
    assert MODEL_REGISTRY[DEFAULT_MODEL_KEY]["api_name"] in LIVE_GROQ_TEXT_MODELS


def test_fallback_chain_is_live_and_not_only_the_default():
    assert FALLBACK_CHAIN, "Fallback chain must not be empty"
    for key in FALLBACK_CHAIN:
        assert key in MODEL_REGISTRY, f"Fallback key {key!r} is not in the registry"
        assert MODEL_REGISTRY[key]["api_name"] in LIVE_GROQ_TEXT_MODELS

    # The 2026-07 incident: fallback pointed at the default, so when the
    # default died the fallback died with it. Require a real alternative.
    assert len(set(FALLBACK_CHAIN)) >= 2, "Fallback chain needs an alternative to the default"


@pytest.mark.parametrize("retired_key", ["llama4-scout", "llama4-maverick", "qwen3-32b"])
def test_retired_keys_alias_to_live_models(retired_key):
    """A stale env var or admin muscle memory must not reach a dead model."""
    assert retired_key in RETIRED_MODEL_ALIASES
    target = RETIRED_MODEL_ALIASES[retired_key]
    assert target in MODEL_REGISTRY
    assert MODEL_REGISTRY[target]["api_name"] in LIVE_GROQ_TEXT_MODELS


def test_resolve_model_name_maps_retired_key_to_live_api_name():
    svc = AIService()
    resolved = svc.resolve_model_name("llama4-scout")
    assert resolved not in RETIRED_GROQ_MODELS
    assert resolved in LIVE_GROQ_TEXT_MODELS


def test_pick_supported_model_skips_dead_models():
    """
    Simulates the live /models set no longer containing the default. The guard
    must land on a *live* model, not bounce back to the dead default.
    """
    svc = AIService()
    svc.supported_api_models = {"llama-3.1-8b-instant"}
    key, api_name = svc.pick_supported_model("gpt-oss-120b")
    assert api_name == "llama-3.1-8b-instant"
    assert key in MODEL_REGISTRY
