"""Schema bootstrap for the knowledge base (articles, auto-reply log, feedback).

Reads and writes live in ``bot.services.kb_service.KBService``.
"""

from __future__ import annotations

import asyncpg


class KBQueries:
    """
    KB schema bootstrap (extensions, tables, indexes, trigger).
    Uses an IMMUTABLE wrapper around unaccent() to satisfy index-expression requirements.
    """

    # ---------- schema bootstrap ----------

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool) -> None:
        """Create extensions, functions, tables, indexes if they do not exist."""
        async with pool.acquire() as conn:
            # Extensions
            await conn.execute("CREATE EXTENSION IF NOT EXISTS unaccent;")
            await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

            # IMMUTABLE wrapper for unaccent() so it can be used inside index expressions safely
            # (Some environments complain about direct unaccent() in expression indexes.)
            await conn.execute("""
                CREATE OR REPLACE FUNCTION immutable_unaccent(text)
                RETURNS text
                LANGUAGE sql
                IMMUTABLE
                PARALLEL SAFE
                AS $$ SELECT public.unaccent($1) $$;
                """)

            # Tables
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS kb_articles (
                  id           BIGSERIAL PRIMARY KEY,
                  title        TEXT NOT NULL,
                  url          TEXT,
                  category     TEXT,
                  body         TEXT NOT NULL,
                  tags         TEXT[] DEFAULT '{}',
                  created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  content_fts  tsvector
                );
                """)

            await conn.execute("""
                CREATE TABLE IF NOT EXISTS kb_auto_replies (
                  thread_id       BIGINT PRIMARY KEY,
                  post_message_id BIGINT NOT NULL,
                  kb_ids          BIGINT[] NOT NULL,
                  created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """)

            await conn.execute("""
                CREATE TABLE IF NOT EXISTS kb_feedback (
                  thread_id BIGINT NOT NULL,
                  user_id   BIGINT NOT NULL,
                  helpful   BOOLEAN NOT NULL,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  PRIMARY KEY(thread_id, user_id)
                );
                """)

            # Trigger function to keep FTS up to date (use IMMUTABLE wrapper)
            await conn.execute("""
                CREATE OR REPLACE FUNCTION kb_articles_fts_trigger() RETURNS trigger AS $$
                BEGIN
                  NEW.content_fts :=
                    to_tsvector(
                      'simple',
                      immutable_unaccent(coalesce(NEW.title,'') || ' ' ||
                                         coalesce(NEW.body,'')  || ' ' ||
                                         coalesce(array_to_string(NEW.tags, ' '),''))
                    );
                  RETURN NEW;
                END
                $$ LANGUAGE plpgsql;
                """)

            await conn.execute("DROP TRIGGER IF EXISTS kb_articles_fts_tg ON kb_articles;")
            await conn.execute("""
                CREATE TRIGGER kb_articles_fts_tg
                  BEFORE INSERT OR UPDATE ON kb_articles
                  FOR EACH ROW EXECUTE FUNCTION kb_articles_fts_trigger();
                """)

            # Indexes
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_kb_articles_fts ON kb_articles USING GIN (content_fts);"
            )

            # Re-create trigram indexes using the IMMUTABLE wrapper to avoid 'must be IMMUTABLE' errors
            await conn.execute("DROP INDEX IF EXISTS idx_kb_articles_title_trgm;")
            await conn.execute("DROP INDEX IF EXISTS idx_kb_articles_body_trgm;")
            await conn.execute(
                "CREATE INDEX idx_kb_articles_title_trgm ON kb_articles USING GIN (immutable_unaccent(title) gin_trgm_ops);"
            )
            await conn.execute(
                "CREATE INDEX idx_kb_articles_body_trgm ON kb_articles USING GIN (immutable_unaccent(body) gin_trgm_ops);"
            )

            # Backfill FTS for any existing rows (fire the BEFORE UPDATE trigger on all rows)
            await conn.execute("UPDATE kb_articles SET updated_at = updated_at;")
