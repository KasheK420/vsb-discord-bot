"""
bot/services/groq_usage_service.py

Groq cost governance for the VSB Discord bot.

Tracks token usage of every Groq call, estimates USD cost from a conservative
per-model price table, persists rows into an on-demand `ai_usage` table and
enforces a hard monthly budget cut-off so the owner can never blow past the
~$10-15/month target.

Design notes:
- Pure cost math (`estimate_cost`, `cost_from_usage`) is side-effect free so it
  can be unit-tested without a DB or network.
- All DB access is graceful when `database_service.pool is None` (table is
  created on demand exactly like economy_queries.ensure_schema).
- Budget is read from `GROQ_MONTHLY_BUDGET_USD` (os.getenv, default 12.0).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)


def __service__():
    return GroqUsageService()


# ---------------------------------------------------------------------------
# Conservative Groq price table (USD per 1,000,000 tokens).
#
# Keyed by the *API model name* sent to Groq (result["model"] / request model).
# Prices are intentionally on the higher side of published Groq on-demand
# pricing so the budget guard errs toward stopping early rather than overspending.
# Source: Groq pricing page (https://groq.com/pricing) as of 2025.
# ---------------------------------------------------------------------------
MODEL_PRICING_USD_PER_MTOK: dict[str, dict[str, float]] = {
    # input, output
    "llama-3.1-8b-instant": {"in": 0.05, "out": 0.08},
    "llama-3.3-70b-versatile": {"in": 0.59, "out": 0.79},
    "meta-llama/llama-guard-4-12b": {"in": 0.20, "out": 0.20},
    "openai/gpt-oss-120b": {"in": 0.15, "out": 0.75},
    "openai/gpt-oss-20b": {"in": 0.10, "out": 0.50},
    "deepseek-r1-distill-llama-70b": {"in": 0.75, "out": 0.99},
    "meta-llama/llama-4-maverick-17b-128e-instruct": {"in": 0.20, "out": 0.60},
    "meta-llama/llama-4-scout-17b-16e-instruct": {"in": 0.11, "out": 0.34},
    "qwen/qwen3-32b": {"in": 0.29, "out": 0.59},
    # Legacy Groq classics — best-effort conservative estimates
    "llama3-8b-8192": {"in": 0.05, "out": 0.08},
    "llama3-70b-8192": {"in": 0.59, "out": 0.79},
    "mixtral-8x7b-32768": {"in": 0.24, "out": 0.24},
    "gemma-7b-it": {"in": 0.07, "out": 0.07},
}

# Fallback price for an unknown model: use a conservative (expensive-ish) guess
# so unexpected models still count meaningfully against the budget.
_FALLBACK_PRICE = {"in": 0.60, "out": 0.80}


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """
    Pure helper: estimate the USD cost of a single Groq call.

    Unknown models fall back to a conservative price. Negative token counts are
    clamped to 0. Returns a float in USD.
    """
    prompt_tokens = max(0, int(prompt_tokens or 0))
    completion_tokens = max(0, int(completion_tokens or 0))
    price = MODEL_PRICING_USD_PER_MTOK.get(model or "", _FALLBACK_PRICE)
    cost_in = (prompt_tokens / 1_000_000.0) * price["in"]
    cost_out = (completion_tokens / 1_000_000.0) * price["out"]
    return cost_in + cost_out


def cost_from_usage(model: str, usage: dict[str, Any] | None) -> tuple[int, int, float]:
    """
    Pure helper: extract (prompt_tokens, completion_tokens, est_cost_usd) from a
    Groq `usage` dict. Tolerates missing/None usage.
    """
    usage = usage or {}
    prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
    completion_tokens = int(usage.get("completion_tokens", 0) or 0)
    cost = estimate_cost(model, prompt_tokens, completion_tokens)
    return prompt_tokens, completion_tokens, cost


class GroqUsageService:
    """Records Groq usage and enforces a monthly USD budget."""

    def __init__(self, database_service: Any | None = None):
        # database_service may be injected (tests) or resolved lazily.
        self._db = database_service
        self._schema_ready = False
        self.embed_logger = None

        try:
            self.monthly_budget_usd = float(os.getenv("GROQ_MONTHLY_BUDGET_USD", "12.0"))
        except (TypeError, ValueError):
            self.monthly_budget_usd = 12.0

        # Warn once we cross this fraction of the budget.
        self.warn_threshold = 0.80
        self._warned_this_month = False

    # ----- wiring -----

    def _resolve_db(self):
        """Resolve the database service lazily to avoid import cycles at module load."""
        if self._db is not None:
            return self._db
        try:
            from bot.database.database_service import database_service

            self._db = database_service
        except Exception as e:  # pragma: no cover - defensive
            logger.debug("GroqUsageService: could not resolve database_service: %s", e)
            self._db = None
        return self._db

    @property
    def _pool(self):
        db = self._resolve_db()
        return getattr(db, "pool", None) if db else None

    async def setup(self, embed_logger=None) -> None:
        """Initialize: store logger and create the table if a pool exists."""
        self.embed_logger = embed_logger
        await self.ensure_schema()

    async def ensure_schema(self) -> None:
        """Create the ai_usage table on demand. No-op if pool is unavailable."""
        pool = self._pool
        if pool is None:
            logger.debug("GroqUsageService: no DB pool yet; skipping schema creation.")
            return
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_usage(
                      id BIGSERIAL PRIMARY KEY,
                      ts TIMESTAMPTZ NOT NULL DEFAULT now(),
                      model TEXT NOT NULL,
                      prompt_tokens INT NOT NULL DEFAULT 0,
                      completion_tokens INT NOT NULL DEFAULT 0,
                      est_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
                      purpose TEXT NOT NULL DEFAULT 'chat'
                    );
                    """
                )
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_usage_ts ON ai_usage(ts);"
                )
            self._schema_ready = True
        except Exception as e:
            logger.warning("GroqUsageService: ensure_schema failed: %s", e)

    # ----- recording -----

    async def record_usage(
        self,
        *,
        model: str,
        usage: dict[str, Any] | None = None,
        purpose: str = "chat",
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
    ) -> float:
        """
        Record one Groq call. Either pass the raw `usage` dict from the Groq
        response, or explicit token counts. Returns the estimated cost (USD).

        Graceful: if no DB pool is available the cost is still computed and
        returned (and logged) but not persisted.
        """
        if usage is not None:
            p_tok, c_tok, cost = cost_from_usage(model, usage)
        else:
            p_tok = max(0, int(prompt_tokens or 0))
            c_tok = max(0, int(completion_tokens or 0))
            cost = estimate_cost(model, p_tok, c_tok)

        pool = self._pool
        if pool is None:
            logger.debug(
                "GroqUsageService: pool unavailable, not persisting usage "
                "(model=%s purpose=%s cost=$%.6f).",
                model,
                purpose,
                cost,
            )
            return cost

        try:
            if not self._schema_ready:
                await self.ensure_schema()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO ai_usage(model, prompt_tokens, completion_tokens, est_cost_usd, purpose)
                    VALUES ($1, $2, $3, $4, $5)
                    """,
                    model,
                    p_tok,
                    c_tok,
                    cost,
                    purpose,
                )
        except Exception as e:
            logger.warning("GroqUsageService: record_usage persist failed: %s", e)

        # Soft warning at the warn threshold.
        try:
            await self._maybe_warn()
        except Exception:  # pragma: no cover - never let logging break the call
            pass

        return cost

    # ----- aggregation / budget -----

    @staticmethod
    def _month_start(now: datetime | None = None) -> datetime:
        now = now or datetime.now(timezone.utc)
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    async def month_spend_usd(self) -> float:
        """Total estimated spend (USD) since the start of the current month."""
        pool = self._pool
        if pool is None:
            return 0.0
        try:
            async with pool.acquire() as conn:
                val = await conn.fetchval(
                    """
                    SELECT COALESCE(SUM(est_cost_usd), 0)
                    FROM ai_usage
                    WHERE ts >= $1
                    """,
                    self._month_start(),
                )
            return float(val or 0.0)
        except Exception as e:
            logger.warning("GroqUsageService: month_spend_usd failed: %s", e)
            return 0.0

    async def month_breakdown(self) -> dict[str, Any]:
        """
        Detailed breakdown for the current month:
        {
          "total_usd": float,
          "total_prompt_tokens": int,
          "total_completion_tokens": int,
          "by_purpose": {purpose: {"cost": float, "prompt": int, "completion": int}},
          "by_model": {model: {"cost": float, "prompt": int, "completion": int}},
        }
        """
        empty = {
            "total_usd": 0.0,
            "total_prompt_tokens": 0,
            "total_completion_tokens": 0,
            "by_purpose": {},
            "by_model": {},
        }
        pool = self._pool
        if pool is None:
            return empty
        try:
            start = self._month_start()
            async with pool.acquire() as conn:
                purpose_rows = await conn.fetch(
                    """
                    SELECT purpose,
                           COALESCE(SUM(est_cost_usd), 0) AS cost,
                           COALESCE(SUM(prompt_tokens), 0) AS prompt,
                           COALESCE(SUM(completion_tokens), 0) AS completion
                    FROM ai_usage
                    WHERE ts >= $1
                    GROUP BY purpose
                    ORDER BY cost DESC
                    """,
                    start,
                )
                model_rows = await conn.fetch(
                    """
                    SELECT model,
                           COALESCE(SUM(est_cost_usd), 0) AS cost,
                           COALESCE(SUM(prompt_tokens), 0) AS prompt,
                           COALESCE(SUM(completion_tokens), 0) AS completion
                    FROM ai_usage
                    WHERE ts >= $1
                    GROUP BY model
                    ORDER BY cost DESC
                    """,
                    start,
                )
        except Exception as e:
            logger.warning("GroqUsageService: month_breakdown failed: %s", e)
            return empty

        by_purpose: dict[str, Any] = {}
        by_model: dict[str, Any] = {}
        total_cost = 0.0
        total_p = 0
        total_c = 0
        for r in purpose_rows:
            by_purpose[r["purpose"]] = {
                "cost": float(r["cost"] or 0.0),
                "prompt": int(r["prompt"] or 0),
                "completion": int(r["completion"] or 0),
            }
        for r in model_rows:
            by_model[r["model"]] = {
                "cost": float(r["cost"] or 0.0),
                "prompt": int(r["prompt"] or 0),
                "completion": int(r["completion"] or 0),
            }
            total_cost += float(r["cost"] or 0.0)
            total_p += int(r["prompt"] or 0)
            total_c += int(r["completion"] or 0)

        return {
            "total_usd": total_cost,
            "total_prompt_tokens": total_p,
            "total_completion_tokens": total_c,
            "by_purpose": by_purpose,
            "by_model": by_model,
        }

    async def remaining_usd(self) -> float:
        """Remaining budget this month (can be negative if over budget)."""
        return self.monthly_budget_usd - await self.month_spend_usd()

    async def is_over_budget(self) -> bool:
        """True when this month's estimated spend has reached the budget."""
        # A non-positive budget means "no AI allowed" / fully disabled.
        if self.monthly_budget_usd <= 0:
            return True
        return (await self.month_spend_usd()) >= self.monthly_budget_usd

    async def usage_fraction(self) -> float:
        """Fraction of budget consumed this month (0.0..n)."""
        if self.monthly_budget_usd <= 0:
            return 1.0
        return (await self.month_spend_usd()) / self.monthly_budget_usd

    async def _maybe_warn(self) -> None:
        """Emit a warning log once we cross the warn threshold (e.g. 80%)."""
        frac = await self.usage_fraction()
        if frac >= self.warn_threshold and not self._warned_this_month:
            self._warned_this_month = True
            spend = await self.month_spend_usd()
            logger.warning(
                "GroqUsageService: AI spend at %.0f%% of budget ($%.2f / $%.2f).",
                frac * 100,
                spend,
                self.monthly_budget_usd,
            )
            if self.embed_logger:
                try:
                    from bot.services.logging_service import LogLevel

                    await self.embed_logger.log_custom(
                        service="AI Cost",
                        title="Groq Budget Warning",
                        description=(
                            f"AI spend reached {frac * 100:.0f}% of the monthly budget."
                        ),
                        level=LogLevel.WARNING,
                        fields={
                            "Spent": f"${spend:.2f}",
                            "Budget": f"${self.monthly_budget_usd:.2f}",
                            "Remaining": f"${self.monthly_budget_usd - spend:.2f}",
                        },
                    )
                except Exception:  # pragma: no cover
                    pass
        elif frac < self.warn_threshold:
            # Reset the warn latch when spend drops (e.g. new month).
            self._warned_this_month = False
