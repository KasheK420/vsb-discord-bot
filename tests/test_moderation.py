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
from datetime import UTC, datetime, timedelta

import pytest

# Ensure repo root is importable and moderation.json is found (it is loaded
# relative to the current working directory by the service).
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from bot.services.smart_moderation_service import (
    SmartModerationService,
    detect_cross_channel_spam,
    detect_pii,
    normalize_spam_content,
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
    # MUTE-FIRST: a single high-severity slur is a LONG mute, never ban/kick.
    action = svc._determine_action(severity="high", warning_count=1, violations=["hate_detected"])
    assert action.startswith("timeout:")
    assert action not in ("kick", "ban")
    # MUTE-FIRST: high severity 1st offence starts at step 1 (10 min), then escalates.
    assert int(action.split(":", 1)[1]) == 600


# --------------------------------------------------------------------------- #
# Warning-count-only escalation must NOT punish benign messages
# --------------------------------------------------------------------------- #


def test_low_severity_high_warning_count_does_not_timeout(svc):
    # Historical bug: warning_count >= 2 escalated regardless of severity.
    # Low severity (non-spam) must NEVER escalate to a mute, only a DM warning.
    action = svc._determine_action(severity="low", warning_count=9, violations=["excessive_caps"])
    assert action == "dm_warning"
    assert not action.startswith("timeout:")
    assert action not in ("kick", "ban")


def test_medium_severity_repeat_offender_escalates(svc):
    # warning_count=5 on a medium offence climbs the mute ladder but stays
    # below kick_threshold (6) -> still a (longer) mute, not a kick.
    action = svc._determine_action(severity="medium", warning_count=5, violations=["invite_link"])
    assert action.startswith("timeout:")
    assert action not in ("kick", "ban")
    # medium starts at step 0, +4 prior warnings -> step 4 (3h on the new ladder).
    assert int(action.split(":", 1)[1]) == 10800


def test_medium_severity_first_offence_is_short_timeout(svc):
    # First medium offence -> shortest mute (5 min by default).
    action = svc._determine_action(severity="medium", warning_count=1, violations=["invite_link"])
    assert action == "timeout:300"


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
    asyncio.run(svc._execute_action(FakeMessage(), "ban", warning))
    # Also verify a long escalating mute is blocked in dry-run.
    asyncio.run(svc._execute_action(FakeMessage(), "timeout:604800", warning))


# --------------------------------------------------------------------------- #
# MUTE-FIRST escalating timeout ladder
# --------------------------------------------------------------------------- #


def test_high_severity_single_offence_is_long_mute_not_ban_kick(svc):
    """A one-off high-severity offence (e.g. a slur) -> short escalating mute, NOT ban/kick.

    Per owner policy the FIRST mute is only a few minutes and then escalates on
    repeat offences; it must never be a ban/kick on the first hit.
    """
    action = svc._determine_action(severity="high", warning_count=1, violations=["hate_detected"])
    assert action.startswith("timeout:")
    assert action not in ("kick", "ban")
    seconds = int(action.split(":", 1)[1])
    # Short first mute (a few minutes), well within Discord's 28d cap.
    assert 60 <= seconds <= 28 * 24 * 3600


def test_timeout_length_escalates_with_warning_count(svc):
    """The mute length must grow monotonically with warning_count."""
    durations = []
    for wc in (1, 2, 3, 4):
        action = svc._determine_action(
            severity="medium", warning_count=wc, violations=["invite_link"]
        )
        assert action.startswith("timeout:")
        durations.append(int(action.split(":", 1)[1]))
    # Strictly non-decreasing, and at least one real increase.
    assert durations == sorted(durations)
    assert durations[-1] > durations[0]


def test_high_severity_starts_higher_than_medium(svc):
    """High severity must begin further up the ladder than medium severity."""
    high = int(svc._determine_action("high", 1, ["hate_detected"]).split(":", 1)[1])
    medium = int(svc._determine_action("medium", 1, ["invite_link"]).split(":", 1)[1])
    assert high > medium


def test_escalation_timeout_ladder_clamps(svc):
    # Past-the-end step yields the last rung; negative step the first.
    ladder = [600, 3600, 21600]
    assert svc.escalation_timeout_seconds(0, ladder) == 600
    assert svc.escalation_timeout_seconds(99, ladder) == 21600
    assert svc.escalation_timeout_seconds(-5, ladder) == 600
    # Always clamped to Discord's 28-day max.
    assert svc.escalation_timeout_seconds(0, [10**9]) == 28 * 24 * 3600


# --------------------------------------------------------------------------- #
# Kick / Ban thresholds (human-in-loop only)
# --------------------------------------------------------------------------- #


def test_kick_only_at_kick_threshold(svc):
    # Below threshold (6) -> mute; at/above -> kick recommendation.
    below = svc._determine_action("high", 5, ["hate_detected"])
    assert below.startswith("timeout:")
    at = svc._determine_action("high", 6, ["hate_detected"])
    assert at == "kick"


def test_ban_only_on_extreme_or_ban_threshold(svc):
    # Extreme condition present -> ban recommendation regardless of count.
    assert svc._determine_action("high", 1, ["weapons_violence"]) == "ban"
    # No extreme condition, count at ban_threshold (10) -> ban.
    assert svc._determine_action("high", 10, ["hate_detected"]) == "ban"
    # A single slur is NOT an extreme condition -> must be a mute, never ban.
    assert svc._determine_action("high", 1, ["hate_detected"]).startswith("timeout:")


def test_ban_threshold_takes_precedence_over_kick(svc):
    # At/above ban_threshold the recommendation is ban, not kick.
    assert svc._determine_action("high", 12, ["hate_detected"]) == "ban"


# --------------------------------------------------------------------------- #
# Cross-channel spam detection
# --------------------------------------------------------------------------- #


def test_normalize_spam_content_collapses_cosmetic_variants():
    assert normalize_spam_content("Free  NITRO!!!") == normalize_spam_content("free nitro")


def test_cross_channel_identical_message_is_spam():
    events = [
        (111, normalize_spam_content("join my server free nitro"), 100.0),
        (222, normalize_spam_content("join my server free nitro"), 101.0),
        (333, normalize_spam_content("join my server free nitro"), 102.0),
    ]
    assert (
        detect_cross_channel_spam(
            events,
            content="join my server free nitro",
            now=103.0,
            window_seconds=20,
            channels_threshold=3,
            min_length=0,
        )
        is True
    )


def test_cross_channel_same_channel_repeat_is_not_cross_channel_spam():
    # Same content but all in ONE channel -> not cross-channel spam.
    events = [
        (111, normalize_spam_content("hello there"), 100.0),
        (111, normalize_spam_content("hello there"), 101.0),
        (111, normalize_spam_content("hello there"), 102.0),
    ]
    assert (
        detect_cross_channel_spam(
            events,
            content="hello there",
            now=103.0,
            window_seconds=20,
            channels_threshold=3,
            min_length=0,
        )
        is False
    )


def test_cross_channel_outside_window_is_not_spam():
    events = [
        (111, normalize_spam_content("buy now"), 0.0),
        (222, normalize_spam_content("buy now"), 1.0),
        (333, normalize_spam_content("buy now"), 2.0),
    ]
    # Current time far past the window -> stale events ignored.
    assert (
        detect_cross_channel_spam(
            events,
            content="buy now",
            now=1000.0,
            window_seconds=20,
            channels_threshold=3,
            min_length=0,
        )
        is False
    )


def test_cross_channel_spam_action_is_mute_not_ban(svc):
    # The spam fast-path must produce a mute (timeout), escalating but not ban.
    action = svc._determine_action(
        "medium", 1, ["cross_channel_spam", "repetitive_content"], is_spam=True
    )
    assert action.startswith("timeout:")
    assert action not in ("kick", "ban")


def test_cross_channel_spam_escalates_faster_than_normal_medium(svc):
    # Spam starts higher on the ladder than a plain first medium offence.
    spam = int(
        svc._determine_action("medium", 1, ["cross_channel_spam"], is_spam=True).split(":", 1)[1]
    )
    normal = int(svc._determine_action("medium", 1, ["invite_link"]).split(":", 1)[1])
    assert spam > normal


def test_pii_never_escalates_even_with_spam_flag(svc):
    # Safety invariant: PII alone is review_only regardless of the spam flag.
    action = svc._determine_action("low", 50, ["personal_data_leak"], is_spam=True)
    assert action == "review_only"


# --------------------------------------------------------------------------- #
# Whitelist narrowing (regular/veteran must no longer be exempt)
# --------------------------------------------------------------------------- #


def test_whitelisted_roles_no_longer_contain_regular_or_veteran(svc):
    wl = [r.lower() for r in svc.config.get("whitelisted_roles", [])]
    assert "regular" not in wl
    assert "veteran" not in wl
    # Exactly the moderation roles remain.
    assert set(wl) == {"admin", "mod", "moderator"}


# --------------------------------------------------------------------------- #
# Rich violation logging + log-on-skip (exempt/admin)
# --------------------------------------------------------------------------- #


class _CapturingLogger:
    """Minimal stand-in for EmbedLogger that records log_custom() calls."""

    def __init__(self):
        self.calls = []

    # `**kwargs` on purpose: `log_custom` gained `jen_web`, and a narrow stub
    # would fail because the code under test passed an extra argument, which is
    # unrelated to what these tests check.
    async def log_custom(
        self, *, service, title, description, level=None, fields=None, footer=None, **kwargs
    ):
        self.calls.append(
            {
                "service": service,
                "jen_web": kwargs.get("jen_web", False),
                "title": title,
                "description": description,
                "level": level,
                "fields": fields or {},
            }
        )

    async def log_error(self, **kwargs):  # pragma: no cover - safety no-op
        self.calls.append({"error": kwargs})


class _FakeRole:
    def __init__(self, name="member", position=1):
        self.name = name
        self.position = position


class _FakePerms:
    def __init__(self, administrator=False):
        self.administrator = administrator


class _FakeAuthor:
    """Stand-in for a discord.Member.

    ``calls`` records every enforcement primitive the service invokes on the
    member (timeout / kick / ban). Tests that let a call travel all the way
    through _execute_action assert on this list instead of on an action string.
    """

    bot = False

    def __init__(self, uid=286560250578862080, admin=False, top_pos=1, name="Pepa#1234"):
        self.id = uid
        self._name = name
        self.name = name.split("#")[0]
        self.discriminator = name.split("#")[-1] if "#" in name else "0000"
        self.guild_permissions = _FakePerms(administrator=admin)
        self.top_role = _FakeRole("member", top_pos)
        self.roles = [self.top_role]
        self.premium_since = None
        self.created_at = None
        self.joined_at = None
        self.mention = f"<@{uid}>"
        self.calls = []

    def __str__(self):
        return self._name

    async def timeout(self, until, reason=None):
        self.calls.append(("timeout", until, reason))

    async def kick(self, reason=None):
        self.calls.append(("kick", reason))

    async def ban(self, reason=None, delete_message_days=0):
        self.calls.append(("ban", reason, delete_message_days))


class _FakeChannel:
    def __init__(self, cid=999000111, name="general"):
        self.id = cid
        self.name = name
        self.mention = f"<#{cid}>"
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return _FakeMessage(content or "", channel=self, mid=10_000 + len(self.sent))


class _FakeGuildMe:
    def __init__(self, top_pos=100):
        self.top_role = _FakeRole("bot", top_pos)


class _FakeGuild:
    def __init__(self, bot_top=100):
        self.me = _FakeGuildMe(bot_top)


class _FakeMessage:
    def __init__(self, content, author=None, channel=None, guild=None, mid=555):
        self.content = content
        self.author = author or _FakeAuthor()
        self.channel = channel or _FakeChannel()
        self.guild = guild or _FakeGuild()
        self.id = mid
        self.deleted = False
        self.mentions = []
        self.role_mentions = []
        self.channel_mentions = []
        self.attachments = []

    async def delete(self):
        self.deleted = True


def _set_ai_verdict(
    monkeypatch,
    *,
    is_appropriate,
    severity="high",
    confidence=0.95,
    categories=None,
    reason="test",
    raise_exc=None,
):
    """
    Patch the AI moderation call used by on_message
    (bot.services.smart_moderation_service.moderate_message) with a deterministic
    fake verdict (or an exception to simulate AI being unavailable).
    """
    import bot.services.smart_moderation_service as mod

    async def _fake(content):
        if raise_exc is not None:
            raise raise_exc
        return {
            "is_appropriate": is_appropriate,
            "categories": categories if categories is not None else ["hate"],
            "violations": categories if categories is not None else ["hate"],
            "severity": severity,
            "confidence": confidence,
            "reason": reason,
            "language": "cs",
        }

    monkeypatch.setattr(mod, "moderate_message", _fake)


def _fresh_service():
    """A service instance with a capturing logger and a RECORDING executor.

    _execute_action is replaced by a recorder, so every ``s.executed`` assertion
    below is about the DECISION (which action string on_message picked), never
    about Discord. That is deliberate — the decision logic is what these tests
    are for — but it means they prove nothing about what _execute_action then
    does with that string.

    The enforcement half is covered separately by _enforcing_service() below,
    which keeps the real executor and asserts on the fake member/channel.
    """
    s = SmartModerationService()
    s.embed_logger = _CapturingLogger()
    s.executed = []

    async def _fake_execute(message, action, warning):
        s.executed.append(action)

    s._execute_action = _fake_execute  # type: ignore[assignment]
    return s


# --------------------------------------------------------------------------- #
# Real enforcement: the action string actually reaching (or not reaching)
# Discord. These use the REAL _execute_action.
#
# Not covered here, and worth knowing: SmartModerationService._ban_user and
# ._kick_user have NO callers anywhere in bot/ — _execute_action routes "ban"
# and "kick" to _request_human_action, and the actual ban/kick then happens in
# _StaffActionView.confirm (a button callback needing a real Interaction).
# So there is nothing to assert about those two methods beyond the fact that
# the automatic path never reaches them, which is what the tests below check.
# --------------------------------------------------------------------------- #


def _enforcing_service():
    """A service with the REAL _execute_action wired up.

    self.bot stays None, so _get_mod_log_channel() resolves to None and the
    human-in-the-loop path falls back to the capturing embed logger — which is
    exactly the signal we assert on.
    """
    s = SmartModerationService()
    s.embed_logger = _CapturingLogger()
    return s


def _warning(**over):
    w = {
        "violations": ["hate_detected", "toxicity_detected"],
        "severity": "high",
        "suspicion_score": 50,
        "source": "ai",
        "message_content": "ty seš negr",
    }
    w.update(over)
    return w


def test_timeout_action_reaches_discord_with_the_requested_duration(monkeypatch):
    """timeout:<seconds> must become a real member.timeout() of that length."""
    import asyncio

    import bot.services.smart_moderation_service as mod

    async def _ask(**kwargs):
        return "Porušil jsi pravidla."

    monkeypatch.setattr(mod, "ask_ai", _ask)

    s = _enforcing_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=606_000_001)
    channel = _FakeChannel(cid=606_060, name="general")
    msg = _FakeMessage("ty seš negr", author=author, channel=channel, mid=6001)

    asyncio.run(s._execute_action(msg, "timeout:900", _warning()))

    assert msg.deleted is True, "the offending message must be deleted"
    assert [c[0] for c in author.calls] == ["timeout"]
    _, until, reason = author.calls[0]
    minutes = (until - datetime.now(UTC)).total_seconds() / 60
    assert 14.5 < minutes < 15.5, f"expected a 15-minute timeout, got {minutes}"
    assert "hate_detected" in reason
    assert any("timed out" in (t or "").lower() for t in channel.sent)


def test_timeout_duration_is_clamped_to_discords_maximum(monkeypatch):
    """An absurd duration must be clamped before it reaches Discord (28 days)."""
    import asyncio

    import bot.services.smart_moderation_service as mod

    async def _ask(**kwargs):
        return "x"

    monkeypatch.setattr(mod, "ask_ai", _ask)

    s = _enforcing_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=606_000_002)
    msg = _FakeMessage("ty seš negr", author=author, channel=_FakeChannel(), mid=6002)

    asyncio.run(s._execute_action(msg, "timeout:999999999", _warning()))

    _, until, _reason = author.calls[0]
    assert until - datetime.now(UTC) <= timedelta(seconds=mod.MAX_TIMEOUT_SECONDS)
    assert until - datetime.now(UTC) > timedelta(days=27)


def test_ban_action_never_bans_autonomously_and_asks_a_human(monkeypatch):
    """A 'ban' verdict must NOT ban — it must raise a staff confirmation."""
    import asyncio

    s = _enforcing_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=606_000_003)
    channel = _FakeChannel(cid=606_061, name="general")
    msg = _FakeMessage("ty seš negr", author=author, channel=channel, mid=6003)

    asyncio.run(s._execute_action(msg, "ban", _warning()))

    assert author.calls == [], "the bot must never ban/kick on its own"
    titles = [c.get("title", "") for c in s.embed_logger.calls]
    assert any("manual ban review" in t.lower() for t in titles), titles


def test_kick_action_never_kicks_autonomously_and_asks_a_human():
    import asyncio

    s = _enforcing_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=606_000_004)
    msg = _FakeMessage("ty seš negr", author=author, channel=_FakeChannel(), mid=6004)

    asyncio.run(s._execute_action(msg, "kick", _warning()))

    assert author.calls == []
    titles = [c.get("title", "") for c in s.embed_logger.calls]
    assert any("manual kick review" in t.lower() for t in titles), titles


def test_dry_run_blocks_the_whole_enforcement_gate():
    """In shadow mode _execute_action must delete nothing and mute nobody."""
    import asyncio

    s = _enforcing_service()
    s.set_dry_run(True)
    author = _FakeAuthor(uid=606_000_005)
    channel = _FakeChannel(cid=606_062, name="general")
    msg = _FakeMessage("ty seš negr", author=author, channel=channel, mid=6005)

    asyncio.run(s._execute_action(msg, "timeout:900", _warning()))

    assert msg.deleted is False
    assert author.calls == []
    assert channel.sent == []
    titles = [c.get("title", "") for c in s.embed_logger.calls]
    assert any("dry-run" in t.lower() for t in titles), titles


def test_slur_confirmed_by_ai_acts_and_logs_rich(monkeypatch):
    # NEW FLOW: regex is only a pre-filter; the AI CONFIRMS the slur -> action.
    import asyncio

    _set_ai_verdict(
        monkeypatch,
        is_appropriate=False,
        severity="high",
        confidence=0.95,
        categories=["hate"],
        reason="real insult",
    )
    s = _fresh_service()
    author = _FakeAuthor(uid=286560250578862080, admin=False, top_pos=1, name="Pepa#1234")
    channel = _FakeChannel(cid=123456, name="kurna")
    msg = _FakeMessage("ty seš negr", author=author, channel=channel, mid=777)

    asyncio.run(s.on_message(msg))

    # An action was attempted (AI confirmed) ...
    assert s.executed, "expected an enforcement action after AI confirmed the slur"
    assert s.executed[0].startswith("timeout:")

    # ... and a rich incident was logged (source AI, with reason).
    incidents = [c for c in s.embed_logger.calls if c.get("fields", {}).get("Message ID")]
    assert incidents, "expected a rich moderation incident log"
    f = incidents[-1]["fields"]
    assert "kurna" in f["Kanál"]
    assert "Pepa#1234" in f["Uživatel"]
    assert "286560250578862080" in f["Uživatel"]
    assert "negr" in f["Zpráva"]
    assert f["Závažnost"] == "High"
    assert "real insult" in f["Důvod (reasoning)"]
    assert f["Akce"].lower().startswith("timeout")
    assert f["Message ID"] == "777"


def test_slur_cleared_by_ai_context_takes_no_action(monkeypatch):
    # AI judges the CONTEXT as OK (quote / discussion / other language) -> NO action.
    import asyncio

    _set_ai_verdict(
        monkeypatch,
        is_appropriate=True,
        severity="low",
        confidence=0.2,
        reason="quoting a song lyric",
    )
    s = _fresh_service()
    msg = _FakeMessage("ten song má ve refrénu 'negr', divný", mid=801)

    asyncio.run(s.on_message(msg))

    # No enforcement.
    assert s.executed == []
    # A quiet (non-CRITICAL) audit log was emitted, NOT a punitive incident.
    assert len(s.embed_logger.calls) == 1
    call = s.embed_logger.calls[0]
    assert "OK" in call["title"] or "cleared" in call["title"].lower()
    assert str(call["level"]).endswith("INFO") or "INFO" in str(call["level"])
    f = call["fields"]
    assert "quoting a song lyric" in f["AI důvod"]


def test_slur_ai_unavailable_routes_to_review_no_action(monkeypatch):
    # AI raises (unavailable) -> NO blind regex action; candidate goes to review.
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False, raise_exc=RuntimeError("groq down"))
    s = _fresh_service()
    msg = _FakeMessage("ty seš negr", mid=802)

    asyncio.run(s.on_message(msg))

    assert s.executed == [], "must NOT punish from regex when AI is unavailable"
    # It must be queued for manual review.
    assert len(s.review_queue) == 1
    # And a "ke kontrole (AI nedostupná)" log emitted (not CRITICAL action).
    titles = " ".join(c.get("title", "") for c in s.embed_logger.calls)
    assert "ke kontrole" in titles.lower() or "kontrole" in titles.lower()


def test_slur_ai_budget_exhausted_routes_to_review(monkeypatch):
    # Budget exhausted -> AI not called -> review fallback, no action.
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False)  # would confirm, but won't be called
    s = _fresh_service()
    s.config["limits"]["daily_ai_limit"] = 0  # force budget exhausted
    s.ai_calls_today = 0
    msg = _FakeMessage("ty seš negr", mid=803)

    asyncio.run(s.on_message(msg))

    assert s.executed == []
    assert len(s.review_queue) == 1


def test_hard_slur_act_without_ai_flag_enforces(monkeypatch):
    # Opt-in: hard_slur_act_without_ai=true -> enforce on hard slur even when AI fails.
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False, raise_exc=RuntimeError("down"))
    s = _fresh_service()
    s.config.setdefault("ai_moderation", {})["hard_slur_act_without_ai"] = True
    msg = _FakeMessage("ty seš negr", mid=804)

    asyncio.run(s.on_message(msg))

    assert s.executed, "opt-in flag must enforce on hard slur without AI"
    assert s.executed[0].startswith("timeout:")


def test_slur_cleared_by_ai_does_not_ping_in_log(monkeypatch):
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=True, severity="low", confidence=0.1)
    s = _fresh_service()
    msg = _FakeMessage("@everyone diskuze o slově nigga v rapu")
    asyncio.run(s.on_message(msg))
    assert s.embed_logger.calls
    f = s.embed_logger.calls[0]["fields"]
    assert "@everyone" not in f["Zpráva"]


def test_confirmed_slur_with_everyone_does_not_ping_in_log(monkeypatch):
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False, severity="high", confidence=0.95)
    s = _fresh_service()
    msg = _FakeMessage("@everyone you are a faggot nigga")
    asyncio.run(s.on_message(msg))
    incidents = [c for c in s.embed_logger.calls if c.get("fields", {}).get("Zpráva")]
    assert incidents
    f = incidents[-1]["fields"]
    # The raw @everyone must be broken up so the log can't ping.
    assert "@everyone" not in f["Zpráva"]


def test_hard_slur_from_admin_is_audited_no_ai_no_action(monkeypatch):
    # Exempt admin trips the pre-filter: NO AI call, NO action, but audited.
    import asyncio

    called = {"ai": False}

    import bot.services.smart_moderation_service as mod

    async def _fake(content):
        called["ai"] = True
        return {
            "is_appropriate": False,
            "severity": "high",
            "confidence": 0.99,
            "categories": ["hate"],
            "violations": ["hate"],
            "reason": "x",
            "language": "cs",
        }

    monkeypatch.setattr(mod, "moderate_message", _fake)

    s = _fresh_service()
    admin = _FakeAuthor(uid=42, admin=True, name="Admin#0001")
    msg = _FakeMessage("such a faggot nigga", author=admin)

    asyncio.run(s.on_message(msg))

    # No enforcement, no AI spent on an exempt author.
    assert s.executed == []
    assert called["ai"] is False
    assert "42" not in s.user_warnings or s.user_warnings.get("42") in (None, [])
    # But the detection WAS logged, with a skip reason in the Akce field.
    assert len(s.embed_logger.calls) == 1
    f = s.embed_logger.calls[0]["fields"]
    assert "administrátor" in f["Akce"].lower()
    assert "faggot" in f["Zpráva"]
    assert "Admin#0001" in f["Uživatel"]
    assert "hate_detected" in f["Kategorie/Porušení"]


def test_hard_slur_in_whitelisted_channel_is_audited_with_skip_reason(monkeypatch):
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False)  # must not be called
    s = _fresh_service()
    wl_id = s.config.get("whitelisted_channels", [0])[0]
    ch = _FakeChannel(cid=wl_id, name="vip")
    msg = _FakeMessage("negr", channel=ch)

    asyncio.run(s.on_message(msg))

    assert s.executed == []
    assert len(s.embed_logger.calls) == 1
    f = s.embed_logger.calls[0]["fields"]
    assert "whitelisted kanál" in f["Akce"].lower()


def _spam_burst(service, *, author, channel, count=None, base_mid=900):
    """Drive `count` distinct messages from one author through on_message.

    Messages are >= min_message_length and all different, so neither the
    duplicate-spam nor the cross-channel path can steal the trigger — only the
    10-second rate limiter can fire. Returns the list of sent messages.
    """
    import asyncio

    if count is None:
        count = service.config["limits"]["max_messages_per_10s"] + 1
    sent = []
    for i in range(count):
        msg = _FakeMessage(
            f"zprava cislo {i} o vcerejsim cviceni",
            author=author,
            channel=channel,
            mid=base_mid + i,
        )
        asyncio.run(service.on_message(msg))
        sent.append(msg)
    return sent


def test_real_rate_limiter_trips_on_a_burst_and_punishes(monkeypatch):
    """The REAL _check_rate_limiting must trip on a real burst and enforce.

    This is the enforcement half of the pair; the dry-run test below asserts
    that the very same burst does nothing when shadow mode is on. Without this
    test, "nothing happened in dry-run" would prove nothing at all.

    Note the rate-limit path deliberately bypasses _execute_action (it acts
    inline in _handle_message_spam), so s.executed stays empty here — the
    assertions are on the Discord fakes.
    """
    called = {"ai": False}
    import bot.services.smart_moderation_service as mod

    async def _fake(content):
        called["ai"] = True
        return {
            "is_appropriate": True,
            "severity": "low",
            "confidence": 0.0,
            "categories": [],
            "violations": [],
            "reason": "",
            "language": "cs",
        }

    monkeypatch.setattr(mod, "moderate_message", _fake)

    s = _fresh_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=555_000_001)
    channel = _FakeChannel(cid=424_242, name="general")

    sent = _spam_burst(s, author=author, channel=channel)

    timeouts = [c for c in author.calls if c[0] == "timeout"]
    assert timeouts, "the real rate limiter must time the spammer out"
    until = timeouts[0][1]
    minutes = (until - datetime.now(UTC)).total_seconds() / 60
    assert 4.5 < minutes < 5.5, f"spam timeout should be ~5 minutes, got {minutes}"
    assert sent[-1].deleted is True, "the offending message must be deleted"
    assert any("slow down" in (t or "").lower() for t in channel.sent)
    # Messages below the limit must not be touched.
    assert not any(m.deleted for m in sent[:-1])
    assert called["ai"] is False, "behavioural spam must NOT spend an AI call"


def test_message_spam_in_dry_run_deletes_nothing_and_mutes_nobody(monkeypatch):
    """Shadow mode must actually be shadow mode on the rate-limit path.

    The dry-run gate in _handle_message_spam was missing: /modconfig reported
    dry_run_effective=True while this path — by far the most frequently hit —
    still deleted messages and handed out real 5-minute mutes. This test locks
    the gate in place.
    """
    import bot.services.smart_moderation_service as mod

    async def _fake(content):  # pragma: no cover - must never be reached
        raise AssertionError("AI must not be called for behavioural spam")

    monkeypatch.setattr(mod, "moderate_message", _fake)

    s = _fresh_service()
    s.set_dry_run(True)
    author = _FakeAuthor(uid=555_000_002)
    channel = _FakeChannel(cid=424_243, name="general")

    sent = _spam_burst(s, author=author, channel=channel, base_mid=950)

    assert author.calls == [], "dry-run must not timeout anyone"
    assert not any(m.deleted for m in sent), "dry-run must not delete messages"
    assert channel.sent == [], "dry-run must not nag the channel either"
    # ...but the detection is still reported, flagged as dry-run.
    titles = [c.get("title", "") for c in s.embed_logger.calls]
    assert any("dry-run" in t.lower() for t in titles), titles


def test_rate_limiter_stays_quiet_below_the_limit():
    """A burst that stops one message short of the limit must not punish."""
    s = _fresh_service()
    s.set_dry_run(False)
    author = _FakeAuthor(uid=555_000_003)
    channel = _FakeChannel(cid=424_244, name="general")
    limit = s.config["limits"]["max_messages_per_10s"]

    sent = _spam_burst(s, author=author, channel=channel, count=limit, base_mid=980)

    assert author.calls == []
    assert not any(m.deleted for m in sent)


# --------------------------------------------------------------------------- #
# Daily AI budget: lazy date rollover + review-queue pruning (memory/state)
# --------------------------------------------------------------------------- #


def test_ai_daily_counter_resets_on_date_rollover():
    from datetime import date
    from datetime import timedelta as _td

    s = SmartModerationService()
    s.ai_calls_today = 500
    s._ai_calls_date = date.today() - _td(days=1)

    s._check_ai_daily_rollover()

    assert s.ai_calls_today == 0
    assert s._ai_calls_date == date.today()


def test_ai_daily_counter_not_reset_same_day():
    s = SmartModerationService()
    s.ai_calls_today = 42

    s._check_ai_daily_rollover()

    assert s.ai_calls_today == 42


def test_exhausted_budget_recovers_next_day(monkeypatch):
    # The real bug: budget exhausted yesterday must NOT keep AI moderation off
    # today. on_message's budget guard goes through the lazy rollover.
    import asyncio
    from datetime import date
    from datetime import timedelta as _td

    called = {"ai": 0}
    import bot.services.smart_moderation_service as mod

    async def _fake(content):
        called["ai"] += 1
        return {
            "is_appropriate": True,
            "severity": "low",
            "confidence": 0.9,
            "categories": [],
            "violations": [],
            "reason": "",
            "language": "cs",
        }

    monkeypatch.setattr(mod, "moderate_message", _fake)

    s = _fresh_service()
    # Exhausted "yesterday"
    s.ai_calls_today = s.config.get("limits", {}).get("daily_ai_limit", 500)
    s._ai_calls_date = date.today() - _td(days=1)

    msg = _FakeMessage("negr", mid=902)  # candidate -> wants an AI call
    asyncio.run(s.on_message(msg))

    assert called["ai"] == 1, "AI budget must roll over to the new day"
    assert s.ai_calls_today == 1  # plain increment, no clamp weirdness


def test_reset_daily_limits_also_resets_date():
    from datetime import date
    from datetime import timedelta as _td

    s = SmartModerationService()
    s.ai_calls_today = 100
    s._ai_calls_date = date.today() - _td(days=3)

    s.reset_daily_limits()

    assert s.ai_calls_today == 0
    assert s._ai_calls_date == date.today()


def _review_item(status, age_days, mid=1):
    from datetime import UTC, datetime
    from datetime import timedelta as _td

    return {
        "message_id": mid,
        "channel_id": 1,
        "author_id": 2,
        "content": "x" * 100,
        "violations": ["test"],
        "suspicion_score": 5,
        "timestamp": datetime.now(UTC) - _td(days=age_days),
        "status": status,
    }


def test_prune_review_queue_drops_old_processed_keeps_pending():
    from datetime import UTC, datetime
    from datetime import timedelta as _td

    s = SmartModerationService()
    cutoff = datetime.now(UTC) - _td(days=90)
    s.review_queue = [
        _review_item("pending", 200, mid=1),  # old but pending -> kept
        _review_item("approved", 200, mid=2),  # old + processed -> dropped
        _review_item("removed", 91, mid=3),  # old + processed -> dropped
        _review_item("approved", 1, mid=4),  # recent processed -> kept
        _review_item("pending", 0, mid=5),  # recent pending -> kept
    ]

    removed = s._prune_review_queue(cutoff)

    assert removed == 2
    kept_ids = [i["message_id"] for i in s.review_queue]
    assert kept_ids == [1, 4, 5]


def test_prune_review_queue_caps_size_keeps_newest():
    from datetime import UTC, datetime
    from datetime import timedelta as _td

    s = SmartModerationService()
    s.config.setdefault("review_queues", {})["max_size"] = 3
    cutoff = datetime.now(UTC) - _td(days=90)
    s.review_queue = [_review_item("pending", 0, mid=i) for i in range(10)]

    removed = s._prune_review_queue(cutoff)

    assert removed == 7
    assert [i["message_id"] for i in s.review_queue] == [7, 8, 9]


def test_zachyceni_bez_akce_jde_jen_na_web(monkeypatch):
    """
    A detection with no follow-up action is still audited, but not to Discord.

    The level is computed from severity before it is known that the user or
    channel is exempt from automoderation. "High" therefore went out as ERROR and
    passed every profile; within ten minutes the same slur was printed to the log
    channel three more times without anything being done about it. An exemption
    is deliberate configuration; a bot doing what it was told is not news.
    """
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False)
    s = _fresh_service()
    wl_id = s.config.get("whitelisted_channels", [0])[0]
    msg = _FakeMessage("negr", channel=_FakeChannel(cid=wl_id, name="vip"))

    asyncio.run(s.on_message(msg))

    assert s.executed == []
    assert len(s.embed_logger.calls) == 1
    zaznam = s.embed_logger.calls[0]
    assert zaznam["jen_web"] is True, "vyňaté zachycení nemá chodit do Discordu"
    assert "whitelisted" in zaznam["fields"]["Akce"].lower(), "audit ale zůstává"


def test_skutecny_zasah_do_discordu_chodi(monkeypatch):
    """The other side: when action is actually taken, moderators should see it."""
    import asyncio

    _set_ai_verdict(monkeypatch, is_appropriate=False)
    s = _fresh_service()
    msg = _FakeMessage("negr", channel=_FakeChannel(cid=999_111, name="general"))

    asyncio.run(s.on_message(msg))

    zasahy = [c for c in s.embed_logger.calls if not c["jen_web"]]
    assert zasahy, "zásah musí být vidět v Discordu"
