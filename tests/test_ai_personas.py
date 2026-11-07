"""Natural reply styles: safe rotation, explicit roast, retired roleplay aliases."""

import pytest

from bot.services.ai_service import AIService


@pytest.fixture
def svc():
    return AIService()


def test_random_style_never_selects_opt_in_roast_or_retired_roleplay(svc, monkeypatch):
    seen = []

    def choose(options):
        seen.extend(p["key"] for p in options)
        return options[0]

    monkeypatch.setattr("bot.services.ai_service.random.choice", choose)
    svc.choose_persona()
    assert seen
    assert set(seen) <= {"classmate", "dry", "concise", "debugger"}
    assert "roast" not in seen


@pytest.mark.parametrize("key", ["pirate", "Sarcastic Pirate", "grandma", "bard", "unknown"])
def test_retired_or_unknown_explicit_style_falls_back_to_classmate(svc, key):
    assert svc.choose_persona(key)["key"] == "classmate"


def test_explicit_roast_can_be_selected_without_entering_random_rotation(svc):
    assert svc.choose_persona("roast")["key"] == "roast"


@pytest.mark.parametrize(
    "text",
    [
        "hele kde se dá sehnat piko?",
        "co si myslíš o drogách obecně",
        "dáme joint?",
        "PERVITIN je problém",
        "wagwan bruv, jak se vede",
        "grime je nejlepší žánr innit",
        "jak funguje rekurze v Pythonu?",
        "",
        None,
    ],
)
def test_topic_does_not_force_a_caricature(svc, text):
    assert svc.match_topic_persona(text) is None


def test_custom_rotation_cannot_reintroduce_retired_roleplay_or_roast(svc):
    svc.personas = [
        {"key": "pirate", "name": "Pirate", "style": "arr"},
        {"key": "roast", "name": "Roast", "style": "insult"},
    ]
    assert svc.choose_persona()["key"] == "classmate"
