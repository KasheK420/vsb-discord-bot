# bot/database/queries/leveling_queries.py
#
# READ-ONLY helpers for the leveling cog. The leveling cog never *writes* XP —
# that is the exclusive job of economy_cog. These queries only read the existing
# ``xp_stats`` table (created by EconomyQueries.ensure_schema) to render rank
# cards and leaderboards.
#
# The actual leveling curve lives in economy_queries (``xp_to_level`` /
# ``level_to_xp``) and MUST be reused for consistency — do not duplicate it here.
from __future__ import annotations

from typing import Any

import asyncpg

# Columns we are willing to sort leaderboards by (whitelist — never interpolate
# raw user input into SQL).
_SORTABLE = ("xp", "points", "messages", "reactions_received", "level")


def progress_pct(xp: int, current_floor: int, next_floor: int) -> int:
    """Pure progress-bar percentage (0..100) within the current level band.

    ``current_floor`` is the xp needed to reach the current level and
    ``next_floor`` the xp needed to reach the next level. Returns how far the
    user has progressed from the current level toward the next, clamped to
    [0, 100]. If the band is degenerate (next <= current) returns 100 (the user
    is at/above the top of the band).
    """
    span = next_floor - current_floor
    if span <= 0:
        return 100
    done = xp - current_floor
    pct = int(round(done * 100 / span))
    return max(0, min(100, pct))


def render_bar(pct: int, width: int = 20, *, fill: str = "█", empty: str = "░") -> str:
    """Pure text progress bar of ``width`` chars for a 0..100 percentage."""
    pct = max(0, min(100, int(pct)))
    filled = int(round(pct * width / 100))
    filled = max(0, min(width, filled))
    return fill * filled + empty * (width - filled)


def sort_key(by: str) -> str:
    """Validate/normalise a leaderboard sort column against the whitelist."""
    return by if by in _SORTABLE else "xp"


class LevelingQueries:
    """Read-only access to ``xp_stats`` for rank cards & leaderboards.

    All methods tolerate ``pool is None`` gracefully (return None / empty) so the
    bot keeps working when the DB is unavailable.
    """

    @staticmethod
    async def get_stats(pool: asyncpg.Pool | None, user_id: int) -> dict[str, Any] | None:
        """Return the xp_stats row for a user, or None."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT user_id, xp, points, level, messages, reactions_received "
                "FROM xp_stats WHERE user_id=$1",
                user_id,
            )
        return dict(row) if row else None

    @staticmethod
    async def get_rank(pool: asyncpg.Pool | None, user_id: int, *, by: str = "xp") -> int | None:
        """Return the 1-based rank position of a user ordered by ``by`` DESC.

        Rank is computed as ``count(users with strictly higher value) + 1`` so it
        is stable and 1-based. Returns None if the user has no row or no DB.
        """
        if pool is None:
            return None
        col = sort_key(by)
        async with pool.acquire() as conn:
            mine = await conn.fetchval(
                f"SELECT {col} FROM xp_stats WHERE user_id=$1", user_id
            )
            if mine is None:
                return None
            higher = await conn.fetchval(
                f"SELECT count(*) FROM xp_stats WHERE {col} > $1", mine
            )
        return int(higher) + 1

    @staticmethod
    async def total_users(pool: asyncpg.Pool | None) -> int:
        """Total number of users tracked in xp_stats (0 if no DB)."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval("SELECT count(*) FROM xp_stats")
        return int(val or 0)

    @staticmethod
    async def leaderboard(
        pool: asyncpg.Pool | None, *, by: str = "xp", limit: int = 10, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Top ``limit`` users ordered by ``by`` DESC, skipping ``offset`` rows.

        ``offset`` supports paging (page N uses offset = N * limit). Empty list if
        no DB. ``limit`` is clamped to [1, 25] and ``offset`` to >= 0.
        """
        if pool is None:
            return []
        col = sort_key(by)
        limit = max(1, min(int(limit), 25))
        offset = max(0, int(offset))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT user_id, xp, points, level, messages, reactions_received
                FROM xp_stats
                ORDER BY {col} DESC, user_id ASC
                LIMIT $1 OFFSET $2
                """,
                limit,
                offset,
            )
        return [dict(r) for r in rows]
