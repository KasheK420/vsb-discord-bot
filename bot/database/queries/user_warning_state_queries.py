# bot/database/queries/user_warning_state_queries.py
#
# Persistence for `user_warning_state` — the escalation counters that used to
# live only in SmartModerationService.user_warnings and therefore reset on every
# restart (docs/2026-07-28-db-kontrakt-web.md, section 4).
#
# The decay/expiry rules stay exactly where they were (the moderation service's
# hourly cleanup); this table only makes the counter survive a restart. The web
# reads it for the user profile page and never writes.
from __future__ import annotations

from datetime import datetime
from typing import Any

import asyncpg


class UserWarningStateQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the user_warning_state table. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_warning_state (
                user_id    BIGINT PRIMARY KEY,
                count      int NOT NULL DEFAULT 0,
                last_at    timestamptz,
                updated_at timestamptz NOT NULL DEFAULT now()
            );
            """)

    @staticmethod
    async def get(pool: asyncpg.Pool | None, user_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, count, last_at, updated_at FROM user_warning_state "
                "WHERE user_id = $1",
                int(user_id),
            )
        return dict(row) if row else None

    @staticmethod
    async def upsert(
        pool: asyncpg.Pool | None,
        user_id: int,
        *,
        count: int,
        last_at: datetime | None,
    ) -> None:
        """Write the current counter for a user (absolute value, not a delta)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_warning_state (user_id, count, last_at, updated_at)
                VALUES ($1, $2, $3, now())
                ON CONFLICT (user_id) DO UPDATE
                  SET count = EXCLUDED.count,
                      last_at = EXCLUDED.last_at,
                      updated_at = now()
                """,
                int(user_id),
                max(0, int(count)),
                last_at,
            )

    @staticmethod
    async def clear(pool: asyncpg.Pool | None, user_id: int) -> None:
        """Drop a user's counter (admin 'clear warnings')."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM user_warning_state WHERE user_id = $1", int(user_id))

    @staticmethod
    async def purge_older_than(pool: asyncpg.Pool | None, *, days: int) -> int:
        """
        Apply the existing decay rule to the persisted copy: rows whose last
        warning is older than the retention window are dropped, mirroring what
        the in-memory cleanup does. Returns the number of removed rows.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM user_warning_state
                 WHERE COALESCE(last_at, updated_at) < now() - ($1 || ' days')::interval
                RETURNING user_id
                """,
                str(int(days)),
            )
        return len(rows)

    @staticmethod
    async def top(pool: asyncpg.Pool | None, *, limit: int = 20) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, count, last_at FROM user_warning_state "
                "ORDER BY count DESC, last_at DESC NULLS LAST LIMIT $1",
                int(limit),
            )
        return [dict(r) for r in rows]
