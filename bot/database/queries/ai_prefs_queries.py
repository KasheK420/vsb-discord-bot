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

        2026-07-30: tabulka nese i dlouhodobou per-user paměť AI chatu
        (``profile`` = trvalé instrukce a preference, ``topics`` = poslední
        témata). ``language`` proto přestává být NOT NULL — řádek může vzniknout
        kvůli paměti dřív, než si člověk nastaví jazyk.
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
            # Přímý režim, který si člověk zapíná sám (viz /ai mode).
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

        UPDATE, ne DELETE: v řádku od 2026-07-30 bydlí i paměť chatu a smazání
        jazyka ji nesmí vzít s sebou.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE ai_user_prefs SET language = NULL WHERE user_id=$1", str(user_id)
            )

    # ---- dlouhodobá paměť chatu (profil + témata) ----

    @staticmethod
    async def get_memory(pool: asyncpg.Pool | None, user_id: str) -> tuple[str, list[str]]:
        """(profil, témata) uživatele; prázdné hodnoty, když nic není."""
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
        """Zapíše profil a témata; jazyk řádku nechává být."""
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
        """Vymaže paměť (profil i témata); jazykovou preferenci nechává."""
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
        """Má tenhle člověk zapnutý přímý režim?

        Bez databáze se vrací False. Výchozí stav je zdvořilý asistent — kdo
        chce jiný, řekne si o něj sám a je o tom záznam.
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
