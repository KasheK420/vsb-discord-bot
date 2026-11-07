"""Durable AI ledger. One transaction lock serializes every budget decision.

Amounts are integer microUSD. An uncertain attempt retains its full reservation;
there is deliberately no TTL that turns a possibly billed request into free money.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

LOCK_ID = 638347260029


async def ensure_schema(pool: Any) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_budget_attempts (
              attempt_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, attempt INTEGER NOT NULL,
              period_start TIMESTAMPTZ NOT NULL, period_end TIMESTAMPTZ NOT NULL,
              provider TEXT NOT NULL CHECK(provider IN ('anthropic','groq')),
              model TEXT NOT NULL, purpose TEXT NOT NULL, user_id TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              reserved_micro BIGINT NOT NULL CHECK(reserved_micro >= 0),
              actual_micro BIGINT, usage JSONB,
              state TEXT NOT NULL DEFAULT 'reserved'
                CHECK(state IN ('reserved','uncertain','settled','released')),
              UNIQUE(request_id, provider, attempt)
            );
            CREATE INDEX IF NOT EXISTS ai_budget_attempts_period ON ai_budget_attempts(period_start);
            CREATE INDEX IF NOT EXISTS ai_budget_attempts_user ON ai_budget_attempts(user_id, created_at);
            CREATE TABLE IF NOT EXISTS ai_provider_state (
              provider TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'closed',
              reason TEXT NOT NULL DEFAULT '', retry_at TIMESTAMPTZ,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE IF NOT EXISTS ai_budget_legacy_import (
              usage_id BIGINT PRIMARY KEY
            );
        """)
        # Preserve the original per-call accounting. Mark rows explicitly as
        # Groq; insert into the durable ledger exactly once, including old
        # spend in the global/provider guards after an upgrade/restart.
        exists = await conn.fetchval("SELECT to_regclass('public.ai_usage') IS NOT NULL")
        if exists:
            await conn.execute(
                "ALTER TABLE ai_usage ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'groq'"
            )
            await conn.execute("""
                WITH imported AS (
                  INSERT INTO ai_budget_legacy_import(usage_id)
                  SELECT id FROM ai_usage ON CONFLICT DO NOTHING RETURNING usage_id
                )
                INSERT INTO ai_budget_attempts(attempt_id,request_id,attempt,period_start,period_end,
                  provider,model,purpose,created_at,reserved_micro,actual_micro,state)
                SELECT 'legacy-'||u.id, 'legacy-'||u.id, 0, date_trunc('month',u.ts),
                  date_trunc('month',u.ts)+interval '1 month', 'groq',u.model,u.purpose,u.ts,
                  CEIL(GREATEST(u.est_cost_usd,0)*1000000)::bigint,
                  CEIL(GREATEST(u.est_cost_usd,0)*1000000)::bigint,'settled'
                FROM ai_usage u JOIN imported i ON i.usage_id=u.id
                ON CONFLICT DO NOTHING
            """)
        # In-flight work from a terminated process remains charged but no
        # longer consumes the live Opus concurrency lease after 2 minutes.
        await conn.execute("""UPDATE ai_budget_attempts SET state='uncertain'
            WHERE state='reserved' AND created_at < now()-interval '2 minutes'""")


async def _totals(conn: Any, start: datetime, end: datetime) -> dict[str, Any]:
    rows = await conn.fetch(
        """
        SELECT provider,
          COALESCE(SUM(CASE WHEN state='settled' THEN actual_micro ELSE 0 END),0)::bigint AS actual,
          COALESCE(SUM(CASE WHEN state IN ('reserved','uncertain') THEN reserved_micro ELSE 0 END),0)::bigint AS reserved
        FROM ai_budget_attempts
        WHERE (created_at >= $1 AND created_at < $2)
          OR state IN ('reserved','uncertain')
        GROUP BY provider
    """,
        start,
        end,
    )
    providers = {p: {"actual": 0, "reserved": 0} for p in ("anthropic", "groq")}
    for row in rows:
        providers[row["provider"]] = {"actual": row["actual"], "reserved": row["reserved"]}
    return {
        "providers": providers,
        "actual_micro": sum(v["actual"] for v in providers.values()),
        "reserved_micro": sum(v["reserved"] for v in providers.values()),
    }


async def snapshot(pool: Any, start: datetime, end: datetime) -> dict[str, Any]:
    async with pool.acquire() as conn:
        return await _totals(conn, start, end)


async def reserve(
    pool: Any,
    *,
    attempt_id: str,
    request_id: str,
    attempt: int,
    start: datetime,
    end: datetime,
    provider: str,
    model: str,
    purpose: str,
    user_id: str | None,
    amount: int,
    total_limit: int,
    provider_limit: int,
    daily_limit: int = 30,
    opus_daily_limit: int = 5,
    opus_concurrency: int = 2,
) -> bool:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
        if await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM ai_budget_attempts WHERE attempt_id=$1)", attempt_id
        ):
            raise ValueError("Attempt identifier already used")
        totals = await _totals(conn, start, end)
        own = totals["providers"][provider]
        if (
            totals["actual_micro"] + totals["reserved_micro"] + amount > total_limit
            or own["actual"] + own["reserved"] + amount > provider_limit
        ):
            return False
        now = datetime.now(UTC)
        if user_id:
            day = now.replace(hour=0, minute=0, second=0, microsecond=0)
            # Retries/fallback consume one logical user quota slot.
            seen = await conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM ai_budget_attempts
                WHERE user_id=$1 AND request_id=$2 AND created_at >= $3)""",
                user_id,
                request_id,
                day,
            )
            count = await conn.fetchval(
                """SELECT count(DISTINCT request_id) FROM ai_budget_attempts
                WHERE user_id=$1 AND created_at >= $2""",
                user_id,
                day,
            )
            if not seen and count >= daily_limit:
                return False
            if model == "claude-opus-5-5":
                used = await conn.fetchval(
                    """SELECT count(DISTINCT request_id) FROM ai_budget_attempts
                    WHERE user_id=$1 AND model='claude-opus-5-5' AND created_at >= $2
                    AND request_id <> $3""",
                    user_id,
                    day,
                    request_id,
                )
                if used >= opus_daily_limit:
                    return False
        if model == "claude-opus-5-5":
            running = await conn.fetchval(
                """SELECT count(*) FROM ai_budget_attempts
                WHERE model='claude-opus-5-5' AND state='reserved'
                AND created_at >= $1""",
                now - timedelta(minutes=2),
            )
            if running >= opus_concurrency:
                return False
        await conn.execute(
            """INSERT INTO ai_budget_attempts
            (attempt_id,request_id,attempt,period_start,period_end,provider,model,purpose,user_id,reserved_micro)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
            attempt_id,
            request_id,
            attempt,
            start,
            end,
            provider,
            model,
            purpose,
            user_id,
            amount,
        )
        return True


async def finish(
    pool: Any,
    attempt_id: str,
    *,
    state: str,
    actual_micro: int | None = None,
    usage_json: str | None = None,
) -> None:
    if state not in ("settled", "uncertain", "released"):
        raise ValueError("Invalid attempt state")
    async with pool.acquire() as conn:
        # Immutable terminal settlement. A late usage reconciliation may settle
        # uncertain work, but two completions cannot charge it twice.
        result = await conn.execute(
            """UPDATE ai_budget_attempts SET state=$2,actual_micro=$3,usage=$4::jsonb
            WHERE attempt_id=$1 AND state IN ('reserved','uncertain')""",
            attempt_id,
            state,
            actual_micro,
            usage_json,
        )
        if result == "UPDATE 0":
            raise ValueError("Unknown or already completed attempt")


async def provider_status(pool: Any, provider: str) -> dict[str, Any]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT state,reason,retry_at FROM ai_provider_state WHERE provider=$1", provider
        )
        return dict(row) if row else {"state": "closed", "reason": "", "retry_at": None}


async def claim_provider(pool: Any, provider: str) -> bool:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
        row = await conn.fetchrow(
            "SELECT state,retry_at FROM ai_provider_state WHERE provider=$1", provider
        )
        if not row or row["state"] == "closed":
            return True
        if row["state"] in ("credit", "auth", "request"):
            return False
        now = datetime.now(UTC)
        if row["retry_at"] and row["retry_at"] > now:
            return False
        # Only one half-open probe during this lease, across all workers.
        await conn.execute(
            "UPDATE ai_provider_state SET state='probe',retry_at=$2 WHERE provider=$1",
            provider,
            now + timedelta(minutes=1),
        )
        return True


async def set_provider_state(pool: Any, provider: str, state: str, reason: str = "") -> bool:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
        old = await conn.fetchval("SELECT state FROM ai_provider_state WHERE provider=$1", provider)
        retry = datetime.now(UTC) + timedelta(minutes=5) if state == "transient" else None
        await conn.execute(
            """INSERT INTO ai_provider_state(provider,state,reason,retry_at)
            VALUES($1,$2,$3,$4) ON CONFLICT(provider) DO UPDATE
            SET state=EXCLUDED.state,reason=EXCLUDED.reason,retry_at=EXCLUDED.retry_at,updated_at=now()""",
            provider,
            state,
            reason,
            retry,
        )
        return (old or "closed") != state
