# bot/database/queries/ai_prefs_queries.py
#
# Persistence for per-user AI preferences (currently the explicit reply
# language set via /ai lang). AIService keeps an in-memory mirror
# (user_language_pref) and uses this module as a lazy-loaded, write-through
# store so the preference survives redeploys (Watchtower restarts the
# container often, which previously wiped all language preferences).
#
# Schema (one row per user):
#
#   ai_user_prefs(
#     user_id   TEXT PRIMARY KEY,  -- discord user id (string)
#     language  TEXT NOT NULL      -- 'cs' | 'sk' | 'pl' | 'en'
#   )
#
# All methods tolerate ``pool is None`` gracefully so the bot keeps working
# (memory-only preferences) even when the database is unavailable.
from __future__ import annotations

import asyncpg


class AIPrefsQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the ai_user_prefs table if it does not exist. No-op without a pool."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS ai_user_prefs(
              user_id  TEXT PRIMARY KEY,
              language TEXT NOT NULL
            );
            """
            )

    @staticmethod
    async def get_language(pool: asyncpg.Pool | None, user_id: str) -> str | None:
        """Return the stored language code for a user, or None."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchval(
                "SELECT language FROM ai_user_prefs WHERE user_id=$1", str(user_id)
            )
        return str(row) if row else None

    @staticmethod
    async def upsert_language(
        pool: asyncpg.Pool | None, user_id: str, language: str
    ) -> None:
        """Insert or update a user's language preference. No-op without a pool."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO ai_user_prefs(user_id, language)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE
              SET language = EXCLUDED.language
            """,
                str(user_id),
                str(language),
            )

    @staticmethod
    async def delete_language(pool: asyncpg.Pool | None, user_id: str) -> None:
        """Remove a user's stored preference (back to auto/config default)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM ai_user_prefs WHERE user_id=$1", str(user_id)
            )
