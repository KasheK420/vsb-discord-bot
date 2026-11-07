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
        """Create/upgrade the ai_user_prefs table. No-op without a pool.

        2026-07-30: the table also holds the long-term per-user AI chat memory
        (``profile`` = persistent instructions and preferences, ``topics`` = recent
        topics). ``language`` is therefore no longer NOT NULL — a row can be
        created for the memory before the person sets a language.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_user_prefs(
              user_id  TEXT PRIMARY KEY,
              language TEXT
            );
            """)
            await conn.execute("ALTER TABLE ai_user_prefs ALTER COLUMN language DROP NOT NULL;")
            await conn.execute(
                "ALTER TABLE ai_user_prefs "
                "ADD COLUMN IF NOT EXISTS profile TEXT NOT NULL DEFAULT '';"
            )
            await conn.execute(
                "ALTER TABLE ai_user_prefs "
                "ADD COLUMN IF NOT EXISTS topics JSONB NOT NULL DEFAULT '[]'::jsonb;"
            )
            await conn.execute(
                "ALTER TABLE ai_user_prefs "
                "ADD COLUMN IF NOT EXISTS profile_updated_at TIMESTAMPTZ;"
            )
            # Direct mode ("přímý režim"), which people turn on themselves (see /ai mode).
            await conn.execute(
                "ALTER TABLE ai_user_prefs "
                "ADD COLUMN IF NOT EXISTS primy_rezim BOOLEAN NOT NULL DEFAULT FALSE;"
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
    async def upsert_language(pool: asyncpg.Pool | None, user_id: str, language: str) -> None:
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
        """Clear a user's language preference (back to auto/config default).

        UPDATE, not DELETE: since 2026-07-30 the row also holds the chat memory,
        and clearing the language must not take it along.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_user_prefs SET language = NULL WHERE user_id=$1", str(user_id)
            )

    # ---- long-term chat memory (profile + topics) ----

    @staticmethod
    async def get_memory(pool: asyncpg.Pool | None, user_id: str) -> tuple[str, list[str]]:
        """The user's (profile, topics); empty values when there is nothing."""
        if pool is None:
            return "", []
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT profile, topics FROM ai_user_prefs WHERE user_id=$1", str(user_id)
            )
        if row is None:
            return "", []
        import json

        topics_raw = row["topics"]
        if isinstance(topics_raw, str):
            try:
                topics_raw = json.loads(topics_raw)
            except Exception:
                topics_raw = []
        topics = (
            [str(t) for t in topics_raw if str(t).strip()] if isinstance(topics_raw, list) else []
        )
        return str(row["profile"] or ""), topics

    @staticmethod
    async def upsert_memory(
        pool: asyncpg.Pool | None, user_id: str, profile: str, topics: list[str]
    ) -> None:
        """Write the profile and topics; leaves the row's language alone."""
        if pool is None:
            return
        import json

        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO ai_user_prefs(user_id, profile, topics, profile_updated_at)
            VALUES ($1, $2, $3::jsonb, now())
            ON CONFLICT (user_id) DO UPDATE
              SET profile = EXCLUDED.profile,
                  topics = EXCLUDED.topics,
                  profile_updated_at = now()
            """,
                str(user_id),
                str(profile),
                json.dumps(list(topics)),
            )

    @staticmethod
    async def delete_memory(pool: asyncpg.Pool | None, user_id: str) -> None:
        """Clear the memory (profile and topics); keeps the language preference."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_user_prefs SET profile = '', topics = '[]'::jsonb, "
                "profile_updated_at = now() WHERE user_id=$1",
                str(user_id),
            )

    @staticmethod
    async def get_primy_rezim(pool: asyncpg.Pool | None, user_id: str) -> bool:
        """Does this person have direct mode turned on?

        Without a database this returns False. The default is a polite assistant —
        anyone who wants something else asks for it themselves and there is a
        record of it.
        """
        if pool is None:
            return False
        async with pool.acquire() as conn:
            hodnota = await conn.fetchval(
                "SELECT primy_rezim FROM ai_user_prefs WHERE user_id=$1", str(user_id)
            )
        return bool(hodnota)

    @staticmethod
    async def set_primy_rezim(pool: asyncpg.Pool | None, user_id: str, zapnuto: bool) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO ai_user_prefs(user_id, primy_rezim) VALUES ($1, $2)
                ON CONFLICT (user_id) DO UPDATE SET primy_rezim = EXCLUDED.primy_rezim
                """,
                str(user_id),
                bool(zapnuto),
            )
