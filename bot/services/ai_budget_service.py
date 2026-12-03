"""Provider-aware fixed-point pricing and durable, fail-closed AI reservations."""

from __future__ import annotations

import calendar
import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any

from bot.database.queries import ai_budget_queries as queries


class BudgetUnavailable(RuntimeError):
    """Accounting is unavailable: dispatching a paid request is forbidden."""


class LimitReached(RuntimeError):
    """An atomic reservation would exceed a provider, total, or person quota."""


class UnknownPrice(ValueError):
    """A model without a verified price may not receive paid traffic."""


# USD / million tokens equals microUSD / token. No float arithmetic.
PRICES = {
    ("anthropic", "claude-opus-5-5"): ("4", "20", "5", "8", "0.20"),
    ("anthropic", "claude-sonnet-5-5"): ("2", "10", "2.5", "4", "0.10"),
    ("anthropic", "claude-haiku-5-5"): ("0.1", "0.5", "0.125", "0.20", "0.01"),
    ("groq", "openai/gpt-oss-120b"): ("0.15", "0.60", "0", "0", "0"),
    ("groq", "openai/gpt-oss-20b"): ("0.075", "0.30", "0", "0", "0"),
    # Groq official model pricing verified 2026-10-30; preview, with stable backups.
    ("groq", "qwen/qwen3.8-27b"): ("0.80", "4.00", "0", "0", "0"),
}


def _price(provider: str, model: str, total_input: int) -> tuple[Decimal, ...]:
    row = PRICES.get((provider, model))
    if row is None:
        raise UnknownPrice("Model has no verified paid price")
    if model == "claude-haiku-5-5" and total_input > 100000:
        row = ("0.5", "2.5", "0.625", "1", "0.05")
    return tuple(Decimal(v) for v in row)


def _tokens(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Invalid token usage")
    return value


def _ceil(amount: Decimal) -> int:
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def cost_micro_usd(provider: str, model: str, usage: dict[str, Any] | None) -> int:
    if not isinstance(usage, dict):
        raise ValueError("Missing provider usage")
    if provider == "groq":
        prompt = _tokens(usage.get("prompt_tokens"))
        # Groq completion_tokens includes charged reasoning tokens. Do not add
        # completion_tokens_details.reasoning_tokens a second time.
        output = _tokens(usage.get("completion_tokens"))
        price = _price(provider, model, prompt)
        return _ceil(prompt * price[0] + output * price[1])
    prompt, output = _tokens(usage.get("input_tokens")), _tokens(usage.get("output_tokens"))
    creation = _tokens(usage.get("cache_creation_input_tokens", 0))
    read = _tokens(usage.get("cache_read_input_tokens", 0))
    split = usage.get("cache_creation") or {}
    if not isinstance(split, dict):
        raise ValueError("Invalid cache usage")
    one_hour = _tokens(split.get("ephemeral_1h_input_tokens", 0))
    five_min = _tokens(split.get("ephemeral_5m_input_tokens", 0))
    if five_min + one_hour > creation:
        raise ValueError("Inconsistent cache creation usage")
    # An unspecified cache duration is conservatively priced at one hour.
    one_hour += creation - five_min - one_hour
    price = _price(provider, model, prompt + creation + read)
    return _ceil(
        prompt * price[0]
        + output * price[1]
        + five_min * price[2]
        + one_hour * price[3]
        + read * price[4]
    )


def reservation_micro_usd(provider: str, model: str, input_tokens: int, max_tokens: int) -> int:
    prompt, output = _tokens(input_tokens), _tokens(max_tokens)
    price = _price(provider, model, prompt)
    # Assume no cache hit. A possible hour-long write costs more than new input.
    return _ceil(prompt * max(price[0], price[2], price[3]) + output * price[1])


def period_bounds(now: datetime | None = None, cycle_day: int = 1) -> tuple[datetime, datetime]:
    now = now or datetime.now(UTC)
    day = max(1, min(31, cycle_day))

    def boundary(year: int, month: int) -> datetime:
        return datetime(year, month, min(day, calendar.monthrange(year, month)[1]), tzinfo=UTC)

    start = boundary(now.year, now.month)
    if now < start:
        year, month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        start = boundary(year, month)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    return start, boundary(year, month)


class AIBudgetService:
    """Facade over the durable ledger: reserve before a call, settle after, fail closed."""

    def __init__(self, *, pool_getter: Callable[[], Any] | None = None, config: Any = None) -> None:
        self._pool_getter = pool_getter
        self.config = config
        self._schema_ready = False
        self.monthly_budget_usd = float(
            min(Decimal(str(getattr(config, "ai_monthly_budget_usd", 200))), Decimal(200))
        )

    def _pool(self) -> Any:
        if self._pool_getter is not None:
            pool = self._pool_getter()
        else:
            from bot.database.database_service import database_service

            pool = database_service.pool
        if pool is None:
            raise BudgetUnavailable("AI účetnictví je nedostupné; placené volání je pozastaveno.")
        return pool

    def bounds(self) -> tuple[datetime, datetime]:
        return period_bounds(cycle_day=getattr(self.config, "ai_budget_cycle_day", 1))

    async def setup(self, embed_logger: Any = None) -> None:
        await self._ready()

    async def _ready(self) -> Any:
        try:
            pool = self._pool()
            if not self._schema_ready:
                await queries.ensure_schema(pool)
                self._schema_ready = True
            return pool
        except Exception as exc:
            if isinstance(exc, BudgetUnavailable):
                raise
            raise BudgetUnavailable("AI účetní evidence není dostupná.") from None

    async def reserve(
        self,
        *,
        provider: str,
        model: str,
        purpose: str,
        user_id: str | None,
        request_id: str,
        attempt: int,
        input_tokens: int,
        max_tokens: int,
    ) -> str:
        amount = reservation_micro_usd(provider, model, input_tokens, max_tokens)
        pool = await self._ready()
        start, end = self.bounds()
        attempt_id = f"{request_id}:{provider}:{attempt}"
        hard = 190 if provider == "anthropic" else 10
        configured = getattr(self.config, f"{provider}_monthly_budget_usd", hard)
        cap = min(Decimal(str(configured)), Decimal(hard))
        total_cap = min(
            Decimal(str(getattr(self.config, "ai_monthly_budget_usd", 200))), Decimal(200)
        )
        try:
            allowed = await queries.reserve(
                pool,
                attempt_id=attempt_id,
                request_id=request_id,
                attempt=attempt,
                start=start,
                end=end,
                provider=provider,
                model=model,
                purpose=purpose,
                user_id=user_id,
                amount=amount,
                provider_limit=int(cap * 1000000),
                total_limit=int(total_cap * 1000000),
                daily_limit=getattr(self.config, "ai_daily_user_limit", 30),
                opus_daily_limit=getattr(self.config, "ai_opus_daily_user_limit", 5),
                opus_concurrency=getattr(self.config, "ai_opus_concurrency", 2),
            )
        except Exception:
            raise BudgetUnavailable("AI rezervaci nelze bezpečně uložit.") from None
        if not allowed:
            raise LimitReached("AI rozpočet nebo osobní kvóta jsou vyčerpané.")
        return attempt_id

    async def settle(
        self, attempt_id: str, provider: str, model: str, usage: dict[str, Any] | None
    ) -> None:
        try:
            amount = cost_micro_usd(provider, model, usage)
        except (ValueError, TypeError):
            await self.finish(attempt_id, "uncertain")
            return
        try:
            await queries.finish(
                await self._ready(),
                attempt_id,
                state="settled",
                actual_micro=amount,
                usage_json=json.dumps(usage),
            )
        except Exception:
            # Original durable reservation remains, even if the response was
            # received while the database disappeared.
            raise BudgetUnavailable("Usage nelze vyúčtovat; rezervace zůstává blokovaná.") from None

    async def finish(self, attempt_id: str, state: str) -> None:
        try:
            await queries.finish(await self._ready(), attempt_id, state=state)
        except Exception:
            raise BudgetUnavailable("Stav pokusu nelze bezpečně uložit.") from None

    async def snapshot(self) -> dict[str, Any]:
        try:
            return await queries.snapshot(await self._ready(), *self.bounds())
        except Exception:
            raise BudgetUnavailable("AI rozpočet nelze načíst.") from None

    async def policy_spend(self) -> int:
        data = await self.snapshot()
        current = data["actual_micro"] + data["reserved_micro"]
        start, end = self.bounds()
        elapsed = (datetime.now(UTC) - start).total_seconds()
        if elapsed >= 3 * 86400:
            projected = data["actual_micro"] * (end - start).total_seconds() / elapsed
            if projected > 190000000:
                return max(current, 160000001)
        return current

    async def month_spend_usd(self) -> float:
        return (await self.snapshot())["actual_micro"] / 1000000

    async def is_over_budget(self) -> bool:
        snapshot = await self.snapshot()
        return snapshot["actual_micro"] + snapshot["reserved_micro"] >= int(
            self.monthly_budget_usd * 1000000
        )

    async def usage_fraction(self) -> float:
        snapshot = await self.snapshot()
        return (snapshot["actual_micro"] + snapshot["reserved_micro"]) / 200000000

    async def claim_provider(self, provider: str) -> bool:
        try:
            return await queries.claim_provider(await self._ready(), provider)
        except Exception:
            raise BudgetUnavailable("Stav AI providera nelze ověřit.") from None

    async def provider_state(self, provider: str) -> dict[str, Any]:
        return await queries.provider_status(await self._ready(), provider)

    async def set_provider_state(self, provider: str, state: str, reason: str = "") -> bool:
        try:
            return await queries.set_provider_state(await self._ready(), provider, state, reason)
        except Exception:
            raise BudgetUnavailable("Stav AI providera nelze uložit.") from None

    async def month_breakdown(self) -> dict[str, Any]:
        data = await self.snapshot()
        pool = await self._ready()
        start, end = self.bounds()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT provider,model,purpose,
                COALESCE(SUM(actual_micro),0)::bigint AS cost,
                COALESCE(SUM(COALESCE((usage->>'input_tokens')::bigint,(usage->>'prompt_tokens')::bigint)),0)::bigint AS prompt,
                COALESCE(SUM(COALESCE((usage->>'output_tokens')::bigint,(usage->>'completion_tokens')::bigint)),0)::bigint AS completion
                FROM ai_budget_attempts WHERE created_at >= $1 AND created_at < $2
                GROUP BY provider,model,purpose""",
                start,
                end,
            )
            today_micro = await conn.fetchval(
                """SELECT COALESCE(SUM(actual_micro),0)::bigint
                FROM ai_budget_attempts WHERE state='settled' AND created_at >= $1""",
                datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0),
            )
        by_model: dict[str, dict[str, int | float]] = {}
        by_purpose: dict[str, dict[str, int | float]] = {}
        for row in rows:
            for dest, key in (
                (by_model, f"{row['provider']}/{row['model']}"),
                (by_purpose, row["purpose"]),
            ):
                entry = dest.setdefault(key, {"cost": 0.0, "prompt": 0, "completion": 0})
                entry["cost"] += row["cost"] / 1000000
                entry["prompt"] += row["prompt"]
                entry["completion"] += row["completion"]
        return {
            **data,
            "total_usd": data["actual_micro"] / 1000000,
            "reserved_usd": data["reserved_micro"] / 1000000,
            "by_provider": data["providers"],
            "by_model": by_model,
            "by_purpose": by_purpose,
            "total_prompt_tokens": sum(v["prompt"] for v in by_model.values()),
            "total_completion_tokens": sum(v["completion"] for v in by_model.values()),
            "today_usd": today_micro / 1000000,
            "projection_usd": (
                (
                    data["actual_micro"]
                    / 1000000
                    * (end - start).total_seconds()
                    / max((datetime.now(UTC) - start).total_seconds(), 1)
                )
                if (datetime.now(UTC) - start).days >= 3
                else None
            ),
            "provider_states": {
                provider: await self.provider_state(provider) for provider in ("anthropic", "groq")
            },
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
        }
