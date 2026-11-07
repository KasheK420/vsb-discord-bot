"""The closed-room style routes to Groq, without affecting ordinary chat or guards."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bot.services.ai_service import AIService
from bot.services.anthropic_client import ProviderError

ROOM = 1332463141929615390
QWEN = "qwen/qwen3.8-27b"


class Ledger:
    def __init__(self) -> None:
        self.reserved: list[dict[str, Any]] = []
        self.finished: list[tuple[Any, ...]] = []
        self.states: dict[str, str] = {}

    async def policy_spend(self) -> int:
        return 0

    async def claim_provider(self, provider: str) -> bool:
        return self.states.get(provider, "closed") == "closed"

    async def reserve(self, **kwargs: Any) -> str:
        identity = (kwargs["request_id"], kwargs["provider"], kwargs["attempt"])
        if any((r["request_id"], r["provider"], r["attempt"]) == identity for r in self.reserved):
            raise ValueError("duplicate durable attempt identity")
        self.reserved.append(kwargs)
        return str(len(self.reserved))

    async def finish(self, *args: Any) -> None:
        self.finished.append(args)

    async def settle(self, *args: Any) -> None:
        pass

    async def set_provider_state(self, provider: str, state: str, reason: str = "") -> bool:
        self.states[provider] = state
        return True


@pytest.fixture
def svc(tmp_path: Path) -> AIService:
    s = AIService()
    s.config.guild_id = 1
    s.config.degeneral_persona_enabled = True
    s.config.degeneral_groq_model = QWEN
    path = tmp_path / "lexicon.json"
    path.write_text('{"cz":["kurva","sakra"]}', encoding="utf-8")
    s.config.degeneral_lexicon_path = str(path)
    s.anthropic_api_key = s.groq_api_key = "synthetic"
    s.supported_api_models = {QWEN, "openai/gpt-oss-120b", "openai/gpt-oss-20b"}
    s.supported_anthropic_models = {"claude-sonnet-5-5", "claude-haiku-5-5"}
    s._db_pool = lambda: None
    s.attach_budget_service(Ledger())

    async def result(**kwargs: Any) -> dict[str, Any]:
        return {
            "content": "Pošli zadání, sakra.",
            "model": kwargs["model"],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "input_tokens": 1,
                "output_tokens": 1,
            },
            "finish_reason": "stop",
        }

    s._generate_groq = AsyncMock(side_effect=result)
    s._generate_anthropic = AsyncMock(side_effect=result)
    return s


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["mention", "ask", "spontaneous"])
async def test_all_persona_paths_use_groq_and_keep_output_guard(svc: AIService, path: str) -> None:
    kwargs = {"guild_id": 1, "channel_id": ROOM}
    if path == "mention":
        reply = await svc.generate_chat_reply("Ty jsi blbej bot, kurva.", **kwargs)
    else:
        reply = await svc.quick_vsb_reply(
            "Ty jsi blbej bot, kurva.",
            purpose="channel_banter" if path == "spontaneous" else "chat",
            max_tokens=100,
            **kwargs,
        )
    assert reply and svc.active_provider == "groq"
    assert svc._generate_groq.call_args.kwargs["model"] == QWEN
    assert svc._generate_groq.call_args.kwargs["max_tokens"] >= 1024
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["outside", "other_guild", "thread", "dm", "off", "disabled", "crisis"]
)
async def test_plain_or_unscoped_replies_keep_claude(svc: AIService, reason: str) -> None:
    kwargs: dict[str, Any] = {"guild_id": 1, "channel_id": ROOM, "funny": True}
    text = "Vysvětli mi tuhle rovnici."
    if reason == "outside":
        kwargs["channel_id"] = 22
    if reason == "other_guild":
        kwargs["guild_id"] = 2
    if reason == "thread":
        kwargs["channel_id"] = ROOM + 1
    if reason == "dm":
        kwargs["guild_id"] = None
    if reason == "off":
        kwargs["funny"] = False
    if reason == "disabled":
        svc.config.degeneral_persona_enabled = False
    if reason == "crisis":
        text = "Mám depresi a potřebuji pomoc."
    await svc.quick_vsb_reply(text, **kwargs)
    svc._generate_groq.assert_not_called()
    assert svc.active_provider == "anthropic"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["not_listed", "transient", "request"])
async def test_persona_uses_stable_groq_fallback_on_operational_failure(
    svc: AIService, failure: str
) -> None:
    transport = svc._generate_groq.side_effect
    if failure == "not_listed":
        svc.supported_api_models.remove(QWEN)

    async def generate(**kwargs: Any) -> dict[str, Any]:
        if kwargs["model"] == QWEN:
            raise ProviderError(failure, 503 if failure == "transient" else 404)
        return await transport(**kwargs)

    svc._generate_groq.side_effect = generate
    await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM)
    assert svc.active_provider == "groq" and svc.last_model == "openai/gpt-oss-120b"
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["credit", "auth"])
async def test_persona_credit_or_auth_failure_never_tries_claude(svc: AIService, kind: str) -> None:
    svc._generate_groq.side_effect = ProviderError(kind, 402 if kind == "credit" else 401)
    await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM)
    assert svc.active_provider == "local"
    assert svc._generate_groq.call_count == 1
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
async def test_persona_refusal_is_returned_without_model_hopping(svc: AIService) -> None:
    svc._generate_groq.return_value = {
        "content": "Odmítám.",
        "model": QWEN,
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "finish_reason": "refusal",
    }
    svc._generate_groq.side_effect = None
    assert await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM) == "Odmítám."
    assert svc._generate_groq.call_count == 1


def test_qwen_pricing_includes_all_billed_tokens() -> None:
    from bot.services.ai_budget_service import cost_micro_usd, reservation_micro_usd

    assert reservation_micro_usd("groq", QWEN, 1000, 1024) == 4896
    assert cost_micro_usd("groq", QWEN, {"prompt_tokens": 100, "completion_tokens": 250}) == 1080


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "available,expected",
    [
        ({"openai/gpt-oss-20b"}, "openai/gpt-oss-20b"),
        (set(), None),
    ],
)
async def test_catalogue_fallback_stays_on_groq(
    svc: AIService, available: set[str], expected: str | None
) -> None:
    svc.supported_api_models = available
    await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM)
    assert svc.last_model == expected
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_config_and_global_override_cannot_send_persona_to_claude(
    svc: AIService,
) -> None:
    svc.config.degeneral_groq_model = "unknown-unpriced-model"
    svc._model_override = "claude-opus-5-5"
    await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM)
    assert svc.last_model == "openai/gpt-oss-120b"
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
async def test_scoped_groq_output_still_cannot_publish_blocked_vocabulary(svc: AIService) -> None:
    svc._generate_groq.side_effect = None
    svc._generate_groq.return_value = {
        "content": "autista",
        "model": QWEN,
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "finish_reason": "stop",
    }
    answer = await svc.generate_chat_reply(
        "Ty jsi blbej bot.", user_id="u", guild_id=1, channel_id=ROOM
    )
    assert answer == "Tohle přeháníš. Zkus to chytřeji."
    assert "autista" not in str(svc.get_chat_history("u", ROOM))


@pytest.mark.asyncio
async def test_budget_exhaustion_cannot_dispatch_persona(svc: AIService) -> None:
    from bot.services.ai_budget_service import LimitReached

    svc.budget_service.reserve = AsyncMock(side_effect=LimitReached())
    await svc.quick_vsb_reply("Ty jsi blbej bot.", guild_id=1, channel_id=ROOM)
    assert svc.active_provider == "local"
    svc._generate_groq.assert_not_called()
    svc._generate_anthropic.assert_not_called()


@pytest.mark.asyncio
async def test_qwen_transport_hides_reasoning_and_uses_instruct_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = AIService()
    s.groq_api_key = "synthetic"
    sent: list[dict[str, Any]] = []

    class Response:
        status = 200

        async def __aenter__(self) -> "Response":
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def json(self) -> dict[str, Any]:
            return {
                "model": QWEN,
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "choices": [
                    {
                        "message": {"content": "Ahoj", "reasoning": "private"},
                        "finish_reason": "stop",
                    }
                ],
            }

    class Session:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "Session":
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        def post(self, *args: Any, **kwargs: Any) -> Response:
            sent.append(kwargs["json"])
            return Response()

    monkeypatch.setattr("bot.services.ai_service.aiohttp.ClientSession", Session)
    result = await s._generate_groq(
        messages=[{"role": "user", "content": "ahoj"}],
        model=QWEN,
        max_tokens=1024,
        temperature=0.7,
        timeout=5,
    )
    assert sent[0]["reasoning_format"] == "hidden" and sent[0]["reasoning_effort"] == "none"
    assert result["content"] == "Ahoj" and "private" not in str(result)
