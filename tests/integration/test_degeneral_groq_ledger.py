"""Same-provider fallback uses distinct durable IDs in real PostgreSQL."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from bot.services.ai_budget_service import AIBudgetService
from bot.services.ai_service import AIService
from bot.services.anthropic_client import ProviderError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_groq_fallback_settles_two_distinct_attempts_for_one_request(
    clean_db: Any, tmp_path: Path
) -> None:
    svc = AIService()
    svc.config.guild_id = 1
    svc.config.degeneral_persona_enabled = True
    svc.config.degeneral_groq_model = "qwen/qwen3.8-27b"
    lexicon = tmp_path / "words.json"
    lexicon.write_text('["sakra"]', encoding="utf-8")
    svc.config.degeneral_lexicon_path = str(lexicon)
    svc.groq_api_key = "synthetic"
    svc.supported_api_models = {"qwen/qwen3.8-27b", "openai/gpt-oss-120b"}
    ledger = AIBudgetService(pool_getter=lambda: clean_db, config=svc.config)
    await ledger.setup()
    svc.attach_budget_service(ledger)
    svc._generate_anthropic = AsyncMock()

    async def groq(**kwargs: Any) -> dict[str, Any]:
        if kwargs["model"] == "qwen/qwen3.8-27b":
            raise ProviderError("request", 404)
        return {
            "content": "Pošli zadání, sakra.",
            "model": kwargs["model"],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
            "finish_reason": "stop",
        }

    svc._generate_groq = groq
    reply = await svc.quick_vsb_reply(
        "Ty jsi blbej bot.", guild_id=1, channel_id=1332463141929615390, user_id="synthetic-user"
    )
    rows = await clean_db.fetch(
        "SELECT attempt_id,request_id,attempt,state,model FROM ai_budget_attempts ORDER BY attempt"
    )
    assert reply == "Pošli zadání, sakra." and len(rows) == 2
    assert len({row["attempt_id"] for row in rows}) == 2
    assert len({row["request_id"] for row in rows}) == 1
    assert [row["attempt"] for row in rows] == [0, 1]
    assert [row["state"] for row in rows] == ["released", "settled"]
    assert [row["model"] for row in rows] == ["qwen/qwen3.8-27b", "openai/gpt-oss-120b"]
    svc._generate_anthropic.assert_not_called()
