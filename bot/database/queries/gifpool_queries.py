"""Persistence for the admin-curated "funny GIF pool". Staff add GIF URLs via the
/gifpool command group; the AI mention handler occasionally (see
config.ai_random_gif_chance) replies with a random GIF from this pool instead
of spending an AI call — a cheap, funny easter egg that saves tokens.

A row is a single GIF URL scoped to a guild. There is no de-duplication beyond
the BIGSERIAL primary key, so an admin may add the same URL twice on purpose
(e.g. to weight it more heavily in the random draw).

All methods tolerate ``pool is None`` gracefully so the bot keeps running when
the DB is unavailable (random() simply returns None → caller falls back to a
normal AI reply).
"""

from __future__ import annotations

from typing import Any

import asyncpg


class GifPoolQueries:
    """asyncpg-backed CRUD for the per-guild GIF pool (table ``gif_pool``)."""

    # ---------- schema bootstrap ----------

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the ``gif_pool`` table if it does not exist. No-op when the
        pool is unavailable."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS gif_pool (
                  id        BIGSERIAL PRIMARY KEY,
                  guild_id  BIGINT NOT NULL,
                  url       TEXT NOT NULL,
                  added_by  BIGINT,
                  added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gif_pool_guild ON gif_pool (guild_id);"
            )

    # ---------- CRUD ----------

    @staticmethod
    async def add(
        pool: asyncpg.Pool | None, guild_id: int, url: str, added_by: int | None
    ) -> int | None:
        """Insert a GIF into the pool, returning the new row id (or None when the
        pool is unavailable)."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO gif_pool (guild_id, url, added_by)
                VALUES ($1, $2, $3)
                RETURNING id
                """,
                int(guild_id),
                str(url),
                int(added_by) if added_by is not None else None,
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def remove(
        pool: asyncpg.Pool | None,
        *,
        gif_id: int | None = None,
        url: str | None = None,
        guild_id: int | None = None,
    ) -> int:
        """Delete pool rows by id or by url. Returns the number of rows removed
        (0 when the pool is unavailable or nothing matched).

        Pass ``guild_id`` to scope the deletion to a single guild (by id or by
        url); otherwise all matching rows are removed.
        """
        if pool is None:
            return 0
        if gif_id is None and url is None:
            return 0
        async with pool.acquire() as conn:
            if gif_id is not None and guild_id is not None:
                res = await conn.execute(
                    "DELETE FROM gif_pool WHERE id = $1 AND guild_id = $2",
                    int(gif_id),
                    int(guild_id),
                )
            elif gif_id is not None:
                res = await conn.execute("DELETE FROM gif_pool WHERE id = $1", int(gif_id))
            elif guild_id is not None:
                res = await conn.execute(
                    "DELETE FROM gif_pool WHERE url = $1 AND guild_id = $2",
                    str(url),
                    int(guild_id),
                )
            else:
                res = await conn.execute("DELETE FROM gif_pool WHERE url = $1", str(url))
        # asyncpg returns e.g. "DELETE 3"
        try:
            return int(res.rsplit(" ", 1)[-1])
        except (ValueError, AttributeError):
            return 0

    @staticmethod
    async def list(pool: asyncpg.Pool | None, guild_id: int) -> list[dict[str, Any]]:
        """All GIFs in a guild's pool, oldest first. Empty list when unavailable."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, guild_id, url, added_by, added_at "
                "FROM gif_pool WHERE guild_id = $1 ORDER BY id",
                int(guild_id),
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def random(pool: asyncpg.Pool | None, guild_id: int) -> str | None:
        """Return a random GIF url from the guild's pool, or None when the pool
        is unavailable / empty.

        Uses SQL ``ORDER BY random()`` which is perfectly adequate for a funny
        easter egg (no crypto-grade randomness needed)."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT url FROM gif_pool WHERE guild_id = $1 ORDER BY random() LIMIT 1",
                int(guild_id),
            )
        return str(row["url"]) if row else None

    @staticmethod
    async def count(pool: asyncpg.Pool | None, guild_id: int) -> int:
        """Number of GIFs in the guild's pool (0 when unavailable)."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COUNT(*) AS n FROM gif_pool WHERE guild_id = $1", int(guild_id)
            )
        return int(row["n"]) if row else 0
