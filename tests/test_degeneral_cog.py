"""Closed-room style and spontaneous replies never cross their exact scope."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from bot.cogs.ai import AICog
from bot.services.ai_service import AIService
from bot.utils.degeneral_persona import DEGENERAL_CHANNEL_ID, SpontaneousPolicy


@pytest.fixture
def room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    path = tmp_path / "words.json"
    path.write_text(json.dumps({"words": ["sakra", "kurva"]}), encoding="utf-8")
    config = SimpleNamespace(
        guild_id=1,
        degeneral_persona_enabled=True,
        ai_reply_on_mention=True,
        ai_personas_enabled=True,
        serious_channel_ids=[],
        command_prefix="!",
        legacy_prefixes=[],
    )
    bot_user = SimpleNamespace(id=99, mention="<@99>")
    bot = SimpleNamespace(config=config, user=bot_user)
    cog = AICog(bot)
    cog._degeneral_spontaneous = SpontaneousPolicy(rng=lambda: 0.0)
    service = AIService()
    service.config.guild_id = 1
    service.config.degeneral_persona_enabled = True
    service.config.degeneral_lexicon_path = str(path)
    service.active_provider = "anthropic"
    service.quick_vsb_reply = AsyncMock(return_value="Tak tohle zadání jsi vyhrabal kde, sakra?")
    service.generate_chat_reply = AsyncMock(return_value="Pošli ten kód, sakra.")
    service.check_and_count_user = Mock(return_value=(True, {}))
    cog._kb_grounding = AsyncMock(return_value=None)
    cog._maybe_random_gif = AsyncMock(return_value=False)
    monkeypatch.setattr("bot.cogs.ai.get_ai_service", lambda: service)

    @asynccontextmanager
    async def typing() -> AsyncIterator[None]:
        yield

    def history(**kwargs: object) -> AsyncIterator[object]:
        async def messages() -> AsyncIterator[object]:
            if False:
                yield

        return messages()

    permissions = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    channel = SimpleNamespace(
        id=DEGENERAL_CHANNEL_ID,
        parent_id=None,
        send=AsyncMock(),
        typing=typing,
        history=history,
        permissions_for=lambda _: permissions,
    )
    message = SimpleNamespace(
        id=100,
        guild=SimpleNamespace(id=1, me=bot_user),
        channel=channel,
        author=SimpleNamespace(id=7, bot=False),
        content="Tohle zadání je fakt strašný",
        mentions=[],
        webhook_id=None,
        type=discord.MessageType.default,
        reference=None,
        to_reference=lambda **kwargs: discord.MessageReference(
            message_id=100, channel_id=channel.id, guild_id=1, **kwargs
        ),
    )
    return SimpleNamespace(cog=cog, service=service, message=message, permissions=permissions)


@pytest.mark.asyncio
async def test_unmentioned_room_message_can_receive_scoped_reply_without_personal_quota(
    room: SimpleNamespace,
) -> None:
    assert callable(
        getattr(room.cog, "_maybe_degeneral_reply", None)
    ), "Scoped spontaneous handler missing"
    await room.cog.on_message(room.message)
    kwargs = room.service.quick_vsb_reply.call_args.kwargs
    assert kwargs["guild_id"] == 1 and kwargs["channel_id"] == DEGENERAL_CHANNEL_ID
    assert kwargs["purpose"] == "channel_banter" and kwargs.get("user_id") is None
    assert room.message.channel.send.call_args.kwargs["allowed_mentions"].everyone is False
    room.service.check_and_count_user.assert_not_called()


@pytest.mark.parametrize(
    "reason",
    [
        "other_channel",
        "other_guild",
        "dm",
        "thread",
        "bot",
        "webhook",
        "no_send",
        "no_embed",
        "disabled",
        "style_off",
        "crisis",
        "prefix",
        "prices",
    ],
)
@pytest.mark.asyncio
async def test_spontaneous_reply_is_confined_and_respects_optout(
    room: SimpleNamespace, reason: str
) -> None:
    if reason == "other_channel":
        room.message.channel.id = 20
    elif reason == "other_guild":
        room.message.guild.id = 2
    elif reason == "dm":
        room.message.guild = None
    elif reason == "thread":
        room.message.channel.id = 333
        room.message.channel.parent_id = DEGENERAL_CHANNEL_ID
    elif reason == "bot":
        room.message.author.bot = True
    elif reason == "webhook":
        room.message.webhook_id = 123
    elif reason == "no_send":
        room.permissions.send_messages = False
    elif reason == "no_embed":
        room.permissions.embed_links = False
    elif reason == "disabled":
        room.service.config.degeneral_persona_enabled = False
    elif reason == "style_off":
        room.cog._reply_styles[(1, 7)] = "off"
    elif reason == "crisis":
        room.message.content = "mám depresi a chci si ublížit"
    elif reason == "prefix":
        room.message.content = "!help moje zadání"
    elif reason == "prices":
        room.message.content = "kde je levnej monster"
    await room.cog.on_message(room.message)
    room.service.quick_vsb_reply.assert_not_awaited()
    room.message.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_spontaneous_channel_cooldown_is_reserved_before_second_message(
    room: SimpleNamespace,
) -> None:
    await room.cog.on_message(room.message)
    room.message.id = 101
    room.message.author.id = 8
    await room.cog.on_message(room.message)
    assert room.message.channel.send.await_count == 1


@pytest.mark.parametrize(
    "text,style,expected_funny",
    [
        ("vysvětli mi chybu v pythonu", "auto", True),
        ("mám depresi a potřebuju pomoc", "auto", False),
        ("vysvětli mi chybu v pythonu", "off", False),
    ],
)
@pytest.mark.asyncio
async def test_explicit_mention_keeps_room_style_for_technical_but_not_crisis_or_off(
    room: SimpleNamespace, text: str, style: str, expected_funny: bool
) -> None:
    room.message.content = "<@99> " + text
    room.message.mentions = [room.cog.bot.user]
    room.cog._reply_styles[(1, 7)] = style
    await room.cog.on_message(room.message)
    kwargs = room.service.generate_chat_reply.call_args.kwargs
    assert kwargs["guild_id"] == 1 and kwargs["channel_id"] == DEGENERAL_CHANNEL_ID
    assert kwargs["funny"] is expected_funny
    assert (kwargs["persona"]["key"] if kwargs["persona"] else None) == (
        "degeneral" if expected_funny else None
    )
    room.cog._maybe_random_gif.assert_not_awaited()


@pytest.mark.asyncio
async def test_spontaneous_budget_failure_stays_silent(room: SimpleNamespace) -> None:
    room.service.active_provider = "local"
    room.service.quick_vsb_reply.return_value = "AI rozpočet je vyčerpaný."
    await room.cog.on_message(room.message)
    room.message.channel.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("public,narocne", [(False, False), (True, False), (False, True)])
async def test_private_room_slash_ask_uses_scoped_prompt_and_preserves_budget_flags(
    room: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, public: bool, narocne: bool
) -> None:
    generic = AsyncMock(return_value="Generic outside response")
    monkeypatch.setattr("bot.cogs.ai.ask_ai", generic)
    room.cog._is_ai_admin = lambda _: True
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=DEGENERAL_CHANNEL_ID,
        user=SimpleNamespace(
            id=7, roles=[], guild_permissions=SimpleNamespace(administrator=True, manage_guild=True)
        ),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await AICog.ai_ask.callback(
        room.cog,
        interaction,
        prompt="Mám děsný zadání",
        public=public,
        narocne=narocne,
        vyjimka=narocne,
    )
    args = room.service.quick_vsb_reply.call_args.kwargs
    assert args["guild_id"] == 1 and args["channel_id"] == DEGENERAL_CHANNEL_ID
    assert args["purpose"] == ("analysis" if narocne else "chat")
    assert args["authorized_complex"] is narocne and args["admin_override"] is narocne
    assert interaction.response.defer.call_args.kwargs["ephemeral"] is not public
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is not public
    assert interaction.followup.send.call_args.kwargs["allowed_mentions"].everyone is False
    generic.assert_not_awaited()


@pytest.mark.asyncio
async def test_slash_ask_outside_room_uses_plain_vsb_prompt(
    room: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    generic = AsyncMock(return_value="Generic response")
    monkeypatch.setattr("bot.cogs.ai.ask_ai", generic)
    room.cog._is_ai_admin = lambda _: True
    room.cog._kb_grounding = AsyncMock(return_value="- KB fakt")
    room.service.quick_vsb_reply.return_value = "Normal outside response"
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=20,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await AICog.ai_ask.callback(room.cog, interaction, prompt="Normální dotaz")
    generic.assert_not_awaited()
    kwargs = room.service.quick_vsb_reply.call_args.kwargs
    assert kwargs["funny"] is False
    assert kwargs["kb_facts"] == "- KB fakt"
    assert kwargs["channel_id"] == 20
    assert interaction.followup.send.call_args.args[0] == "Normal outside response"


def test_spontaneous_replies_use_priced_low_cost_helper_route() -> None:
    from bot.services.ai_routing import select_route

    route = select_route("channel_banter")
    assert route.model == "claude-haiku-5-5" and route.effort == "high"
    assert route.max_tokens <= 2048


@pytest.mark.asyncio
async def test_private_failure_does_not_quote_room_prompt_to_shared_logs(
    room: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    sentinel = "PRIVATE_CONTEXT_SENTINEL"
    room.service.quick_vsb_reply.side_effect = RuntimeError(sentinel)
    room.cog._is_ai_admin = lambda _: True
    room.cog.bot.embed_logger = SimpleNamespace(log_error=AsyncMock())
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=DEGENERAL_CHANNEL_ID,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await AICog.ai_ask.callback(room.cog, interaction, prompt=sentinel)
    assert sentinel not in caplog.text
    assert sentinel not in str(room.cog.bot.embed_logger.log_error.call_args)
    assert sentinel not in str(interaction.followup.send.call_args)


@pytest.mark.asyncio
async def test_room_language_tracks_human_conversation_and_short_reply_keeps_family(
    room: SimpleNamespace,
) -> None:
    room.message.content = "I think this assignment is completely broken"
    # Even an unselected spontaneous turn contributes its language, not its text.
    room.cog._degeneral_spontaneous = SpontaneousPolicy(chance=0)
    await room.cog.on_message(room.message)
    room.message.content = "<@99> lol"
    room.message.mentions = [room.cog.bot.user]
    await room.cog.on_message(room.message)
    args = room.service.generate_chat_reply.call_args.kwargs
    assert args.get("conversation_language") == "en"


@pytest.mark.asyncio
async def test_other_channel_and_webhook_do_not_change_room_language(room: SimpleNamespace) -> None:
    room.cog._degeneral_spontaneous = SpontaneousPolicy(chance=0)
    room.message.content = "Tahle úloha přece vůbec nedává smysl"
    await room.cog.on_message(room.message)
    room.message.channel.id = 20
    room.message.content = "I think this assignment is completely broken"
    await room.cog.on_message(room.message)
    room.message.channel.id = DEGENERAL_CHANNEL_ID
    room.message.webhook_id = 123
    await room.cog.on_message(room.message)
    room.message.webhook_id = None
    room.message.content = "<@99> lol"
    room.message.mentions = [room.cog.bot.user]
    await room.cog.on_message(room.message)
    assert room.service.generate_chat_reply.call_args.kwargs.get("conversation_language") == "cs"


@pytest.mark.asyncio
async def test_spontaneous_current_message_switches_to_polish_family(room: SimpleNamespace) -> None:
    room.message.content = "Dlaczego ten kod nie działa i co mam teraz zrobić?"
    await room.cog.on_message(room.message)
    assert room.service.quick_vsb_reply.call_args.kwargs.get("conversation_language") == "pl"


@pytest.mark.asyncio
async def test_private_slash_uses_latest_conversation_language_for_ambiguous_prompt(
    room: SimpleNamespace,
) -> None:
    room.cog._degeneral_spontaneous = SpontaneousPolicy(chance=0)
    room.message.content = "Tento kód vôbec nefunguje, čo s tým mám robiť?"
    await room.cog.on_message(room.message)
    room.cog._is_ai_admin = lambda _: True
    interaction = SimpleNamespace(
        guild_id=1,
        channel_id=DEGENERAL_CHANNEL_ID,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )
    await AICog.ai_ask.callback(room.cog, interaction, prompt="lol")
    assert room.service.quick_vsb_reply.call_args.kwargs.get("conversation_language") == "sk"


@pytest.mark.asyncio
async def test_private_mention_failure_does_not_echo_prompt_or_lexicon_to_shared_logs(
    room: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    sentinel = "PRIVATE_MENTION_SENTINEL"
    room.message.content = "<@99> " + sentinel
    room.message.mentions = [room.cog.bot.user]
    room.service.generate_chat_reply.side_effect = RuntimeError(sentinel)
    room.service.degeneral_persona_for = lambda *args, **kwargs: {"key": "degeneral"}
    room.cog.bot.embed_logger = SimpleNamespace(log_error=AsyncMock())
    await room.cog.on_message(room.message)
    assert sentinel not in caplog.text
    assert sentinel not in str(room.cog.bot.embed_logger.log_error.call_args)
