"""Hall of Fame persistence: posted messages, admin proposals and the author leaderboard."""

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
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS hall_of_fame_posts(
              message_id BIGINT PRIMARY KEY,
              channel_id BIGINT NOT NULL,
              author_id BIGINT NOT NULL,
              posted_in BIGINT NOT NULL,
              fame_message_id BIGINT NOT NULL,
              reaction_total INT NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hof_author ON hall_of_fame_posts(author_id);"
            )
            # How the post got in: 'stars' (⭐ threshold), 'approved' (admin
            # approved a proposal) or 'legacy' (before 2026-11-07).
            await conn.execute(
                "ALTER TABLE hall_of_fame_posts ADD COLUMN IF NOT EXISTS source TEXT"
                " NOT NULL DEFAULT 'legacy';"
            )
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS hall_of_fame_proposals(
              message_id BIGINT PRIMARY KEY,
              channel_id BIGINT NOT NULL,
              author_id BIGINT NOT NULL,
              proposal_message_id BIGINT,
              reactors INT NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','approved','rejected','auto','deleted')),
              decided_by BIGINT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              decided_at TIMESTAMPTZ
            );
            """)

    # ---------- proposals (admin review) ----------

    @staticmethod
    async def create_proposal(
        pool: asyncpg.Pool, *, message_id: int, channel_id: int, author_id: int, reactors: int
    ) -> bool:
        """Claim a proposal slot; False when the message was already proposed."""
        async with pool.acquire() as conn:
            res = await conn.execute(
                """
                INSERT INTO hall_of_fame_proposals(message_id, channel_id, author_id, reactors)
                VALUES ($1,$2,$3,$4) ON CONFLICT (message_id) DO NOTHING
                """,
                message_id,
                channel_id,
                author_id,
                reactors,
            )
        return res.endswith(" 1")

    @staticmethod
    async def set_proposal_message(pool: asyncpg.Pool, message_id: int, proposal_id: int) -> None:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE hall_of_fame_proposals SET proposal_message_id=$2 WHERE message_id=$1",
                message_id,
                proposal_id,
            )

    @staticmethod
    async def get_proposal(pool: asyncpg.Pool, message_id: int) -> dict[str, Any] | None:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM hall_of_fame_proposals WHERE message_id=$1", message_id
            )
        return dict(row) if row else None

    @staticmethod
    async def decide_proposal(
        pool: asyncpg.Pool, message_id: int, status: str, decided_by: int | None
    ) -> bool:
        """Move a pending proposal to a final state; False if it was not pending."""
        async with pool.acquire() as conn:
            res = await conn.execute(
                """
                UPDATE hall_of_fame_proposals
                   SET status=$2, decided_by=$3, decided_at=now()
                 WHERE message_id=$1 AND status='pending'
                """,
                message_id,
                status,
                decided_by,
            )
        return res.endswith(" 1")

    @staticmethod
    async def get_post(pool: asyncpg.Pool, message_id: int) -> dict[str, Any] | None:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM hall_of_fame_posts WHERE message_id=$1", message_id
            )
        return dict(row) if row else None

    @staticmethod
    async def delete_post(pool: asyncpg.Pool, message_id: int) -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM hall_of_fame_posts WHERE message_id=$1", message_id)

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
        source: str = "stars",
    ) -> bool:
        """Insert a HOF record. Returns True if a new row was inserted,
        False if the message was already present (idempotent guard)."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                """
            INSERT INTO hall_of_fame_posts(message_id,channel_id,author_id,posted_in,fame_message_id,reaction_total,source)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (message_id) DO NOTHING
            """,
                message_id,
                channel_id,
                author_id,
                posted_in,
                fame_message_id,
                reaction_total,
                source,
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
