"""Real PostgreSQL concurrency/restart/rollover evidence; never contacts AI APIs."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from bot.database.queries import ai_budget_queries as q
from bot.services.ai_budget_service import AIBudgetService, LimitReached

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_two_workers_cannot_both_reserve_last_dollar(clean_db):
    await q.ensure_schema(clean_db)
    start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    async def reserve(number):
        return await q.reserve(
            clean_db,
            attempt_id=str(number),
            request_id=str(number),
            attempt=0,
            start=start,
            end=start + timedelta(days=32),
            provider="anthropic",
            model="claude-sonnet-5-5",
            purpose="chat",
            user_id=None,
            amount=600000,
            total_limit=1000000,
            provider_limit=1000000,
        )

    assert sorted(await asyncio.gather(reserve(1), reserve(2))) == [False, True]
    snap = await q.snapshot(clean_db, start, start + timedelta(days=32))
    assert snap["reserved_micro"] == 600000


async def test_uncertain_spend_survives_restart_and_does_not_disappear_on_rollover(clean_db):
    first = AIBudgetService(pool_getter=lambda: clean_db)
    attempt = await first.reserve(
        provider="anthropic",
        model="claude-sonnet-5-5",
        purpose="chat",
        user_id="1",
        request_id="original",
        attempt=0,
        input_tokens=1000,
        max_tokens=1000,
    )
    await first.finish(attempt, "uncertain")
    restarted = AIBudgetService(pool_getter=lambda: clean_db)
    assert (await restarted.snapshot())["reserved_micro"] == 14000
    async with clean_db.acquire() as conn:
        await conn.execute(
            "UPDATE ai_budget_attempts SET created_at=now()-interval '40 days', period_start=period_start-interval '40 days',period_end=period_end-interval '40 days'"
        )
    assert (await restarted.snapshot())["reserved_micro"] == 14000
    await restarted.settle(
        attempt, "anthropic", "claude-sonnet-5-5", {"input_tokens": 10, "output_tokens": 10}
    )
    async with clean_db.acquire() as conn:
        row = await conn.fetchrow("SELECT state,actual_micro,period_start FROM ai_budget_attempts")
    assert row["actual_micro"] == 120
    assert row["period_start"] < datetime.now(UTC) - timedelta(days=30)


async def test_provider_and_total_limits_are_independent(clean_db):
    config = SimpleNamespace(anthropic_monthly_budget_usd=".01", groq_monthly_budget_usd=".01")
    service = AIBudgetService(pool_getter=lambda: clean_db, config=config)
    with pytest.raises(LimitReached):
        await service.reserve(
            provider="anthropic",
            model="claude-opus-5-5",
            purpose="analysis",
            user_id="1",
            request_id="r1",
            attempt=0,
            input_tokens=1000,
            max_tokens=1000,
        )
    await service.reserve(
        provider="groq",
        model="openai/gpt-oss-20b",
        purpose="chat",
        user_id="1",
        request_id="r1",
        attempt=0,
        input_tokens=1000,
        max_tokens=1000,
    )


async def test_credit_breaker_survives_new_calendar_period_and_manual_recovery(clean_db):
    service = AIBudgetService(pool_getter=lambda: clean_db)
    await service.set_provider_state("anthropic", "credit", "billing_error")
    restarted = AIBudgetService(pool_getter=lambda: clean_db)
    assert not await restarted.claim_provider("anthropic")
    async with clean_db.acquire() as conn:
        await conn.execute("UPDATE ai_provider_state SET updated_at=now()-interval '40 days'")
    assert not await restarted.claim_provider("anthropic")
    await restarted.set_provider_state("anthropic", "closed", "verified_credit_recovery")
    assert await restarted.claim_provider("anthropic")


async def test_expired_operational_breaker_has_exactly_one_probe(clean_db):
    service = AIBudgetService(pool_getter=lambda: clean_db)
    await service.set_provider_state("anthropic", "transient")
    async with clean_db.acquire() as conn:
        await conn.execute("UPDATE ai_provider_state SET retry_at=now()-interval '1 second'")
    results = await asyncio.gather(*(service.claim_provider("anthropic") for _ in range(3)))
    assert results.count(True) == 1


async def test_durable_daily_and_opus_concurrency_quotas(clean_db):
    service = AIBudgetService(
        pool_getter=lambda: clean_db, config=SimpleNamespace(ai_daily_user_limit=1)
    )
    args = {
        "provider": "anthropic",
        "model": "claude-opus-5-5",
        "purpose": "analysis",
        "user_id": "1",
        "request_id": "r1",
        "attempt": 0,
        "input_tokens": 100,
        "max_tokens": 100,
    }
    await service.reserve(**args)
    # Same logical request's retry is not a second daily quota slot.
    await service.reserve(**{**args, "attempt": 1})
    with pytest.raises(LimitReached):
        await service.reserve(**{**args, "request_id": "r2"})
    with pytest.raises(LimitReached):
        await service.reserve(**{**args, "user_id": "2", "request_id": "r3"})


async def test_legacy_groq_rows_migrate_once_and_still_reduce_budget(clean_db):
    async with clean_db.acquire() as conn:
        await conn.execute(
            """CREATE TABLE ai_usage(id bigserial primary key,ts timestamptz default now(),
            model text,purpose text,est_cost_usd double precision);
            INSERT INTO ai_usage(model,purpose,est_cost_usd) VALUES ('legacy-model','chat',9.9)"""
        )
    await q.ensure_schema(clean_db)
    await q.ensure_schema(clean_db)
    service = AIBudgetService(pool_getter=lambda: clean_db)
    assert (await service.snapshot())["actual_micro"] == 9900000
    async with clean_db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM ai_budget_attempts") == 1
        assert await conn.fetchval("SELECT provider FROM ai_usage") == "groq"


async def test_settlement_is_idempotent_and_cache_usage_persists(clean_db):
    service = AIBudgetService(pool_getter=lambda: clean_db)
    attempt = await service.reserve(
        provider="anthropic",
        model="claude-haiku-5-5",
        purpose="intent",
        user_id=None,
        request_id="r",
        attempt=0,
        input_tokens=100,
        max_tokens=100,
    )
    await service.settle(
        attempt, "anthropic", "claude-haiku-5-5", {"input_tokens": 10, "output_tokens": 10}
    )
    with pytest.raises(ValueError):
        await q.finish(clean_db, attempt, state="released")
    assert (await service.snapshot())["actual_micro"] == 6


async def test_credit_error_actual_http_groq_response_and_real_ledger_settlement(
    clean_db, monkeypatch
):
    from aiohttp import web

    from bot.services.ai_service import AIService
    from bot.services.anthropic_client import AnthropicClient

    calls = {"claude": 0, "groq": 0}

    async def claude(request):
        calls["claude"] += 1
        body = await request.json()
        assert body["max_tokens"] == 4096
        assert body["output_config"] == {"effort": "high"}
        assert body["thinking"] == {"type": "adaptive"}
        return web.json_response({"error": {"type": "billing_error"}}, status=402)

    async def models(request):
        return web.json_response({"data": [{"id": "openai/gpt-oss-120b"}]})

    async def groq(request):
        calls["groq"] += 1
        body = await request.json()
        assert body["model"] == "openai/gpt-oss-120b"
        assert "max_completion_tokens" in body
        assert "tools" not in body
        return web.json_response(
            {
                "model": body["model"],
                "choices": [{"message": {"content": "ahoj"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
        )

    app = web.Application()
    app.router.add_post("/messages", claude)
    app.router.add_get("/models", models)
    app.router.add_post("/chat/completions", groq)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        service = AIService()
        service.anthropic_api_key = service.groq_api_key = "synthetic"
        service.supported_anthropic_models = {"claude-sonnet-5-5"}
        service.groq_base_url = f"http://127.0.0.1:{port}"
        service.attach_budget_service(AIBudgetService(pool_getter=lambda: clean_db))
        monkeypatch.setattr(
            service,
            "_anthropic_client",
            lambda: AnthropicClient("synthetic", base_url=f"http://127.0.0.1:{port}"),
        )
        await service.refresh_supported_models()
        result = await service.generate_response(
            [{"role": "user", "content": "hi"}], user_id="1", max_tokens=400
        )
        assert (result["content"], result["provider"]) == ("ahoj", "groq")
        assert calls == {"claude": 1, "groq": 1}
        async with clean_db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT provider,state,actual_micro FROM ai_budget_attempts ORDER BY created_at"
            )
        assert [(r["provider"], r["state"]) for r in rows] == [
            ("anthropic", "released"),
            ("groq", "settled"),
        ]
        assert rows[1]["actual_micro"] == 2
        # Persisted credit breaker prevents another Claude call, while a new
        # Groq attempt still needs its own priced reservation and settlement.
        await service.generate_response([{"role": "user", "content": "again"}], user_id="1")
        assert calls == {"claude": 1, "groq": 2}
    finally:
        await runner.cleanup()
