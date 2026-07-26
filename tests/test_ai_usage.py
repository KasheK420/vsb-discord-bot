"""
Unit tests for Groq cost governance (bot.services.groq_usage_service).

Covers the pure, DB-free logic:
- per-model price calculation from usage
- cost_from_usage extraction (incl. unknown model fallback)
- month_spend aggregation via a mocked asyncpg pool
- is_over_budget / remaining_usd boundary behaviour
- graceful behaviour when there is no DB pool

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_usage.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.groq_usage_service import (  # noqa: E402
    MODEL_PRICING_USD_PER_MTOK,
    GroqUsageService,
    cost_from_usage,
    estimate_cost,
)

# --------------------------------------------------------------------------- #
# Pure cost math
# --------------------------------------------------------------------------- #


def test_estimate_cost_known_model():
    # llama-3.1-8b-instant: in 0.05, out 0.08 per MTok
    cost = estimate_cost("llama-3.1-8b-instant", 1_000_000, 1_000_000)
    assert cost == pytest.approx(0.05 + 0.08)


def test_estimate_cost_scales_linearly():
    cost = estimate_cost("llama-3.1-8b-instant", 500_000, 0)
    assert cost == pytest.approx(0.05 * 0.5)


def test_estimate_cost_unknown_model_uses_conservative_fallback():
    cost = estimate_cost("totally-made-up-model", 1_000_000, 1_000_000)
    # fallback is 0.60 in / 0.80 out
    assert cost == pytest.approx(0.60 + 0.80)


def test_estimate_cost_clamps_negative_tokens():
    assert estimate_cost("llama-3.1-8b-instant", -100, -100) == 0.0


def test_cost_from_usage_extracts_tokens_and_cost():
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 2_000_000, "total_tokens": 3_000_000}
    p, c, cost = cost_from_usage("llama-3.1-8b-instant", usage)
    assert p == 1_000_000
    assert c == 2_000_000
    assert cost == pytest.approx(0.05 * 1 + 0.08 * 2)


def test_cost_from_usage_handles_none_usage():
    p, c, cost = cost_from_usage("llama-3.1-8b-instant", None)
    assert (p, c, cost) == (0, 0, 0.0)


def test_pricing_table_has_required_models():
    # Only models Groq still serves. Llama 4 Scout was removed here when Groq
    # decommissioned it on 2026-07-17; see tests/test_ai_models.py.
    required = [
        "llama-3.1-8b-instant",
        "llama-3.3-70b-versatile",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    for m in required:
        assert m in MODEL_PRICING_USD_PER_MTOK
        assert {"in", "out"} <= set(MODEL_PRICING_USD_PER_MTOK[m])


# --------------------------------------------------------------------------- #
# Mock asyncpg pool for aggregation tests
# --------------------------------------------------------------------------- #


class _FakeConn:
    def __init__(self, total_spend: float):
        self._total = total_spend
        self.executed: list[str] = []

    async def execute(self, q, *args):
        self.executed.append(q)
        return "INSERT 0 1"

    async def fetchval(self, q, *args):
        # SUM(est_cost_usd) query
        return self._total

    async def fetch(self, q, *args):
        return []


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, total_spend: float = 0.0):
        self.conn = _FakeConn(total_spend)

    def acquire(self):
        return _AcquireCtx(self.conn)


class _FakeDB:
    def __init__(self, pool):
        self.pool = pool


def _service_with_spend(spend: float, budget: float = 12.0) -> GroqUsageService:
    svc = GroqUsageService(database_service=_FakeDB(_FakePool(spend)))
    svc.monthly_budget_usd = budget
    svc._schema_ready = True  # skip CREATE TABLE in record_usage tests
    return svc


# --------------------------------------------------------------------------- #
# Budget aggregation / boundaries
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_month_spend_reads_pool():
    svc = _service_with_spend(3.5)
    assert await svc.month_spend_usd() == pytest.approx(3.5)


@pytest.mark.asyncio
async def test_remaining_usd():
    svc = _service_with_spend(4.0, budget=12.0)
    assert await svc.remaining_usd() == pytest.approx(8.0)


@pytest.mark.asyncio
async def test_is_over_budget_below():
    svc = _service_with_spend(11.99, budget=12.0)
    assert await svc.is_over_budget() is False


@pytest.mark.asyncio
async def test_is_over_budget_at_boundary():
    # spend == budget is "over" (>=)
    svc = _service_with_spend(12.0, budget=12.0)
    assert await svc.is_over_budget() is True


@pytest.mark.asyncio
async def test_is_over_budget_above():
    svc = _service_with_spend(50.0, budget=12.0)
    assert await svc.is_over_budget() is True


@pytest.mark.asyncio
async def test_zero_budget_means_disabled():
    svc = _service_with_spend(0.0, budget=0.0)
    assert await svc.is_over_budget() is True


@pytest.mark.asyncio
async def test_usage_fraction():
    svc = _service_with_spend(6.0, budget=12.0)
    assert await svc.usage_fraction() == pytest.approx(0.5)


# --------------------------------------------------------------------------- #
# Graceful no-pool behaviour
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_record_usage_without_pool_returns_cost():
    svc = GroqUsageService(database_service=_FakeDB(None))
    cost = await svc.record_usage(
        model="llama-3.1-8b-instant",
        usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
        purpose="chat",
    )
    assert cost == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_month_spend_without_pool_is_zero():
    svc = GroqUsageService(database_service=_FakeDB(None))
    assert await svc.month_spend_usd() == 0.0


@pytest.mark.asyncio
async def test_record_usage_persists_with_pool():
    svc = _service_with_spend(0.0)
    cost = await svc.record_usage(
        model="openai/gpt-oss-120b",
        usage={"prompt_tokens": 1000, "completion_tokens": 500},
        purpose="chat",
    )
    assert cost > 0
    # An INSERT was issued against the fake connection.
    assert any("INSERT INTO ai_usage" in q for q in svc._db.pool.conn.executed)
