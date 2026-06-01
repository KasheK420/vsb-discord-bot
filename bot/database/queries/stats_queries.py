# bot/database/queries/stats_queries.py
#
# Lightweight, AGGREGATED activity statistics. Unlike a per-message log, this
# stores only daily counters so the tables stay tiny even on a busy guild:
#   * stats_daily         — per (date, guild) message count + active-user count.
#   * stats_channel_daily — per (date, channel) message count.
#   * stats_membership    — per (date, guild) joins + leaves (growth/retention).
#   * stats_voice         — per (date, user) accumulated voice seconds.
#
# The cog buffers counts in memory and flushes here periodically (UPSERT with
# additive ON CONFLICT), so a single busy minute is a handful of UPSERTs rather
# than thousands of inserts. Every method tolerates ``pool is None`` gracefully
# (no-op / empty) so the bot keeps running when the DB is unavailable.
from __future__ import annotations

from datetime import date as _date, datetime, timezone
from typing import Any, Iterable

import asyncpg


# --------------------------------------------------------------------------- #
# Pure helpers (no DB, no Discord) — unit-tested in tests/test_stats.py
# --------------------------------------------------------------------------- #

def utc_today_iso() -> str:
    """Dnešní datum v UTC jako ISO string (``YYYY-MM-DD``).

    Sběr i čtení musí používat *stejnou* časovou zónu jako DB (`CURRENT_DATE`
    běží v UTC), jinak se kolem půlnoci zprávy započítají do jiného dne, než
    v jakém je pak agregace čte. Proto všude používáme UTC, ne lokální čas.
    """
    return datetime.now(timezone.utc).date().isoformat()

def merge_message_buffer(
    buf: dict[tuple[str, int], int],
    key: tuple[str, int],
    inc: int = 1,
) -> dict[tuple[str, int], int]:
    """Additively merge a single (key -> count) increment into ``buf`` in place.

    ``key`` is an opaque hashable, e.g. ``(date_iso, guild_id)`` for the daily
    counter or ``(date_iso, channel_id)`` for the per-channel counter. Returns
    the same dict for convenience. Negative/zero ``inc`` is allowed but a
    missing key starts at 0.
    """
    buf[key] = buf.get(key, 0) + inc
    return buf


def compute_growth(joins: int, leaves: int) -> int:
    """Net member growth over a period: ``joins - leaves`` (may be negative)."""
    return int(joins) - int(leaves)


def top_n(
    items: Iterable[tuple[Any, int]],
    n: int,
) -> list[tuple[Any, int]]:
    """Return the ``n`` highest-count entries, sorted by count desc.

    Ties are broken deterministically by the entry key ascending (so the output
    is stable regardless of input ordering). ``n`` is clamped to ``>= 0``.
    """
    n = max(0, int(n))
    ordered = sorted(items, key=lambda kv: (-int(kv[1]), kv[0]))
    return ordered[:n]


def clamp_days(days: Any, *, default: int = 7, lo: int = 1, hi: int = 90) -> int:
    """Parse/clamp a ``days`` range argument into ``[lo, hi]``.

    Non-numeric / None input falls back to ``default``. Floats are truncated.
    """
    try:
        d = int(days)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, d))


# --------------------------------------------------------------------------- #
# DB layer
# --------------------------------------------------------------------------- #

class StatsQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS stats_daily(
              stat_date DATE NOT NULL,
              guild_id BIGINT NOT NULL,
              messages BIGINT NOT NULL DEFAULT 0,
              active_users BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (stat_date, guild_id)
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS stats_channel_daily(
              stat_date DATE NOT NULL,
              channel_id BIGINT NOT NULL,
              messages BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (stat_date, channel_id)
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS stats_membership(
              stat_date DATE NOT NULL,
              guild_id BIGINT NOT NULL,
              joins BIGINT NOT NULL DEFAULT 0,
              leaves BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (stat_date, guild_id)
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS stats_voice(
              stat_date DATE NOT NULL,
              user_id BIGINT NOT NULL,
              seconds BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (stat_date, user_id)
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_stats_channel_daily_date ON stats_channel_daily(stat_date);"
            )

    @staticmethod
    async def flush_daily(
        pool: asyncpg.Pool | None,
        guild_rows: list[tuple[_date, int, int, int]],
        channel_rows: list[tuple[_date, int, int]],
    ) -> None:
        """Additively persist buffered daily + per-channel message counts.

        ``guild_rows``   = [(stat_date, guild_id, messages, active_users), ...]
        ``channel_rows`` = [(stat_date, channel_id, messages), ...]

        active_users is the count of distinct users seen in that buffer window;
        because windows are short we simply add them (an over-count across many
        flushes per day, treated as an approximate activity signal — documented
        intentionally so callers don't expect an exact daily-unique figure).
        """
        if pool is None or (not guild_rows and not channel_rows):
            return
        async with pool.acquire() as conn:
            async with conn.transaction():
                if guild_rows:
                    await conn.executemany(
                        """
                    INSERT INTO stats_daily(stat_date, guild_id, messages, active_users)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (stat_date, guild_id) DO UPDATE
                      SET messages = stats_daily.messages + EXCLUDED.messages,
                          active_users = stats_daily.active_users + EXCLUDED.active_users
                    """,
                        guild_rows,
                    )
                if channel_rows:
                    await conn.executemany(
                        """
                    INSERT INTO stats_channel_daily(stat_date, channel_id, messages)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (stat_date, channel_id) DO UPDATE
                      SET messages = stats_channel_daily.messages + EXCLUDED.messages
                    """,
                        channel_rows,
                    )

    @staticmethod
    async def flush_membership(
        pool: asyncpg.Pool | None,
        rows: list[tuple[_date, int, int, int]],
    ) -> None:
        """Additively persist buffered membership counts.

        ``rows`` = [(stat_date, guild_id, joins, leaves), ...]
        """
        if pool is None or not rows:
            return
        async with pool.acquire() as conn:
            await conn.executemany(
                """
            INSERT INTO stats_membership(stat_date, guild_id, joins, leaves)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (stat_date, guild_id) DO UPDATE
              SET joins = stats_membership.joins + EXCLUDED.joins,
                  leaves = stats_membership.leaves + EXCLUDED.leaves
            """,
                rows,
            )

    @staticmethod
    async def flush_voice(
        pool: asyncpg.Pool | None,
        rows: list[tuple[_date, int, int]],
    ) -> None:
        """Additively persist buffered voice seconds.

        ``rows`` = [(stat_date, user_id, seconds), ...]
        """
        if pool is None or not rows:
            return
        async with pool.acquire() as conn:
            await conn.executemany(
                """
            INSERT INTO stats_voice(stat_date, user_id, seconds)
            VALUES ($1, $2, $3)
            ON CONFLICT (stat_date, user_id) DO UPDATE
              SET seconds = stats_voice.seconds + EXCLUDED.seconds
            """,
                rows,
            )

    # -------------------- read paths (for the slash commands) -------------- #

    @staticmethod
    async def messages_in_range(pool: asyncpg.Pool | None, guild_id: int, days: int) -> int:
        """Total messages for the guild over the last ``days`` days (incl. today)."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval(
                """
            SELECT COALESCE(SUM(messages), 0) FROM stats_daily
            WHERE guild_id = $1 AND stat_date > CURRENT_DATE - $2::int
            """,
                guild_id,
                days,
            )
        return int(val or 0)

    @staticmethod
    async def active_users_in_range(pool: asyncpg.Pool | None, guild_id: int, days: int) -> int:
        """Summed active-user signal over the last ``days`` days (approximate)."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval(
                """
            SELECT COALESCE(SUM(active_users), 0) FROM stats_daily
            WHERE guild_id = $1 AND stat_date > CURRENT_DATE - $2::int
            """,
                guild_id,
                days,
            )
        return int(val or 0)

    @staticmethod
    async def membership_in_range(
        pool: asyncpg.Pool | None, guild_id: int, days: int
    ) -> dict[str, int]:
        """Return {'joins': int, 'leaves': int, 'growth': int} over ``days`` days."""
        if pool is None:
            return {"joins": 0, "leaves": 0, "growth": 0}
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
            SELECT COALESCE(SUM(joins), 0) AS joins, COALESCE(SUM(leaves), 0) AS leaves
            FROM stats_membership
            WHERE guild_id = $1 AND stat_date > CURRENT_DATE - $2::int
            """,
                guild_id,
                days,
            )
        joins = int(row["joins"]) if row else 0
        leaves = int(row["leaves"]) if row else 0
        return {"joins": joins, "leaves": leaves, "growth": compute_growth(joins, leaves)}

    @staticmethod
    async def top_channels(
        pool: asyncpg.Pool | None, days: int, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Top channels by message count over the last ``days`` days."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT channel_id, SUM(messages) AS messages
            FROM stats_channel_daily
            WHERE stat_date > CURRENT_DATE - $1::int
            GROUP BY channel_id
            ORDER BY messages DESC
            LIMIT $2
            """,
                days,
                limit,
            )
        return [{"channel_id": int(r["channel_id"]), "messages": int(r["messages"])} for r in rows]

    @staticmethod
    async def top_users_by_messages(
        pool: asyncpg.Pool | None, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Top users by all-time message count (reads from xp_stats)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT user_id, messages FROM xp_stats
            ORDER BY messages DESC
            LIMIT $1
            """,
                limit,
            )
        return [{"user_id": int(r["user_id"]), "messages": int(r["messages"])} for r in rows]

    @staticmethod
    async def voice_seconds_for_user(
        pool: asyncpg.Pool | None, user_id: int, days: int
    ) -> int:
        """Accumulated voice seconds for a user over the last ``days`` days."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval(
                """
            SELECT COALESCE(SUM(seconds), 0) FROM stats_voice
            WHERE user_id = $1 AND stat_date > CURRENT_DATE - $2::int
            """,
                user_id,
                days,
            )
        return int(val or 0)

    @staticmethod
    async def top_users_by_voice(
        pool: asyncpg.Pool | None, days: int, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Top users by accumulated voice seconds over the last ``days`` days."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT user_id, SUM(seconds) AS seconds
            FROM stats_voice
            WHERE stat_date > CURRENT_DATE - $1::int
            GROUP BY user_id
            ORDER BY seconds DESC
            LIMIT $2
            """,
                days,
                limit,
            )
        return [{"user_id": int(r["user_id"]), "seconds": int(r["seconds"])} for r in rows]

    @staticmethod
    async def messages_for_user_in_range(
        pool: asyncpg.Pool | None, user_id: int, days: int
    ) -> int:
        """Per-user message count over the last ``days`` days.

        Reads from per-channel aggregates is not possible (no user dimension),
        so this returns 0 when no per-user table exists; the cog falls back to
        the all-time figure in ``xp_stats``. Present for forward-compat / tests.
        """
        return 0
