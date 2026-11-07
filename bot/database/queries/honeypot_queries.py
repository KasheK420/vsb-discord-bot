# bot/database/queries/honeypot_queries.py
#
# Persistence for the honeypot channel's escalation counter.
#
# The counter is per (guild, user) and never resets on its own: there is no
# legitimate reason to post in a trap channel, so a second hit months later is
# either a re-compromised account or someone testing the bot — escalation is
# right in both cases. Admins can still clear it manually via /honeypot reset.
#
# Every method tolerates ``pool is None`` so the bot keeps working when the DB
# is down; the honeypot then degrades to "always first offence", which fails
# safe (mute, not ban).
from __future__ import annotations

from typing import Any

import asyncpg


class HoneypotQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS honeypot_offenses(
              guild_id     BIGINT NOT NULL,
              user_id      BIGINT NOT NULL,
              offense_count INT NOT NULL DEFAULT 0,
              first_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
              last_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
              last_action  TEXT,
              PRIMARY KEY (guild_id, user_id)
            );
            """)

    @staticmethod
    async def record_offense(
        pool: asyncpg.Pool | None, *, guild_id: int, user_id: int, action: str
    ) -> int:
        """
        Increment and return the user's new offence count.

        Returns 1 when the DB is unavailable so the caller applies the mildest
        action (mute) rather than escalating blindly to a ban.
        """
        if pool is None:
            return 1
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO honeypot_offenses(guild_id, user_id, offense_count, last_action)
                VALUES ($1, $2, 1, $3)
                ON CONFLICT (guild_id, user_id) DO UPDATE
                  SET offense_count = honeypot_offenses.offense_count + 1,
                      last_seen     = now(),
                      last_action   = EXCLUDED.last_action
                RETURNING offense_count
                """,
                guild_id,
                user_id,
                action,
            )
        return int(row["offense_count"]) if row else 1

    @staticmethod
    async def peek_offense_count(pool: asyncpg.Pool | None, *, guild_id: int, user_id: int) -> int:
        """Current count without incrementing (used by /honeypot check)."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT offense_count FROM honeypot_offenses WHERE guild_id=$1 AND user_id=$2",
                guild_id,
                user_id,
            )
        return int(row["offense_count"]) if row else 0

    @staticmethod
    async def reset_user(pool: asyncpg.Pool | None, *, guild_id: int, user_id: int) -> bool:
        """Clear one user's counter. True iff a row was removed."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM honeypot_offenses WHERE guild_id=$1 AND user_id=$2",
                guild_id,
                user_id,
            )
        return res.rsplit(" ", 1)[-1] != "0"

    @staticmethod
    async def stats(pool: asyncpg.Pool | None, *, guild_id: int) -> dict[str, Any]:
        """
        Summary for the counter in the warning panel.

        One query instead of four: the panel is redrawn even in the middle of a
        spam wave, which is exactly when the database should not be held up.

        ``COUNT(*)`` is the number of **accounts**, ``SUM(offense_count)`` the
        number of **messages**. The panel shows the former, because "how many
        people has it caught" is a question about accounts, not messages.

        When the DB is unavailable, all zeros are returned; the panel then hides
        the counter instead of claiming the trap has never caught anything.
        """
        empty = {"users": 0, "offenses": 0, "last_seen": None, "last_30d": 0, "ok": False}
        if pool is None:
            return empty
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT COUNT(*)                        AS users,
                       COALESCE(SUM(offense_count), 0) AS offenses,
                       MAX(last_seen)                  AS last_seen,
                       COUNT(*) FILTER (
                           WHERE last_seen > now() - INTERVAL '30 days'
                       )                               AS last_30d
                FROM honeypot_offenses
                WHERE guild_id = $1
                """,
                guild_id,
            )
        if row is None:
            return empty
        return {
            "users": int(row["users"] or 0),
            "offenses": int(row["offenses"] or 0),
            "last_seen": row["last_seen"],
            "last_30d": int(row["last_30d"] or 0),
            "ok": True,
        }

    @staticmethod
    async def list_offenders(
        pool: asyncpg.Pool | None, *, guild_id: int, limit: int = 25
    ) -> list[dict[str, Any]]:
        """Most recent offenders first (used by /honeypot list)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM honeypot_offenses
                WHERE guild_id=$1
                ORDER BY last_seen DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )
        return [dict(r) for r in rows]
