# bot/database/queries/scheduled_messages_queries.py
#
# Persistence for `scheduled_messages`: scheduled and recurring messages
# (contract docs/2026-07-28-db-kontrakt-web.md §7).
#
# Ownership split (same pattern as `panel_publish_queue`):
#   * the WEB writes the SPEC: name, channel_id, payload, schedule_kind, run_at,
#     cron_expr, interval_min, enabled, created_by, and on every schedule change
#     it nulls `next_run_at`, which means "recompute";
#   * the BOT writes the RESULT: next_run_at, last_run_at, run_count, last_error
#     and (only for one-off and unschedulable plans) `enabled = false`.
#
# Rows are never deleted automatically; only a person on the web may delete a
# scheduled message. Every method tolerates ``pool is None``, so a database
# outage means "nothing is sent", not a bot crash.
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg

VALID_KINDS = ("once", "cron", "interval")


class ScheduledMessagesQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the table and indexes. Idempotent, runs at bot startup."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id            BIGSERIAL PRIMARY KEY,
                created_at    timestamptz NOT NULL DEFAULT now(),
                updated_at    timestamptz NOT NULL DEFAULT now(),
                name          text NOT NULL,
                channel_id    BIGINT NOT NULL,
                payload       jsonb NOT NULL DEFAULT '{}',
                schedule_kind text NOT NULL DEFAULT 'once'
                              CHECK (schedule_kind IN ('once','cron','interval')),
                run_at        timestamptz,
                cron_expr     text,
                interval_min  int,
                enabled       boolean NOT NULL DEFAULT false,
                last_run_at   timestamptz,
                next_run_at   timestamptz,
                last_error    text,
                run_count     int NOT NULL DEFAULT 0,
                created_by    BIGINT
            );
            """)
            # Due rows are only searched among enabled ones; a partial index is
            # exactly what this query needs.
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS sched_msg_due_idx "
                "ON scheduled_messages (next_run_at) WHERE enabled;"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS sched_msg_updated_idx "
                "ON scheduled_messages (updated_at DESC);"
            )

    @staticmethod
    async def fetch_active(pool: asyncpg.Pool | None, *, limit: int = 200) -> list[dict[str, Any]]:
        """
        Enabled schedules that are either due or have no computed `next_run_at`.

        The second condition is how the web says "I changed the schedule": it
        sets `next_run_at = NULL` and the bot recomputes it on the next pass. No
        other signal between the web and the bot is needed.
        """
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM scheduled_messages
                 WHERE enabled
                   AND (next_run_at IS NULL OR next_run_at <= now())
                 ORDER BY next_run_at ASC NULLS FIRST, id ASC
                 LIMIT $1
                """,
                int(limit),
            )
        return [_decode(r) for r in rows]

    @staticmethod
    async def set_next_run(
        pool: asyncpg.Pool | None,
        row_id: int,
        next_run_at: datetime | None,
        *,
        error: str | None = None,
    ) -> None:
        """Store the recomputed run time (and, if any, the reason there is none)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET next_run_at = $2, last_error = $3
                 WHERE id = $1
                """,
                int(row_id),
                next_run_at,
                (error[:1000] if error else None),
            )

    @staticmethod
    async def mark_sent(
        pool: asyncpg.Pool | None,
        row_id: int,
        *,
        sent_at: datetime,
        next_run_at: datetime | None,
        disable: bool = False,
    ) -> None:
        """
        Sent: advance `last_run_at`, the counter and the next run time.

        ``disable`` is for one-off messages: after sending, the schedule is
        disabled so it cannot be re-run by accident when someone touches
        `next_run_at`.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET last_run_at = $2,
                       next_run_at = $3,
                       run_count   = run_count + 1,
                       last_error  = NULL,
                       enabled     = CASE WHEN $4 THEN false ELSE enabled END
                 WHERE id = $1
                """,
                int(row_id),
                sent_at,
                next_run_at,
                bool(disable),
            )

    @staticmethod
    async def mark_failed(
        pool: asyncpg.Pool | None,
        row_id: int,
        error: str,
        *,
        next_run_at: datetime | None = None,
        disable: bool = False,
    ) -> None:
        """
        Failed: store a Czech reason on the row.

        `next_run_at` advances even on error. Not advancing it would mean a due
        schedule with a deleted channel is retried every thirty seconds forever,
        flooding the log.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET last_error  = $2,
                       next_run_at = $3,
                       enabled     = CASE WHEN $4 THEN false ELSE enabled END
                 WHERE id = $1
                """,
                int(row_id),
                str(error)[:1000],
                next_run_at,
                bool(disable),
            )

    @staticmethod
    async def create(
        pool: asyncpg.Pool | None,
        *,
        name: str,
        channel_id: int,
        payload: dict[str, Any] | None,
        schedule_kind: str,
        run_at: datetime | None = None,
        cron_expr: str | None = None,
        interval_min: int | None = None,
        enabled: bool = False,
        created_by: int | None = None,
    ) -> int | None:
        """INSERT (helper for the bot and tests; the web writes its own SQL)."""
        kind = str(schedule_kind).lower()
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid schedule_kind: {schedule_kind!r}")
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO scheduled_messages
                    (name, channel_id, payload, schedule_kind, run_at, cron_expr,
                     interval_min, enabled, created_by)
                VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, $9)
                RETURNING id
                """,
                str(name)[:200],
                int(channel_id),
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                kind,
                run_at,
                cron_expr,
                int(interval_min) if interval_min else None,
                bool(enabled),
                int(created_by) if created_by else None,
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def counts(pool: asyncpg.Pool | None) -> dict[str, int]:
        """{'celkem', 'zapnuto', 'chybne'}: for /diag and the health overview."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE enabled) AS active,
                       count(*) FILTER (WHERE last_error IS NOT NULL) AS failing
                  FROM scheduled_messages
                """)
        if not row:
            return {}
        return {
            "celkem": int(row["total"]),
            "zapnuto": int(row["active"]),
            "chybne": int(row["failing"]),
        }


def _decode(row: Any) -> dict[str, Any]:
    """Row -> dict with `payload` guaranteed to be a dict (asyncpg returns jsonb as text)."""
    out = dict(row)
    payload = out.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    out["payload"] = payload if isinstance(payload, dict) else {}
    return out
