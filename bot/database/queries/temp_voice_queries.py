# bot/database/queries/temp_voice_queries.py
#
# Persistence layer for the temporary (join-to-create) voice cog.
#
# Two tables:
#   * voice_hubs          — one configured "hub" voice channel per guild. Joining
#                           it spawns a personal temp channel. Keyed by guild_id
#                           so a guild has at most one hub.
#   * temp_voice_channels — one row per live temporary channel, so we can clean
#                           up orphans after a restart and resolve the owner for
#                           the owner-only management commands.
#
# All methods tolerate ``pool is None`` gracefully (no-op / empty) so the bot
# keeps running when the DB is unavailable (mirrors the economy/lottery pattern).
from __future__ import annotations

from typing import Any

import asyncpg


class VoiceHubQueries:
    """The per-guild join-to-create hub configuration."""

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS voice_hubs(
              guild_id        BIGINT PRIMARY KEY,
              hub_channel_id  BIGINT NOT NULL,
              category_id     BIGINT,
              updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )

    @staticmethod
    async def set_hub(
        pool: asyncpg.Pool | None,
        *,
        guild_id: int,
        hub_channel_id: int,
        category_id: int | None,
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO voice_hubs(guild_id, hub_channel_id, category_id, updated_at)
            VALUES ($1, $2, $3, now())
            ON CONFLICT (guild_id)
            DO UPDATE SET hub_channel_id = $2, category_id = $3, updated_at = now()
            """,
                guild_id,
                hub_channel_id,
                category_id,
            )

    @staticmethod
    async def clear_hub(pool: asyncpg.Pool | None, guild_id: int) -> None:
        """Remove the hub configuration for a guild (e.g. hub channel deleted)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM voice_hubs WHERE guild_id=$1", guild_id)

    @staticmethod
    async def get_hub(pool: asyncpg.Pool | None, guild_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT guild_id, hub_channel_id, category_id FROM voice_hubs WHERE guild_id=$1",
                guild_id,
            )
        return dict(row) if row else None


class TempVoiceQueries:
    """Live temporary voice channels (one row per channel)."""

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS temp_voice_channels(
              channel_id  BIGINT PRIMARY KEY,
              owner_id    BIGINT NOT NULL,
              guild_id    BIGINT NOT NULL,
              created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_temp_voice_guild ON temp_voice_channels(guild_id);"
            )

    @staticmethod
    async def add(
        pool: asyncpg.Pool | None,
        *,
        channel_id: int,
        owner_id: int,
        guild_id: int,
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO temp_voice_channels(channel_id, owner_id, guild_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (channel_id) DO UPDATE SET owner_id = $2, guild_id = $3
            """,
                channel_id,
                owner_id,
                guild_id,
            )

    @staticmethod
    async def remove(pool: asyncpg.Pool | None, channel_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM temp_voice_channels WHERE channel_id=$1", channel_id
            )

    @staticmethod
    async def is_temp(pool: asyncpg.Pool | None, channel_id: int) -> bool:
        """True if the channel id is a tracked temp channel."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM temp_voice_channels WHERE channel_id=$1", channel_id
            )
        return row is not None

    @staticmethod
    async def get_owner(pool: asyncpg.Pool | None, channel_id: int) -> int | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT owner_id FROM temp_voice_channels WHERE channel_id=$1", channel_id
            )
        return int(row["owner_id"]) if row else None

    @staticmethod
    async def set_owner(
        pool: asyncpg.Pool | None, *, channel_id: int, owner_id: int
    ) -> bool:
        """Transfer ownership of an existing temp channel. Returns True if a row
        was updated (the channel is tracked), False otherwise."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE temp_voice_channels SET owner_id=$2 WHERE channel_id=$1",
                channel_id,
                owner_id,
            )
        # asyncpg returns e.g. "UPDATE 1"; treat any positive count as success.
        try:
            return int(str(result).rsplit(" ", 1)[-1]) > 0
        except (ValueError, IndexError):
            return False

    @staticmethod
    async def all_channels(
        pool: asyncpg.Pool | None, guild_id: int | None = None
    ) -> list[dict[str, Any]]:
        """All tracked temp channels (optionally scoped to one guild)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            if guild_id is None:
                rows = await conn.fetch(
                    "SELECT channel_id, owner_id, guild_id FROM temp_voice_channels"
                )
            else:
                rows = await conn.fetch(
                    "SELECT channel_id, owner_id, guild_id FROM temp_voice_channels WHERE guild_id=$1",
                    guild_id,
                )
        return [dict(r) for r in rows]
