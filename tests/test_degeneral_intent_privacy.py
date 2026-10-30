"""GIF/web intents keep private-room text out of shared logs."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot.cogs.ai import AICog
from bot.utils.degeneral_persona import DEGENERAL_CHANNEL_ID

_QUERY = "PRIVATE_QUERY_SENTINEL"
_RESULT = "PRIVATE_RESULT_SENTINEL"
_EXCEPTION = "PRIVATE_EXCEPTION_SENTINEL"


@pytest.fixture
def intent_room(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    config = SimpleNamespace(
        guild_id=1,
        ai_reply_on_mention=True,
        ai_personas_enabled=True,
        serious_channel_ids=[],
        command_prefix="!",
        legacy_prefixes=[],
    )
    bot_user = SimpleNamespace(id=99, mention="<@99>")
    shared_logger = SimpleNamespace(log_custom=AsyncMock(), log_error=AsyncMock())
    cog = AICog(SimpleNamespace(config=config, user=bot_user, embed_logger=shared_logger))

    @asynccontextmanager
    async def typing() -> AsyncIterator[None]:
        yield

    async def history(**kwargs: Any) -> AsyncIterator[Any]:
        if False:
            yield

    channel = SimpleNamespace(
        id=DEGENERAL_CHANNEL_ID,
        mention="#closed-room",
        send=AsyncMock(),
        history=history,
        typing=typing,
    )
    message = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=channel,
        author=SimpleNamespace(id=7, bot=False),
        mentions=[bot_user],
        content="<@99> vyhledej " + _QUERY,
        webhook_id=None,
        type=discord.MessageType.default,
        reference=None,
        to_reference=lambda **kwargs: "reference",
    )
    gif = SimpleNamespace(
        is_enabled=True, best_gif=AsyncMock(return_value="https://example.com/result.gif")
    )
    cog._build_gif_client = Mock(return_value=gif)
    web = AsyncMock(
        return_value={"title": _RESULT, "summary": "Search result", "url": "https://example.com"}
    )
    monkeypatch.setattr("bot.cogs.ai.search_web", web)
    return SimpleNamespace(cog=cog, message=message, logs=shared_logger, gif=gif, web=web)


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["gif", "web"])
@pytest.mark.parametrize(
    ("guild_id", "channel_id", "private"),
    [(1, DEGENERAL_CHANNEL_ID, True), (1, 20, False), (2, DEGENERAL_CHANNEL_ID, False)],
)
async def test_intent_success_omits_private_query_and_result_from_shared_logs(
    intent_room: SimpleNamespace, handler: str, guild_id: int, channel_id: int, private: bool
) -> None:
    intent_room.message.guild.id = guild_id
    intent_room.message.channel.id = channel_id
    callback = getattr(intent_room.cog, f"_handle_{handler}_intent")

    assert await callback(intent_room.message, _QUERY)

    sent = intent_room.message.channel.send.call_args.kwargs
    assert sent["allowed_mentions"].everyone is False
    assert sent["allowed_mentions"].users is False
    assert sent["allowed_mentions"].roles is False
    assert intent_room.logs.log_custom.await_count == 1
    logged = str(intent_room.logs.log_custom.call_args)
    if private:
        assert _QUERY not in logged
        assert _RESULT not in logged
    else:
        assert _QUERY in logged
        if handler == "web":
            assert _RESULT in logged
    if handler == "web":
        assert sent["embed"].title == _RESULT
    else:
        assert sent["content"] == "https://example.com/result.gif"


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["gif", "web"])
@pytest.mark.parametrize("operation", ["lookup", "send"])
async def test_private_intent_failure_logs_only_error_type(
    intent_room: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    handler: str,
    operation: str,
) -> None:
    if operation == "lookup":
        lookup = intent_room.gif.best_gif if handler == "gif" else intent_room.web
        lookup.side_effect = RuntimeError(_EXCEPTION)
    else:
        intent_room.message.channel.send.side_effect = RuntimeError(_EXCEPTION)
    callback = getattr(intent_room.cog, f"_handle_{handler}_intent")

    with caplog.at_level(logging.DEBUG, logger="bot.cogs.ai"):
        assert await callback(intent_room.message, _QUERY)

    assert _QUERY not in caplog.text
    assert _EXCEPTION not in caplog.text
    assert _RESULT not in caplog.text
    assert "RuntimeError" in caplog.text
    assert _EXCEPTION not in str(intent_room.logs.log_error.call_args_list)


@pytest.mark.asyncio
async def test_private_classifier_failure_does_not_log_arbitrary_exception_text(
    intent_room: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = SimpleNamespace(
        classify_chat_intent=AsyncMock(side_effect=RuntimeError(_EXCEPTION)),
        check_and_count_user=Mock(return_value=(True, {})),
        degeneral_persona_for=Mock(return_value=None),
        generate_chat_reply=AsyncMock(return_value="A normal answer."),
        rollback_user_count=Mock(),
    )
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", lambda: service)
    intent_room.cog._kb_grounding = AsyncMock(return_value=None)
    intent_room.cog._maybe_random_gif = AsyncMock(return_value=False)

    with caplog.at_level(logging.DEBUG, logger="bot.cogs.ai"):
        await intent_room.cog.on_message(intent_room.message)

    service.classify_chat_intent.assert_awaited_once()
    service.generate_chat_reply.assert_awaited_once()
    assert _QUERY not in caplog.text
    assert _EXCEPTION not in caplog.text
    assert "RuntimeError" in caplog.text
