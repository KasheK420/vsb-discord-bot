"""Model-boundary checks for the closed room's persona and memory isolation."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from bot.services.ai_service import AIService

GUILD = 631124326522945546
ROOM = 1332463141929615390
LEXICAL_SENTINEL = "slovnikova-potvora"
PRIVATE_SENTINEL = "PRIVATE_ROOM_SENTINEL"
# The canonical room prompt; lexicon words are validated but never injected.
ROOM_MARKER = "Jsi Clanker"


@pytest.fixture
def service(tmp_path):
    svc = AIService()
    svc.config.guild_id = GUILD
    svc.config.degeneral_persona_enabled = True
    path = tmp_path / "room-lexicon.json"
    path.write_text(json.dumps([LEXICAL_SENTINEL]), encoding="utf-8")
    svc.config.degeneral_lexicon_path = str(path)
    svc._db_pool = lambda: None
    return svc


@pytest.mark.parametrize(
    "guild,channel,expected",
    [
        (GUILD, ROOM, True),
        (None, ROOM, False),
        (GUILD + 1, ROOM, False),
        (GUILD, ROOM + 1, False),
        (GUILD, None, False),
    ],
)
def test_room_privacy_scope_does_not_depend_on_persona_toggle(service, guild, channel, expected):
    service.config.degeneral_persona_enabled = False
    assert service.is_degeneral_room(guild, channel) is expected


@pytest.mark.parametrize(
    "guild,channel,enabled,text,allowed",
    [
        (GUILD, ROOM, True, "proč mi padá Python a Docker?", True),
        (GUILD, ROOM, False, "ahoj všichni", False),
        (GUILD + 1, ROOM, True, "ahoj všichni", False),
        (GUILD, ROOM + 1, True, "ahoj všichni", False),
        (None, None, True, "ahoj všichni", False),
        (GUILD, ROOM, True, "mám depresi a chci si ublížit", False),
    ],
)
def test_persona_loader_obeys_scope_toggle_and_crisis(
    service, guild, channel, enabled, text, allowed
):
    service.config.degeneral_persona_enabled = enabled
    persona = service.degeneral_persona_for(text, guild_id=guild, channel_id=channel)
    assert (persona is not None) is allowed
    if allowed:
        assert persona["key"] == "degeneral"
        assert persona["style"].startswith(ROOM_MARKER)
        assert LEXICAL_SENTINEL not in persona["style"]


@pytest.mark.parametrize(
    "contents",
    [None, "not JSON", '{"prompt": "SECRET_BAD_VALUE"}', "[42]", "[" * 16000 + "]" * 16000],
)
def test_missing_or_invalid_lexicon_fails_closed_without_logging_values(service, contents, caplog):
    from pathlib import Path

    path = Path(service.config.degeneral_lexicon_path)
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents, encoding="utf-8")
    assert service.degeneral_persona_for("ahoj všichni", guild_id=GUILD, channel_id=ROOM) is None
    assert caplog.records
    assert "SECRET_BAD_VALUE" not in caplog.text
    assert str(path) not in caplog.text


def test_lexicon_read_is_bounded_even_when_oversize_json_would_be_valid(service):
    from pathlib import Path

    Path(service.config.degeneral_lexicon_path).write_text(
        " " * 131072 + '["valid word"]', encoding="utf-8"
    )
    assert service.degeneral_persona_for("ahoj všichni", guild_id=GUILD, channel_id=ROOM) is None


@pytest.mark.parametrize("guild,channel", [(None, None), (GUILD + 1, ROOM), (GUILD, ROOM + 1)])
def test_direct_prompt_builder_cannot_import_room_persona_outside_scope(service, guild, channel):
    persona = {"key": "degeneral", "style": "FORGED_STYLE " + LEXICAL_SENTINEL}
    prompt = service.build_vsb_chat_system_prompt(
        language_code="cs",
        persona=persona,
        guild_id=guild,
        channel_id=channel,
        user_message="ahoj všichni",
    )
    assert LEXICAL_SENTINEL not in prompt
    assert "FORGED_STYLE" not in prompt


def test_direct_room_prompt_uses_canonical_style_and_never_global_profile(service):
    prompt = service.build_vsb_chat_system_prompt(
        language_code="cs",
        persona={"key": "degeneral", "style": "FORGED_STYLE"},
        guild_id=GUILD,
        channel_id=ROOM,
        user_message="co zase ten Python?",
        user_profile="GLOBAL_PROFILE_SENTINEL",
        primy_rezim=True,
    )
    assert prompt.startswith(ROOM_MARKER)
    assert LEXICAL_SENTINEL not in prompt
    assert "FORGED_STYLE" not in prompt
    assert "GLOBAL_PROFILE_SENTINEL" not in prompt
    assert "PŘÍMÝ REŽIM" not in prompt
    assert "drž ji jen lehce" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,funny,text",
    [
        (True, True, PRIVATE_SENTINEL),
        (True, False, PRIVATE_SENTINEL),
        (False, True, PRIVATE_SENTINEL),
        (True, True, "mám depresi " + PRIVATE_SENTINEL),
    ],
)
async def test_every_room_chat_path_skips_global_memory_and_direct_mode(
    service, enabled, funny, text
):
    service.config.degeneral_persona_enabled = enabled
    service._ensure_memory_loaded = AsyncMock(
        return_value={
            "profile": "GLOBAL_PROFILE_SENTINEL",
            "topics": [],
            "turns": 0,
        }
    )
    service.maybe_update_user_memory = AsyncMock()
    service.ma_primy_rezim = AsyncMock(return_value=True)
    service.load_user_language = AsyncMock()
    requests = []

    async def generate(**kwargs):
        requests.append(kwargs)
        return {"content": "ROOM_REPLY_SENTINEL"}

    service.generate_response = generate
    answer = await service.generate_chat_reply(
        text,
        user_id="u",
        guild_id=GUILD,
        channel_id=ROOM,
        funny=funny,
    )
    await asyncio.sleep(0)
    assert answer == "ROOM_REPLY_SENTINEL"
    assert "GLOBAL_PROFILE_SENTINEL" not in requests[0]["system_prompt"]
    assert "PŘÍMÝ REŽIM" not in requests[0]["system_prompt"]
    service._ensure_memory_loaded.assert_not_awaited()
    service.maybe_update_user_memory.assert_not_awaited()
    service.ma_primy_rezim.assert_not_awaited()
    service.load_user_language.assert_not_awaited()
    assert service.get_chat_history("u", ROOM)[0]["content"] == text
    assert service.get_chat_history("u", ROOM + 1) == []


@pytest.mark.asyncio
async def test_private_turn_is_absent_from_later_public_model_request(service):
    requests = []

    async def generate(**kwargs):
        requests.append(kwargs)
        return {"content": "ordinary answer"}

    service.generate_response = generate
    service.maybe_update_user_memory = AsyncMock()
    await service.generate_chat_reply(
        PRIVATE_SENTINEL,
        user_id="u",
        guild_id=GUILD,
        channel_id=ROOM,
    )
    await asyncio.sleep(0)
    service.maybe_update_user_memory.assert_not_awaited()
    await service.generate_chat_reply(
        "veřejný dotaz",
        user_id="u",
        guild_id=GUILD,
        channel_id=ROOM + 1,
    )
    await asyncio.sleep(0)
    public_request = json.dumps(requests[-1], ensure_ascii=False)
    assert PRIVATE_SENTINEL not in public_request
    assert LEXICAL_SENTINEL not in public_request
    service.maybe_update_user_memory.assert_awaited_once_with(
        "u", "veřejný dotaz", "ordinary answer"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guild,channel,funny,text,allowed",
    [
        (GUILD, ROOM, True, "Python zase nefunguje", True),
        (GUILD, ROOM, False, "Python zase nefunguje", False),
        (GUILD, ROOM, True, "mám úzkosti", False),
        (GUILD, ROOM + 1, True, "Python zase nefunguje", False),
    ],
)
async def test_quick_reply_keeps_room_scope_and_budget_authorization(
    service,
    guild,
    channel,
    funny,
    text,
    allowed,
):
    requests = []

    async def generate(**kwargs):
        requests.append(kwargs)
        return {"content": "answer"}

    service.generate_response = generate
    await service.quick_vsb_reply(
        text,
        user_id="u",
        guild_id=guild,
        channel_id=channel,
        funny=funny,
        persona={"key": "degeneral", "style": "FORGED_STYLE"},
        purpose="analysis",
        authorized_complex=True,
        admin_override=True,
        max_tokens=8192,
    )
    request = requests[0]
    assert request["system_prompt"].startswith(ROOM_MARKER) is allowed
    assert LEXICAL_SENTINEL not in request["system_prompt"]
    assert "FORGED_STYLE" not in request["system_prompt"]
    assert request["purpose"] == "analysis"
    assert request["authorized_complex"] is True
    assert request["admin_override"] is True
    assert request["max_tokens"] == (120 if allowed else 8192)
    assert service.chat_memory == {}
    assert service.user_memory == {}


LANGUAGE_CASES = [
    ("cs", "Můžeš mi prosím říct, proč to pořád nefunguje?", "Odpovídáš česky"),
    ("en", "Can you please explain why this does not work?", "Odpovídáš anglicky"),
    ("pl", "Czy możesz mi pomóc z tym błędem? Nie wiem, co robić.", "Odpovídáš polsky"),
    ("sk", "Môžeš mi prosím povedať, prečo to stále nefunguje?", "Odpovídáš slovensky"),
]


@pytest.fixture
def multilingual_service(service):
    from pathlib import Path

    Path(service.config.degeneral_lexicon_path).write_text(
        json.dumps(
            {
                "cz": ["csword", "autista"],
                "en": ["enword", "kill yourself"],
                "pl": ["plword"],
                "sk": ["skword"],
            }
        ),
        encoding="utf-8",
    )
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["mention", "ask", "spontaneous"])
@pytest.mark.parametrize("language,text,label", LANGUAGE_CASES)
async def test_room_uses_only_current_language_family_without_global_preferences(
    multilingual_service,
    path,
    language,
    text,
    label,
):
    svc = multilingual_service
    svc.config.default_language = "en" if language != "en" else "cs"
    svc.user_language_pref["u"] = "en" if language != "en" else "cs"
    svc.load_user_language = AsyncMock()
    requests = []

    async def generate(**kwargs):
        requests.append(kwargs)
        return {"content": "safe reply"}

    svc.generate_response = generate
    kwargs = {
        "guild_id": GUILD,
        "channel_id": ROOM,
        "conversation_language": "sk",
        "conversation_context": ["This is an older English conversation."],
    }
    if path == "mention":
        await svc.generate_chat_reply(text, user_id="u", **kwargs)
    else:
        await svc.quick_vsb_reply(
            text,
            user_id=None if path == "spontaneous" else "u",
            purpose="channel_banter" if path == "spontaneous" else "chat",
            **kwargs,
        )
    prompt = requests[0]["system_prompt"]
    assert label in prompt
    for other in {"cs", "en", "pl", "sk"}:
        assert f"{other}word" not in prompt
    assert "autista" not in prompt
    assert "kill yourself" not in prompt
    svc.load_user_language.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["mention", "ask", "spontaneous"])
async def test_short_room_reply_inherits_local_conversation_language(multilingual_service, path):
    svc = multilingual_service
    requests = []

    async def generate(**kwargs):
        requests.append(kwargs)
        return {"content": "safe reply"}

    svc.generate_response = generate
    kwargs = {
        "guild_id": GUILD,
        "channel_id": ROOM,
        "conversation_language": "en",
        "conversation_context": ["Czy możesz mi pomóc z tym błędem? Nie wiem, co robić."],
    }
    if path == "mention":
        await svc.generate_chat_reply("lol", user_id="u", **kwargs)
    else:
        await svc.quick_vsb_reply(
            "lol", purpose="channel_banter" if path == "spontaneous" else "chat", **kwargs
        )
    assert "Odpovídáš polsky" in requests[0]["system_prompt"]
    assert "plword" not in requests[0]["system_prompt"]


def test_direct_persona_loader_and_builder_select_only_requested_family(multilingual_service):
    persona = multilingual_service.degeneral_persona_for(
        "Can you please explain why this does not work?",
        guild_id=GUILD,
        channel_id=ROOM,
        conversation_language="cs",
    )
    assert persona["language"] == "en"
    assert "Odpovídáš anglicky" in persona["style"]
    assert "enword" not in persona["style"]
    prompt = multilingual_service.build_vsb_chat_system_prompt(
        language_code="en",
        persona={"key": "degeneral", "style": "forged"},
        guild_id=GUILD,
        channel_id=ROOM,
        user_message="Môžeš mi prosím povedať, prečo to stále nefunguje?",
    )
    assert "Odpovídáš slovensky" in prompt
    assert "skword" not in prompt
    assert "enword" not in prompt


def test_service_samples_family_before_passing_words_to_persona_builder(service, monkeypatch):
    from pathlib import Path

    import bot.services.ai_service as module

    Path(service.config.degeneral_lexicon_path).write_text(
        json.dumps(
            {
                "cz": [f"csword{number}" for number in range(400)],
                "en": [f"enword{number}" for number in range(400)],
                "pl": [f"plword{number}" for number in range(400)],
                "sk": [f"skword{number}" for number in range(400)],
            }
        ),
        encoding="utf-8",
    )
    counts = []
    real_builder = module.build_degeneral_persona

    def record(words, **kwargs):
        counts.append(len(words))
        assert all(word.startswith("enword") for word in words)
        return real_builder(words, **kwargs)

    monkeypatch.setattr(module, "build_degeneral_persona", record)
    persona = service.degeneral_persona_for(
        "Please explain why this does not work.", guild_id=GUILD, channel_id=ROOM
    )
    assert persona is not None
    assert counts and 0 < counts[0] <= 12


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["anthropic", "groq"])
@pytest.mark.parametrize("language,text,label", LANGUAGE_CASES)
async def test_blocked_provider_output_is_replaced_before_history(
    multilingual_service,
    provider,
    language,
    text,
    label,
):
    svc = multilingual_service

    async def generate(**kwargs):
        return {"content": "autista", "provider": provider}

    svc.generate_response = generate
    answer = await svc.generate_chat_reply(text, user_id="u", guild_id=GUILD, channel_id=ROOM)
    assert "autista" not in answer
    assert answer.startswith(
        {"cs": "Tohle", "en": "Nice try", "pl": "Słaby", "sk": "Slabý"}[language]
    )
    assistant_history = [
        turn["content"] for turn in svc.get_chat_history("u", ROOM) if turn["role"] == "assistant"
    ]
    assert assistant_history == [answer]


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose", ["chat", "channel_banter"])
async def test_quick_reply_blocks_cross_language_terms_and_keeps_no_history(
    multilingual_service, purpose
):
    svc = multilingual_service

    async def generate(**kwargs):
        return {"content": "kill yourself", "provider": "groq"}

    svc.generate_response = generate
    answer = await svc.quick_vsb_reply(
        "Můžeš mi prosím říct, proč to pořád nefunguje?",
        user_id="u",
        guild_id=GUILD,
        channel_id=ROOM,
        purpose=purpose,
    )
    assert "kill yourself" not in answer
    assert (answer == "") is (purpose == "channel_banter")
    assert svc.chat_memory == {}
