"""Price replies claimed on a bot mention never consume an AI call or quota."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from bot.cogs.ai import AICog
from bot.services.ai_service import AIService


class _Channel:
    id = 20
    mention = "#pokec"

    def __init__(self):
        self.send = AsyncMock()

    @asynccontextmanager
    async def typing(self):
        yield

    def history(self, **kwargs):
        async def messages():
            if False:
                yield

        return messages()


@pytest.fixture
def mention_setup(monkeypatch):
    user = SimpleNamespace(id=99, mention="<@99>")
    bot = SimpleNamespace(user=user, config=SimpleNamespace())
    cog = AICog(bot)
    cog._kb_grounding = AsyncMock(return_value=None)
    cog._maybe_random_gif = AsyncMock(return_value=False)
    service = AIService()
    service.check_and_count_user = Mock(return_value=(True, {}))
    service.generate_chat_reply = AsyncMock(return_value="Odpověď AI.")
    service.classify_chat_intent = AsyncMock(return_value={"action": "chat", "query": ""})
    get_service = Mock(return_value=service)
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", get_service)
    message = SimpleNamespace(
        id=1234,
        author=SimpleNamespace(id=7, bot=False),
        guild=SimpleNamespace(id=1),
        content="<@99> levné pivo",
        mentions=[user],
        reference=None,
        channel=_Channel(),
        to_reference=lambda **kwargs: None,
    )
    return cog, message, service, get_service


def _assert_no_ai_usage(service, get_service):
    get_service.assert_not_called()
    service.check_and_count_user.assert_not_called()
    service.classify_chat_intent.assert_not_awaited()
    service.generate_chat_reply.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mention", ["parsed", "<@99>", "<@!99>"])
async def test_claimed_price_mention_skips_ai_and_quota(mention_setup, mention):
    cog, message, service, get_service = mention_setup
    message.content = "<@99> najdi levné pivo"
    reply_to_keywords = AsyncMock(return_value=True)
    cog.bot.get_cog = Mock(return_value=SimpleNamespace(reply_to_keywords=reply_to_keywords))
    if mention != "parsed":
        message.content = f"{mention} najdi levné pivo"
        message.mentions = []

    await cog.on_message(message)

    cog.bot.get_cog.assert_called_once_with("PriceWatchCog")
    reply_to_keywords.assert_awaited_once_with(message)
    _assert_no_ai_usage(service, get_service)
    message.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_price_claim_is_awaited_before_any_ai_usage(mention_setup):
    cog, message, service, get_service = mention_setup
    message.content = "<@99> najdi levné pivo"
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pending_price_claim(current_message):
        assert current_message is message
        entered.set()
        await release.wait()
        return True

    cog.bot.get_cog = Mock(return_value=SimpleNamespace(reply_to_keywords=pending_price_claim))
    reply = asyncio.create_task(cog.on_message(message))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        _assert_no_ai_usage(service, get_service)
    finally:
        release.set()
        await reply

    _assert_no_ai_usage(service, get_service)
    message.channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_mention", [False, True])
async def test_plain_price_message_does_not_invoke_ai_price_bridge(mention_setup, other_mention):
    cog, message, service, get_service = mention_setup
    reply_to_keywords = AsyncMock(return_value=True)
    cog.bot.get_cog = Mock(return_value=SimpleNamespace(reply_to_keywords=reply_to_keywords))
    message.content = "<@199> levné pivo" if other_mention else "levné pivo"
    message.mentions = [SimpleNamespace(id=199)] if other_mention else []

    await cog.on_message(message)

    cog.bot.get_cog.assert_not_called()
    reply_to_keywords.assert_not_awaited()
    _assert_no_ai_usage(service, get_service)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "availability",
    ["declined", "missing_cog", "missing_method", "missing_getter", "noncallable_method"],
)
async def test_unclaimed_or_unavailable_price_handler_keeps_ai_reply(mention_setup, availability):
    cog, message, service, get_service = mention_setup
    reply_to_keywords = AsyncMock(return_value=False)
    if availability == "declined":
        price_cog = SimpleNamespace(reply_to_keywords=reply_to_keywords)
    elif availability == "missing_cog":
        price_cog = None
    elif availability == "noncallable_method":
        price_cog = SimpleNamespace(reply_to_keywords=None)
    else:
        price_cog = SimpleNamespace()
    if availability != "missing_getter":
        cog.bot.get_cog = Mock(return_value=price_cog)

    await cog.on_message(message)

    if availability == "declined":
        reply_to_keywords.assert_awaited_once_with(message)
    get_service.assert_called_once_with()
    service.check_and_count_user.assert_called_once_with("7")
    service.generate_chat_reply.assert_awaited_once()
    assert service.generate_chat_reply.call_args.kwargs["user_message"] == "levné pivo"
    assert message.channel.send.call_args.kwargs["content"] == "Odpověď AI."
