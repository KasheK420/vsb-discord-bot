"""
Unit tests for the GIF / web-search intent feature.

Covers:
- AIService.classify_chat_intent: JSON parsing (gif/web/chat), clean query
  extraction, robustness to code fences / junk, budget-aware fallback.
- _parse_intent_json static helper edge cases.
- ai.py trigger heuristic (_has_intent_trigger).
- search_service: DDG and Wikipedia parsing + search_web flow with mocked
  aiohttp (no real network).
- Tenor client call shape (mocked _get).

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_search_intent.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import AIService  # noqa: E402
from bot.services import search_service  # noqa: E402
from bot.services.tenor_service import TenorClient  # noqa: E402
from bot.cogs.ai import _has_intent_trigger  # noqa: E402


@pytest.fixture
def svc():
    s = AIService()
    s.groq_api_key = "test-key"
    return s


# --------------------------------------------------------------------------- #
# _parse_intent_json (pure)
# --------------------------------------------------------------------------- #


def test_parse_intent_gif():
    out = AIService._parse_intent_json('{"action":"gif","query":"HALL"}')
    assert out == {"action": "gif", "query": "HALL"}


def test_parse_intent_web():
    out = AIService._parse_intent_json('{"action":"web","query":"HALL"}')
    assert out == {"action": "web", "query": "HALL"}


def test_parse_intent_chat():
    out = AIService._parse_intent_json('{"action":"chat","query":""}')
    assert out == {"action": "chat", "query": ""}


def test_parse_intent_strips_code_fence():
    raw = '```json\n{"action":"gif","query":"kočka"}\n```'
    assert AIService._parse_intent_json(raw) == {"action": "gif", "query": "kočka"}


def test_parse_intent_extracts_object_from_prose():
    raw = 'Here you go: {"action":"web","query":"Ostrava"} hope it helps'
    assert AIService._parse_intent_json(raw) == {"action": "web", "query": "Ostrava"}


def test_parse_intent_invalid_json_falls_back_to_chat():
    assert AIService._parse_intent_json("not json at all") == {
        "action": "chat",
        "query": "",
    }


def test_parse_intent_unknown_action_falls_back_to_chat():
    out = AIService._parse_intent_json('{"action":"dance","query":"x"}')
    assert out == {"action": "chat", "query": "x"}


def test_parse_intent_gif_without_query_degrades_to_chat():
    out = AIService._parse_intent_json('{"action":"gif","query":""}')
    assert out == {"action": "chat", "query": ""}


def test_parse_intent_empty_string():
    assert AIService._parse_intent_json("") == {"action": "chat", "query": ""}


# --------------------------------------------------------------------------- #
# classify_chat_intent (mocked quick_prompt — one AI call)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_classify_intent_gif_extracts_query(svc, monkeypatch):
    captured = {}

    async def fake_quick_prompt(**kwargs):
        captured.update(kwargs)
        return '{"action":"gif","query":"HALL"}'

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("najdi mi gif pro slovo HALL")
    assert out == {"action": "gif", "query": "HALL"}
    # Cheap call: low max_tokens, temperature 0, purpose=intent.
    assert captured["max_tokens"] <= 80
    assert captured["temperature"] == 0.0
    assert captured["purpose"] == "intent"


@pytest.mark.asyncio
async def test_classify_intent_web(svc, monkeypatch):
    async def fake_quick_prompt(**kwargs):
        return '{"action":"web","query":"HALL"}'

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("vyhledej co je HALL")
    assert out == {"action": "web", "query": "HALL"}


@pytest.mark.asyncio
async def test_classify_intent_chat(svc, monkeypatch):
    async def fake_quick_prompt(**kwargs):
        return '{"action":"chat","query":""}'

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("jak se máš?")
    assert out == {"action": "chat", "query": ""}


@pytest.mark.asyncio
async def test_classify_intent_empty_text_no_ai_call(svc, monkeypatch):
    called = {"n": 0}

    async def fake_quick_prompt(**kwargs):
        called["n"] += 1
        return '{"action":"gif","query":"x"}'

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("   ")
    assert out == {"action": "chat", "query": ""}
    assert called["n"] == 0  # no AI call for empty input


@pytest.mark.asyncio
async def test_classify_intent_budget_exceeded_falls_back(svc, monkeypatch):
    from bot.services.ai_service import BudgetExceededError

    async def fake_quick_prompt(**kwargs):
        raise BudgetExceededError("over budget")

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("najdi gif kočka")
    assert out == {"action": "chat", "query": ""}


@pytest.mark.asyncio
async def test_classify_intent_generic_error_falls_back(svc, monkeypatch):
    async def fake_quick_prompt(**kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(svc, "quick_prompt", fake_quick_prompt)
    out = await svc.classify_chat_intent("vyhledej co je HALL")
    assert out == {"action": "chat", "query": ""}


# --------------------------------------------------------------------------- #
# Trigger heuristic
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "najdi mi gif pro slovo HALL",
        "pošli gif kočka",
        "vyhledej co je HALL",
        "co je rekurze",
        "kdo je Linus Torvalds",
        "search for something",
        "hoď gif",
    ],
)
def test_trigger_matches(text):
    assert _has_intent_trigger(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "jak se máš dnes?",
        "díky moc kámo",
        "ahoj boti",
        "",
    ],
)
def test_trigger_no_match(text):
    assert _has_intent_trigger(text) is False


# --------------------------------------------------------------------------- #
# search_service parsing (pure helpers)
# --------------------------------------------------------------------------- #


def test_parse_ddg_with_abstract():
    data = {
        "AbstractText": "Ostrava is a city in the Czech Republic.",
        "Heading": "Ostrava",
        "AbstractURL": "https://duckduckgo.com/Ostrava",
    }
    out = search_service._parse_ddg(data, "Ostrava")
    assert out == {
        "title": "Ostrava",
        "summary": "Ostrava is a city in the Czech Republic.",
        "url": "https://duckduckgo.com/Ostrava",
    }


def test_parse_ddg_empty_returns_none():
    assert search_service._parse_ddg({"AbstractText": ""}, "x") is None
    assert search_service._parse_ddg({}, "x") is None


def test_parse_wiki_with_extract():
    data = {
        "title": "Rekurze",
        "extract": "Rekurze je technika, kdy se funkce volá sama.",
        "content_urls": {"desktop": {"page": "https://cs.wikipedia.org/wiki/Rekurze"}},
    }
    out = search_service._parse_wiki(data)
    assert out["title"] == "Rekurze"
    assert "funkce" in out["summary"]
    assert out["url"] == "https://cs.wikipedia.org/wiki/Rekurze"


def test_parse_wiki_disambiguation_returns_none():
    assert search_service._parse_wiki({"type": "disambiguation", "extract": "x"}) is None


def test_parse_wiki_empty_returns_none():
    assert search_service._parse_wiki({"extract": ""}) is None


# --------------------------------------------------------------------------- #
# search_web flow with mocked aiohttp
# --------------------------------------------------------------------------- #


class _FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    """Returns queued responses in order of GET calls."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self._responses:
            status, payload = self._responses.pop(0)
        else:
            status, payload = 404, {}
        return _FakeResp(status, payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _patch_session(monkeypatch, session):
    monkeypatch.setattr(
        search_service.aiohttp, "ClientSession", lambda *a, **k: session
    )


@pytest.mark.asyncio
async def test_search_web_ddg_hit(monkeypatch):
    session = _FakeSession(
        [
            (
                200,
                {
                    "AbstractText": "A football stadium.",
                    "Heading": "HALL",
                    "AbstractURL": "https://example.com/HALL",
                },
            )
        ]
    )
    _patch_session(monkeypatch, session)
    out = await search_service.search_web("HALL")
    assert out["title"] == "HALL"
    assert out["summary"] == "A football stadium."
    # Only DDG called; Wikipedia fallback not needed.
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_search_web_falls_back_to_wikipedia(monkeypatch):
    session = _FakeSession(
        [
            (200, {"AbstractText": ""}),  # DDG empty
            (
                200,
                {
                    "title": "Rekurze",
                    "extract": "Rekurze je technika.",
                    "content_urls": {
                        "desktop": {"page": "https://cs.wikipedia.org/wiki/Rekurze"}
                    },
                },
            ),  # cs wiki hit
        ]
    )
    _patch_session(monkeypatch, session)
    out = await search_service.search_web("Rekurze")
    assert out["title"] == "Rekurze"
    assert out["url"].endswith("/Rekurze")
    assert len(session.calls) == 2  # DDG + cs wiki


@pytest.mark.asyncio
async def test_search_web_tries_en_after_cs(monkeypatch):
    session = _FakeSession(
        [
            (200, {"AbstractText": ""}),  # DDG empty
            (404, {}),  # cs wiki miss
            (
                200,
                {"title": "Recursion", "extract": "Recursion is a method."},
            ),  # en wiki hit
        ]
    )
    _patch_session(monkeypatch, session)
    out = await search_service.search_web("Recursion")
    assert out["title"] == "Recursion"
    assert len(session.calls) == 3


@pytest.mark.asyncio
async def test_search_web_all_empty_returns_none(monkeypatch):
    session = _FakeSession(
        [(200, {"AbstractText": ""}), (404, {}), (404, {})]
    )
    _patch_session(monkeypatch, session)
    out = await search_service.search_web("nonexistent gibberish")
    assert out is None


@pytest.mark.asyncio
async def test_search_web_empty_query_returns_none():
    assert await search_service.search_web("   ") is None


# --------------------------------------------------------------------------- #
# Tenor client call shape (mocked _get)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_tenor_search_returns_gif_urls(monkeypatch):
    client = TenorClient("fake-key", locale="cs_CZ")
    captured = {}

    async def fake_get(path, params):
        captured["path"] = path
        captured["params"] = params
        return {
            "results": [
                {"media_formats": {"gif": {"url": "https://t.co/a.gif"}}},
                {"media_formats": {"tinygif": {"url": "https://t.co/b.gif"}}},
            ]
        }

    monkeypatch.setattr(client, "_get", fake_get)
    urls = await client.search_gifs("HALL", randomize=False)
    assert urls == ["https://t.co/a.gif", "https://t.co/b.gif"]
    assert captured["path"] == "/search"
    assert captured["params"]["q"] == "HALL"
    assert captured["params"]["key"] == "fake-key"
    assert captured["params"]["locale"] == "cs_CZ"


@pytest.mark.asyncio
async def test_tenor_best_gif_returns_first(monkeypatch):
    client = TenorClient("fake-key")

    async def fake_get(path, params):
        return {"results": [{"media_formats": {"gif": {"url": "https://t.co/first.gif"}}}]}

    monkeypatch.setattr(client, "_get", fake_get)
    out = await client.best_gif("kočka")
    assert out == "https://t.co/first.gif"


@pytest.mark.asyncio
async def test_tenor_disabled_without_key():
    client = TenorClient("")
    assert client.is_enabled is False
    assert await client.search_gifs("x") == []
