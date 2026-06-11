# Tests for topic-triggered personas (Smažka / Roadman).
#
# Topic personas live OUTSIDE the random fun-persona rotation and are picked
# only when the user's message contains one of their trigger word forms
# (word-boundary, case-insensitive). Serious-message/serious-channel gating
# happens in the cog (use_persona), not here.
import pytest

from bot.services.ai_service import AIService


@pytest.fixture
def svc():
    s = AIService()
    s.groq_api_key = "test-key"
    return s


# ---- matching ----


@pytest.mark.parametrize(
    "text,expected_key",
    [
        ("hele kde se v Ostravě dá sehnat piko?", "smazka"),
        ("co si myslíš o drogách obecně", "smazka"),
        ("PERVITIN je prej problém na kolejích", "smazka"),
        ("dáme joint?", "smazka"),
        ("wagwan bruv, jak se vede", "roadman"),
        ("posloucháš UK drill?", "roadman"),
        ("grime je nejlepší žánr innit", "roadman"),
    ],
)
def test_topic_persona_matches(svc, text, expected_key):
    p = svc.match_topic_persona(text)
    assert p is not None
    assert p["key"] == expected_key


@pytest.mark.parametrize(
    "text",
    [
        "",
        "jak funguje rekurze v Pythonu?",
        # stems must NOT fire on lookalike words (word-boundary matching)
        "kup to v drogerii",  # vs. drogy
        "posekej trávník",  # vs. tráva
        "fetch data from the api",  # vs. fet
        "drilluju algoritmy na zkoušku",  # vs. drill (boundary)
    ],
)
def test_topic_persona_no_false_positives(svc, text):
    assert svc.match_topic_persona(text) is None


def test_topic_persona_none_input(svc):
    assert svc.match_topic_persona(None) is None


# ---- rotation isolation ----


def test_topic_personas_not_in_random_rotation(svc):
    """Random fun rotation must never produce a topic persona on its own."""
    default_keys = {p["key"] for p in svc.get_default_personas()}
    topic_keys = {p["key"] for p in svc.get_topic_personas()}
    assert default_keys.isdisjoint(topic_keys)


# ---- guardrails present in the style prompt ----


def test_smazka_style_has_guardrails(svc):
    style = next(p for p in svc.get_topic_personas() if p["key"] == "smazka")["style"]
    assert "NIKDY" in style  # never recommend/encourage drug use
    assert "odbornou pomoc" in style  # serious asks drop the persona


def test_roadman_style_is_subculture_parody_only(svc):
    style = next(p for p in svc.get_topic_personas() if p["key"] == "roadman")["style"]
    assert "SUBKULTURY" in style
    assert "žádné slury" in style


def test_topic_persona_style_feeds_system_prompt(svc):
    """build_vsb_chat_system_prompt embeds the matched persona's style."""
    persona = svc.match_topic_persona("dáme joint?")
    prompt = svc.build_vsb_chat_system_prompt(language_code="cs", persona=persona)
    assert "smažky" in prompt
