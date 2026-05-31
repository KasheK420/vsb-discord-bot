"""
Unit tests for the safety-critical moderation logic.

These tests cover the pure (Discord/DB-free) building blocks that decide whether
a message is PII, what severity it has, and what action (if any) is taken. They
exist primarily to guarantee the bot can no longer ban/timeout innocent users
for things like @everyone, IP addresses, long numbers, or sharing an email.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_moderation.py -v
"""

import os
import sys

import pytest

# Ensure repo root is importable and moderation.json is found (it is loaded
# relative to the current working directory by the service).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from bot.services.smart_moderation_service import (  # noqa: E402
    SmartModerationService,
    detect_pii,
    normalize_violation,
)


@pytest.fixture(scope="module")
def svc():
    """A real service instance using the real moderation.json config."""
    return SmartModerationService()


# --------------------------------------------------------------------------- #
# PII false-positive protection (the main root cause of innocent bans)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "text",
    [
        "@everyone please read the rules",
        "hey @here meeting now",
        "ping <@286560250578862080> thanks",
        "see channel <#691419856632938556>",
        "ping <@&689908370018402343> role",
    ],
)
def test_discord_mentions_are_not_pii(text):
    assert detect_pii(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "server runs on 192.168.1.1 locally",
        "connect to 10.0.0.255 on the LAN",
        "gateway is 8.8.8.8",
    ],
)
def test_ip_addresses_are_not_pii(text):
    assert detect_pii(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "my student index is 123456789 this semester",
        "the build number is 202605311230 today",
        "we processed 1000000000 records",
        "PSC je 70800 prosim",
        "verze 1.2.3.4 byla nasazena",
    ],
)
def test_long_numbers_and_versions_are_not_pii(text):
    assert detect_pii(text) is False


def test_github_handle_is_not_pii():
    # '@' alone (e.g. a handle without a domain) must not trigger PII.
    assert detect_pii("follow @KasheK420 on github") is False


@pytest.mark.parametrize(
    "text",
    [
        "muj email je pepa@vsb.cz",
        "kontakt: jan.novak@gmail.com",
    ],
)
def test_real_email_is_pii(text):
    assert detect_pii(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "zavolej mi na +420 776 123 456",
        "tel 776-123-456 prosim",
    ],
)
def test_real_phone_is_pii(text):
    assert detect_pii(text) is True


# --------------------------------------------------------------------------- #
# PII never escalates to a punitive action
# --------------------------------------------------------------------------- #

def test_pii_violation_is_not_high_severity(svc):
    sev = svc._determine_severity(["personal_data_leak"], ai_severity="low")
    assert sev != "high"
    assert sev == "low"


def test_pii_alone_yields_review_only(svc):
    action = svc._determine_action(
        severity="low", warning_count=1, violations=["personal_data_leak"]
    )
    assert action == "review_only"
    assert action not in ("timeout_10min", "timeout_1hour_or_kick", "ban_and_report")


def test_pii_with_many_warnings_still_not_punitive(svc):
    # Even a repeat "offender" who only ever shares emails must not be punished.
    action = svc._determine_action(
        severity="low", warning_count=10, violations=["personal_data_leak"]
    )
    assert action == "review_only"


# --------------------------------------------------------------------------- #
# Violation name normalization / severity mapping mismatch fix
# --------------------------------------------------------------------------- #

def test_normalize_violation_strips_detected_suffix():
    assert normalize_violation("hate_speech_detected") == "hate_speech"
    assert normalize_violation("toxic_detected") == "toxic"
    assert normalize_violation("hate_detected") == "hate"
    assert normalize_violation("personal_data_leak") == "personal_data_leak"


def test_hate_slur_maps_to_high_severity(svc):
    # As produced by the analyzer / hard filter.
    assert svc._determine_severity(["hate_speech_detected"], "low") == "high"
    assert svc._determine_severity(["hate_detected"], "low") == "high"


def test_hate_slur_high_severity_triggers_action(svc):
    action = svc._determine_action(
        severity="high", warning_count=1, violations=["hate_detected"]
    )
    assert action in ("timeout_1hour_or_kick", "ban_and_report")


# --------------------------------------------------------------------------- #
# Warning-count-only escalation must NOT punish benign messages
# --------------------------------------------------------------------------- #

def test_low_severity_high_warning_count_does_not_timeout(svc):
    # Historical bug: warning_count >= 2 escalated regardless of severity.
    action = svc._determine_action(
        severity="low", warning_count=9, violations=["excessive_caps"]
    )
    assert action == "dm_warning"
    assert action not in ("timeout_10min", "timeout_1hour_or_kick", "ban_and_report")


def test_medium_severity_repeat_offender_escalates(svc):
    action = svc._determine_action(
        severity="medium", warning_count=5, violations=["invite_link"]
    )
    assert action == "timeout_1hour_or_kick"


def test_medium_severity_first_offence_is_timeout_10min(svc):
    action = svc._determine_action(
        severity="medium", warning_count=1, violations=["invite_link"]
    )
    assert action == "timeout_10min"


# --------------------------------------------------------------------------- #
# AI confidence gating
# --------------------------------------------------------------------------- #

def test_ai_low_confidence_no_action():
    result = {
        "is_appropriate": False,
        "confidence": 0.5,
        "severity": "high",
        "categories": ["hate"],
    }
    assert SmartModerationService.ai_action_allowed(result, threshold=0.85) is False


def test_ai_high_confidence_high_severity_acts():
    result = {
        "is_appropriate": False,
        "confidence": 0.95,
        "severity": "high",
        "categories": ["hate"],
    }
    assert SmartModerationService.ai_action_allowed(result, threshold=0.85) is True


def test_ai_high_confidence_low_severity_no_action():
    result = {
        "is_appropriate": False,
        "confidence": 0.99,
        "severity": "low",
        "categories": ["excessive_caps"],
    }
    assert SmartModerationService.ai_action_allowed(result, threshold=0.85) is False


def test_ai_appropriate_never_acts():
    result = {"is_appropriate": True, "confidence": 0.99, "severity": "high", "categories": ["x"]}
    assert SmartModerationService.ai_action_allowed(result, threshold=0.85) is False


def test_ai_no_categories_no_action():
    result = {"is_appropriate": False, "confidence": 0.99, "severity": "high", "categories": []}
    assert SmartModerationService.ai_action_allowed(result, threshold=0.85) is False


# --------------------------------------------------------------------------- #
# AI schema validation / safe fallback
# --------------------------------------------------------------------------- #

def test_ai_schema_validation_rejects_garbage():
    from bot.services.ai_service import AIService

    assert AIService._validate_moderation_schema("not a dict") is None
    assert AIService._validate_moderation_schema({"is_appropriate": "yes"}) is None


def test_ai_schema_validation_clamps_confidence():
    from bot.services.ai_service import AIService

    out = AIService._validate_moderation_schema(
        {"is_appropriate": False, "confidence": 5.0, "severity": "weird", "categories": "x"}
    )
    assert out is not None
    assert 0.0 <= out["confidence"] <= 1.0
    assert out["severity"] == "low"  # invalid severity normalized
    assert out["categories"] == []  # non-list normalized


def test_ai_safe_fallback_is_appropriate():
    from bot.services.ai_service import AIService

    out = AIService._safe_moderation_result("boom")
    assert out["is_appropriate"] is True
    assert out["confidence"] == 0.0


# --------------------------------------------------------------------------- #
# Dry-run safety
# --------------------------------------------------------------------------- #

def test_dry_run_default_true_via_env(monkeypatch, svc):
    # No env override + config dry_run True (default) -> dry-run on.
    monkeypatch.delenv("MOD_DRY_RUN", raising=False)
    assert svc._is_dry_run() is True


def test_dry_run_blocks_real_action(monkeypatch, svc):
    """In dry-run, _execute_action must not call any punitive Discord method."""
    import asyncio

    monkeypatch.setenv("MOD_DRY_RUN", "true")

    class FakeAuthor:
        id = 12345
        async def timeout(self, *a, **k):
            raise AssertionError("timeout must NOT be called in dry-run")
        async def ban(self, *a, **k):
            raise AssertionError("ban must NOT be called in dry-run")
        async def kick(self, *a, **k):
            raise AssertionError("kick must NOT be called in dry-run")

    class FakeChannel:
        name = "general"
        mention = "#general"

    class FakeMessage:
        id = 999
        author = FakeAuthor()
        channel = FakeChannel()
        content = "test"
        async def delete(self):
            raise AssertionError("delete must NOT be called in dry-run")

    warning = {
        "violations": ["hate_detected"],
        "severity": "high",
        "suspicion_score": 50,
        "source": "rule",
        "message_content": "test",
    }
    # Should complete without raising (i.e. no punitive method invoked).
    asyncio.run(svc._execute_action(FakeMessage(), "ban_and_report", warning))
