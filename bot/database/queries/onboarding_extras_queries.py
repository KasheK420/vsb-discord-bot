# bot/database/queries/onboarding_extras_queries.py
#
# Persistence for the MEE6-style onboarding extras cog:
#
#   * autorole_config  — per-guild list of role ids automatically granted to a
#                        new member on join (stored as JSONB array).
#   * welcome_config   — per-guild on/off switch for the generated welcome card.
#   * temp_roles       — temporary role grants with an expiry timestamp so they
#                        survive a restart and get reaped by a background loop.
#
# Every method tolerates ``pool is None`` gracefully so the bot keeps running
# when the DB is unavailable.
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg


def parse_role_ids(raw: Any) -> list[int]:
    """Normalise a stored ``role_ids`` payload (asyncpg may give a JSON str or an
    already-decoded list) into a de-duplicated list[int]. Pure & defensive — never
    raises on bad data, returns []."""
    if raw is None:
        return []
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "ignore")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for v in raw:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


class OnboardingExtrasQueries:
    # --------------------------------------------------------------------- #
    # schema
    # --------------------------------------------------------------------- #
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS autorole_config(
              guild_id      BIGINT PRIMARY KEY,
              role_ids      JSONB NOT NULL DEFAULT '[]'::jsonb,
              bot_role_ids  JSONB NOT NULL DEFAULT '[]'::jsonb
            );
            """
            )
            # Backfill for instances created before bot_role_ids existed.
            await conn.execute(
                """
            ALTER TABLE autorole_config
              ADD COLUMN IF NOT EXISTS bot_role_ids JSONB NOT NULL DEFAULT '[]'::jsonb;
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS welcome_config(
              guild_id  BIGINT PRIMARY KEY,
              card_enabled BOOLEAN NOT NULL DEFAULT FALSE
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS temp_roles(
              id         BIGSERIAL PRIMARY KEY,
              guild_id   BIGINT NOT NULL,
              user_id    BIGINT NOT NULL,
              role_id    BIGINT NOT NULL,
              expires_at TIMESTAMPTZ NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE INDEX IF NOT EXISTS idx_temp_roles_expires
              ON temp_roles (expires_at);
            """
            )

    # --------------------------------------------------------------------- #
    # autorole
    # --------------------------------------------------------------------- #
    @staticmethod
    async def get_autoroles(
        pool: asyncpg.Pool | None, guild_id: int, *, for_bots: bool = False
    ) -> list[int]:
        """Return the autorole list for humans (default) or for bots.

        ``for_bots`` selects the ``bot_role_ids`` column so bot accounts can get a
        distinct set of roles (e.g. a "Bots" colour) separate from new humans.
        """
        if pool is None:
            return []
        column = "bot_role_ids" if for_bots else "role_ids"
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {column} FROM autorole_config WHERE guild_id=$1", guild_id
            )
        if not row:
            return []
        return parse_role_ids(row[column])

    @staticmethod
    async def set_autoroles(
        pool: asyncpg.Pool | None,
        guild_id: int,
        role_ids: list[int],
        *,
        for_bots: bool = False,
    ) -> None:
        if pool is None:
            return
        column = "bot_role_ids" if for_bots else "role_ids"
        payload = json.dumps(parse_role_ids(role_ids))
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
            INSERT INTO autorole_config(guild_id, {column})
            VALUES ($1, $2::jsonb)
            ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}
            """,
                guild_id,
                payload,
            )

    # --------------------------------------------------------------------- #
    # welcome card toggle
    # --------------------------------------------------------------------- #
    @staticmethod
    async def get_card_enabled(pool: asyncpg.Pool | None, guild_id: int) -> bool:
        if pool is None:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT card_enabled FROM welcome_config WHERE guild_id=$1", guild_id
            )
        return bool(row["card_enabled"]) if row else False

    @staticmethod
    async def set_card_enabled(
        pool: asyncpg.Pool | None, guild_id: int, enabled: bool
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO welcome_config(guild_id, card_enabled)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET card_enabled = EXCLUDED.card_enabled
            """,
                guild_id,
                enabled,
            )

    # --------------------------------------------------------------------- #
    # temp roles
    # --------------------------------------------------------------------- #
    @staticmethod
    async def add_temp_role(
        pool: asyncpg.Pool | None,
        *,
        guild_id: int,
        user_id: int,
        role_id: int,
        expires_at: datetime,
    ) -> int | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
            INSERT INTO temp_roles(guild_id, user_id, role_id, expires_at)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
                guild_id,
                user_id,
                role_id,
                expires_at,
            )

    @staticmethod
    async def list_temp_roles(
        pool: asyncpg.Pool | None, guild_id: int
    ) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT id, guild_id, user_id, role_id, expires_at
            FROM temp_roles
            WHERE guild_id=$1
            ORDER BY expires_at ASC
            """,
                guild_id,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def get_expired(
        pool: asyncpg.Pool | None, now: datetime
    ) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT id, guild_id, user_id, role_id, expires_at
            FROM temp_roles
            WHERE expires_at <= $1
            ORDER BY expires_at ASC
            """,
                now,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def delete_temp_role(pool: asyncpg.Pool | None, row_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM temp_roles WHERE id=$1", row_id)

    @staticmethod
    async def cancel_temp_role(
        pool: asyncpg.Pool | None, *, guild_id: int, user_id: int, role_id: int
    ) -> int:
        """Delete matching temp-role rows. Returns the number of rows removed."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            result = await conn.execute(
                """
            DELETE FROM temp_roles
            WHERE guild_id=$1 AND user_id=$2 AND role_id=$3
            """,
                guild_id,
                user_id,
                role_id,
            )
        # asyncpg returns a status like "DELETE 2"
        try:
            return int(result.split()[-1])
        except (ValueError, IndexError):
            return 0
