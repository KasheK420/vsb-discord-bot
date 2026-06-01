# bot/database/queries/log_threads_queries.py
#
# Persistence for per-category log threads used by EmbedLogger (v2).
#
# The logging service routes each LogCategory into a dedicated public thread
# inside the admin #logs channel. To avoid recreating those threads on every
# restart (which both produces duplicates and risks Discord 429 rate-limits
# from a burst of create_thread calls), we persist the resolved thread id per
# category here and reuse it after a restart.
#
# Schema (one row per category):
#
#   log_threads(
#     category   TEXT   PRIMARY KEY,   -- LogCategory.name (e.g. "AI", "SYSTEM")
#     thread_id  BIGINT NOT NULL,      -- the created/resolved discord thread id
#     channel_id BIGINT NOT NULL       -- parent admin channel the thread lives in
#   )
#
# All methods tolerate ``pool is None`` gracefully so the bot (and its logging)
# keeps working even when the database is unavailable.
from __future__ import annotations

import asyncpg


class LogThreadsQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the log_threads table if it does not exist. No-op without a pool."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS log_threads(
              category   TEXT   PRIMARY KEY,
              thread_id  BIGINT NOT NULL,
              channel_id BIGINT NOT NULL
            );
            """
            )

    @staticmethod
    async def get_all(pool: asyncpg.Pool | None) -> dict[str, dict[str, int]]:
        """
        Return ``{category_name: {"thread_id": int, "channel_id": int}}`` for all
        persisted threads. Empty dict if there's no pool / no rows.
        """
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT category, thread_id, channel_id FROM log_threads"
            )
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out[str(r["category"])] = {
                "thread_id": int(r["thread_id"]),
                "channel_id": int(r["channel_id"]),
            }
        return out

    @staticmethod
    async def upsert(
        pool: asyncpg.Pool | None,
        *,
        category: str,
        thread_id: int,
        channel_id: int,
    ) -> None:
        """Insert or update the thread id for a category. No-op without a pool."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO log_threads(category, thread_id, channel_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (category) DO UPDATE
              SET thread_id  = EXCLUDED.thread_id,
                  channel_id = EXCLUDED.channel_id
            """,
                str(category),
                int(thread_id),
                int(channel_id),
            )

    @staticmethod
    async def delete(pool: asyncpg.Pool | None, category: str) -> None:
        """Remove a persisted thread mapping (e.g. when the thread was deleted)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM log_threads WHERE category=$1", str(category)
            )
