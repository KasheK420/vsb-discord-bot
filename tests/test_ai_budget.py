"""Price arithmetic and fail-closed reservation policy, with no paid calls."""

from datetime import UTC, datetime

import pytest

from bot.services.ai_budget_service import (
    AIBudgetService,
    BudgetUnavailable,
    UnknownPrice,
    cost_micro_usd,
    period_bounds,
    reservation_micro_usd,
)


def test_cache_creation_and_reads_are_not_double_counted():
    usage = {
        "input_tokens": 1000,
        "output_tokens": 2000,
        "cache_creation_input_tokens": 3000,
        "cache_read_input_tokens": 4000,
        "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000},
    }
    assert cost_micro_usd("anthropic", "claude-sonnet-5-5", usage) == 32900


def test_haiku_tier_uses_total_prompt_including_cache():
    usage = {"input_tokens": 1, "cache_read_input_tokens": 100000, "output_tokens": 2}
    assert cost_micro_usd("anthropic", "claude-haiku-5-5", usage) == 5006


def test_unknown_price_and_incomplete_usage_never_mean_zero():
    with pytest.raises(UnknownPrice):
        reservation_micro_usd("groq", "unknown", 100, 100)
    with pytest.raises(ValueError):
        cost_micro_usd("anthropic", "claude-sonnet-5-5", {})


def test_reserve_worst_case_cache_write_and_all_output_tokens():
    assert reservation_micro_usd("anthropic", "claude-opus-5-5", 1000, 8192) == 171840
    assert reservation_micro_usd("groq", "openai/gpt-oss-120b", 1000, 4096) == 2608


def test_configurable_cycle_handles_february_and_original_period():
    start, end = period_bounds(datetime(2026, 3, 2, tzinfo=UTC), 31)
    assert start == datetime(2026, 2, 28, tzinfo=UTC)
    assert end == datetime(2026, 3, 31, tzinfo=UTC)


@pytest.mark.asyncio
async def test_database_absence_is_a_paid_call_block():
    service = AIBudgetService(pool_getter=lambda: None)
    with pytest.raises(BudgetUnavailable):
        await service.reserve(
            provider="anthropic",
            model="claude-sonnet-5-5",
            purpose="chat",
            user_id="1",
            request_id="r",
            attempt=0,
            input_tokens=100,
            max_tokens=100,
        )
