# bot/database/queries/shame_queries.py
from __future__ import annotations

from typing import Any

import asyncpg

# Mapping of user-facing metric names (and a few aliases) to the underlying
# shame_stats column. Kept module-level so it can be unit-tested without a DB.
_METRIC_COLUMNS: dict[str, str] = {
    "warnings": "warnings",
    "warns": "warnings",
    "warn": "warnings",
    "kicks": "kicks",
    "kick": "kicks",
    "bans": "bans",
    "ban": "bans",
    "timeouts": "timeouts",
    "timeout": "timeouts",
}

# Stable order used by the `total` metric and for tie-breaking.
_METRIC_ORDER = ("warnings", "kicks", "bans", "timeouts")


def normalize_metric(metric: str | None) -> str:
    """Resolve a user-supplied metric string to a real shame_stats column.

    Accepts singular/plural aliases (e.g. ``warn`` -> ``warnings``) and falls
    back to ``warnings`` for anything unknown/empty. Pure (no DB), so unit
    testable.
    """
    key = (metric or "").strip().lower()
    return _METRIC_COLUMNS.get(key, "warnings")


def clamp_limit(limit: Any, *, lo: int = 1, hi: int = 20, default: int = 10) -> int:
    """Clamp a leaderboard/limit argument into ``[lo, hi]``.

    Non-numeric input falls back to ``default``. Pure helper for unit tests.
    """
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


class ShameQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS shame_stats(
              user_id BIGINT PRIMARY KEY,
              warnings INT NOT NULL DEFAULT 0,
              kicks INT NOT NULL DEFAULT 0,
              bans INT NOT NULL DEFAULT 0,
              timeouts INT NOT NULL DEFAULT 0,
              last_event_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS shame_events(
              id BIGSERIAL PRIMARY KEY,
              user_id BIGINT NOT NULL,
              kind TEXT NOT NULL,
              reason TEXT,
              at TIMESTAMPTZ NOT NULL DEFAULT now(),
              moderator_id BIGINT
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shame_user_at ON shame_events(user_id, at desc);"
            )
            # Starší schéma navěsilo `shame_stats.user_id` cizím klíčem na
            # `users(id)`. Tabulka už existuje, takže CREATE TABLE výše se
            # přeskočí a omezení tiše přežívá — moderace pak selže u každého,
            # kdo není ověřený přes SSO, tedy přesně u těch, kvůli kterým
            # moderace existuje. Navíc ON DELETE CASCADE mazal historii
            # přestupků spolu se záznamem uživatele.
            await conn.execute(
                "ALTER TABLE shame_stats DROP CONSTRAINT IF EXISTS shame_stats_user_id_fkey;"
            )

    @staticmethod
    async def _ensure_row(conn: asyncpg.Connection, user_id: int) -> None:
        """Ensure user exists in shame_stats. user_id must be int."""
        await conn.execute(
            "INSERT INTO shame_stats(user_id) VALUES($1) ON CONFLICT (user_id) DO NOTHING", user_id
        )

    @staticmethod
    async def add_event(
        pool: asyncpg.Pool,
        *,
        user_id: int,  # Must be int
        kind: str,
        reason: str | None,
        moderator_id: int | None,  # Must be int
    ) -> None:
        """Add shame event. user_id and moderator_id must be int."""
        if pool is None:
            return
        kind = kind if kind in ("warn", "kick", "ban", "timeout") else "warn"
        col = {"warn": "warnings", "kick": "kicks", "ban": "bans", "timeout": "timeouts"}[kind]

        async with pool.acquire() as conn:
            await ShameQueries._ensure_row(conn, user_id)
            await conn.execute(
                f"""
            UPDATE shame_stats SET {col} = {col} + 1, last_event_at = now() WHERE user_id=$1
            """,
                user_id,
            )
            await conn.execute(
                """
            INSERT INTO shame_events(user_id, kind, reason, at, moderator_id)
            VALUES ($1,$2,$3,now(),$4)
            """,
                user_id,
                kind,
                reason,
                moderator_id,
            )

    @staticmethod
    async def get_stats(pool: asyncpg.Pool, user_id: int) -> dict[str, Any] | None:
        """Get user shame stats. user_id must be int."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM shame_stats WHERE user_id=$1", user_id)
        return dict(row) if row else None

    @staticmethod
    async def leaderboard(
        pool: asyncpg.Pool, *, by: str = "warnings", limit: int = 10
    ) -> list[dict[str, Any]]:
        """Return the top offenders ordered by the requested metric.

        ``by`` accepts the same aliases as :func:`normalize_metric`. The
        special value ``total`` ranks by the sum of all four counters. Each row
        contains user_id + all four counters so the caller can render a full
        breakdown. Returns ``[]`` if the pool is unavailable.
        """
        if pool is None:
            return []
        limit = clamp_limit(limit)
        col = normalize_metric(by) if by != "total" else None

        if col is None:
            order_expr = "(warnings + kicks + bans + timeouts)"
        else:
            order_expr = col

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT user_id, warnings, kicks, bans, timeouts,
                       (warnings + kicks + bans + timeouts) AS total
                FROM shame_stats
                WHERE (warnings + kicks + bans + timeouts) > 0
                ORDER BY {order_expr} DESC, last_event_at DESC, user_id ASC
                LIMIT $1
                """,
                limit,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def leaderboard_since(
        pool: asyncpg.Pool, *, days: int | None, by: str = "total", limit: int = 50
    ) -> list[dict[str, Any]]:
        """Leaderboard counted from ``shame_events`` within the last ``days``.

        ``days=None`` means all time. Counting events rather than the
        cumulative ``shame_stats`` lets old offences expire from the ranking
        without deleting the history moderators still need.
        """
        if pool is None:
            return []
        limit = max(1, min(200, int(limit)))
        col = normalize_metric(by) if by != "total" else None
        order_expr = col or "total"
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT user_id,
                       count(*) FILTER (WHERE kind = 'warn')::int    AS warnings,
                       count(*) FILTER (WHERE kind = 'kick')::int    AS kicks,
                       count(*) FILTER (WHERE kind = 'ban')::int     AS bans,
                       count(*) FILTER (WHERE kind = 'timeout')::int AS timeouts,
                       count(*)::int                                 AS total,
                       max(at)                                       AS last_at
                FROM shame_events
                WHERE $1::int IS NULL OR at > now() - make_interval(days => $1::int)
                GROUP BY user_id
                ORDER BY {order_expr} DESC, last_at DESC, user_id ASC
                LIMIT $2
                """,
                days,
                limit,
            )
        return [dict(r) for r in rows if r[order_expr] > 0]

    @staticmethod
    async def get_recent_events(
        pool: asyncpg.Pool, user_id: int, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Return the most recent moderation events for a user (newest first)."""
        if pool is None:
            return []
        limit = max(1, min(50, int(limit)))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, kind, reason, at, moderator_id
                FROM shame_events
                WHERE user_id=$1
                ORDER BY at DESC
                LIMIT $2
                """,
                user_id,
                limit,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def clear_user(pool: asyncpg.Pool, user_id: int) -> int:
        """
        Delete all events for a user and zero their stats counters.
        Returns the number of deleted event rows.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn, conn.transaction():
            deleted = await conn.fetchval(
                "WITH d AS (DELETE FROM shame_events WHERE user_id=$1 RETURNING 1)"
                " SELECT count(*) FROM d",
                user_id,
            )
            await conn.execute(
                "UPDATE shame_stats SET warnings=0, kicks=0, bans=0, timeouts=0,"
                " last_event_at=now() WHERE user_id=$1",
                user_id,
            )
        return int(deleted or 0)
