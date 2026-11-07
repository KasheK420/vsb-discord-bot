"""Personal style choices never override serious channel/topic gates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.cogs.ai import AICog
from bot.services.ai_service import AIService


@pytest.fixture
def cog():
    return AICog(SimpleNamespace(config=SimpleNamespace(serious_channel_ids=[12])))


@pytest.mark.parametrize(
    "text",
    [
        "mám úzkosti a nevím co dál",
        "kamarád má závislost",
        "někdo mě šikanuje",
        "mám depresi",
        "co dělat při předávkování",
        "chci si ublížit",
        "panic attack",
        "suicide",
        "řeším sexuální násilí",
    ],
)
def test_sensitive_topic_disables_jokes(cog, text):
    assert cog._looks_serious(text)


@pytest.mark.asyncio
async def test_style_command_applies_only_to_requesting_user_in_this_guild(cog, monkeypatch):
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", AIService)
    interaction = SimpleNamespace(
        guild_id=1,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    await AICog.ai_style.callback(cog, interaction, style="roast")
    assert cog._reply_persona(AIService(), 1, 7)["key"] == "roast"
    assert cog._reply_persona(AIService(), 1, 8) is None
    assert cog._reply_persona(AIService(), 2, 7) is None
    assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
async def test_auto_choice_clears_previous_style(cog):
    interaction = SimpleNamespace(
        guild_id=1,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    await AICog.ai_style.callback(cog, interaction, style="roast")
    await AICog.ai_style.callback(cog, interaction, style="auto")
    assert cog._reply_persona(AIService(), 1, 7) is None


@pytest.mark.asyncio
async def test_invalid_style_cannot_be_stored(cog):
    interaction = SimpleNamespace(
        guild_id=1,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    await AICog.ai_style.callback(cog, interaction, style="pirate")
    assert cog._reply_persona(AIService(), 1, 7) is None


class _Channel:
    id = 20
    mention = "#pokec"

    def __init__(self):
        self.send = AsyncMock()

    def typing(self):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def typing():
            yield

        return typing()

    def history(self, **kwargs):
        async def messages():
            if False:
                yield

        return messages()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "style,text,channel_id,expected_funny,expected_style",
    [
        ("roast", "tenhle semestr bude jízda", 20, True, "roast"),
        ("roast", "mám depresi", 20, False, None),
        ("roast", "tenhle semestr bude jízda", 12, False, None),
        ("off", "tenhle semestr bude jízda", 20, False, None),
    ],
)
async def test_mention_style_and_serious_gates_reach_generation(
    cog,
    monkeypatch,
    style,
    text,
    channel_id,
    expected_funny,
    expected_style,
):
    cog.bot.user = SimpleNamespace(id=99, mention="<@99>")
    cog._reply_styles[(1, 7)] = style
    cog._kb_grounding = AsyncMock(return_value=None)
    random_gif = AsyncMock(return_value=False)
    cog._maybe_random_gif = random_gif
    service = AIService()
    service.check_and_count_user = lambda uid: (True, {})
    service.generate_chat_reply = AsyncMock(return_value="Tak jo.")
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", lambda: service)
    channel = _Channel()
    channel.id = channel_id
    message = SimpleNamespace(
        author=SimpleNamespace(id=7, bot=False),
        guild=SimpleNamespace(id=1),
        content=f"<@99> {text}",
        mentions=[cog.bot.user],
        reference=None,
        channel=channel,
        to_reference=lambda **kw: None,
    )
    await cog.on_message(message)
    args = service.generate_chat_reply.call_args.kwargs
    assert args["funny"] is expected_funny
    assert (args["persona"]["key"] if args["persona"] else None) == expected_style
    assert channel.send.call_args.kwargs["content"] == "Tak jo."
    if not expected_funny:
        random_gif.assert_not_awaited()
