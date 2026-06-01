# bot/database/queries/hof_queries.py
from __future__ import annotations

from typing import Any

import asyncpg


def qualifies_for_fame(effective_reactions: int, threshold: int) -> bool:
    """Pure predicate: does a message reach the Hall of Fame threshold?

    ``effective_reactions`` is the reaction count *after* excluding the
    author's own self-reactions and bot reactions. The threshold must be at
    least 1 (a non-positive configured threshold is treated as 1 so HOF can't
    spam on every message). Pure helper for unit tests.
    """
    return effective_reactions >= max(1, threshold)


class HOFQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS hall_of_fame_posts(
              message_id BIGINT PRIMARY KEY,
              channel_id BIGINT NOT NULL,
              author_id BIGINT NOT NULL,
              posted_in BIGINT NOT NULL,
              fame_message_id BIGINT NOT NULL,
              reaction_total INT NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hof_author ON hall_of_fame_posts(author_id);"
            )

    @staticmethod
    async def was_posted(pool: asyncpg.Pool, message_id: int) -> bool:
        if pool is None:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM hall_of_fame_posts WHERE message_id=$1", message_id
            )
        return bool(row)

    @staticmethod
    async def record_post(
        pool: asyncpg.Pool,
        *,
        message_id: int,
        channel_id: int,
        author_id: int,
        posted_in: int,
        fame_message_id: int,
        reaction_total: int,
    ) -> bool:
        """Insert a HOF record. Returns True if a new row was inserted,
        False if the message was already present (idempotent guard)."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                """
            INSERT INTO hall_of_fame_posts(message_id,channel_id,author_id,posted_in,fame_message_id,reaction_total)
            VALUES ($1,$2,$3,$4,$5,$6)
            ON CONFLICT (message_id) DO NOTHING
            """,
                message_id,
                channel_id,
                author_id,
                posted_in,
                fame_message_id,
                reaction_total,
            )
        # asyncpg returns e.g. "INSERT 0 1" (1 row) or "INSERT 0 0" (conflict).
        return res.endswith(" 1")

    @staticmethod
    async def leaderboard(pool: asyncpg.Pool, *, limit: int = 10) -> list[dict[str, Any]]:
        """Top authors by number of Hall of Fame entries and total reactions.

        Returns rows: {author_id, posts, stars}. ``stars`` is the summed
        reaction_total across all their famed messages. Returns ``[]`` if the
        pool is unavailable.
        """
        if pool is None:
            return []
        limit = max(1, min(25, int(limit)))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT author_id,
                       count(*)::int AS posts,
                       coalesce(sum(reaction_total), 0)::int AS stars
                FROM hall_of_fame_posts
                GROUP BY author_id
                ORDER BY posts DESC, stars DESC, author_id ASC
                LIMIT $1
                """,
                limit,
            )
        return [dict(r) for r in rows]
