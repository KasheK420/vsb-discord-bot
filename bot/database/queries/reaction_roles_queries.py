# bot/database/queries/reaction_roles_queries.py
#
# Persistence for self-assign reaction-role panels. A "panel" is a single bot
# message carrying button components; clicking a button toggles the mapped role
# on the clicking member.
#
# We store the role mapping as JSON so a panel can grow/shrink without a schema
# change. The custom_id of each button encodes the role id, so on restart we can
# rebuild a persistent View purely from the DB rows.
#
# All methods tolerate ``pool is None`` gracefully so the bot keeps running when
# the DB is unavailable.
from __future__ import annotations

import json
from typing import Any

import asyncpg


def parse_roles(raw: Any) -> dict[str, str]:
    """Normalise a stored ``roles`` payload (asyncpg may give us a str for a
    JSONB/TEXT column, or already-decoded dict) into ``{role_id: label}`` with
    string keys. Pure & defensive — never raises on bad data, returns {}."""
    if raw is None:
        return {}
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "ignore")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        out[str(k)] = str(v)
    return out


class ReactionRolesQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS reaction_role_panels(
              message_id BIGINT PRIMARY KEY,
              guild_id   BIGINT NOT NULL,
              channel_id BIGINT NOT NULL,
              title      TEXT,
              roles      JSONB NOT NULL DEFAULT '{}'::jsonb,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )

    @staticmethod
    async def create_panel(
        pool: asyncpg.Pool | None,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        title: str,
        roles: dict[str, str],
    ) -> None:
        """Persist a panel. ``roles`` maps role_id(str) -> button label(str)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO reaction_role_panels(message_id, guild_id, channel_id, title, roles)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            ON CONFLICT (message_id) DO UPDATE
              SET roles = EXCLUDED.roles,
                  title = EXCLUDED.title
            """,
                message_id,
                guild_id,
                channel_id,
                title,
                json.dumps(roles),
            )

    @staticmethod
    async def get_panel(pool: asyncpg.Pool | None, message_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM reaction_role_panels WHERE message_id=$1", message_id
            )
        if not row:
            return None
        d = dict(row)
        d["roles"] = parse_roles(d.get("roles"))
        return d

    @staticmethod
    async def all_panels(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        """All panels (used on startup to re-register persistent views)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM reaction_role_panels")
        out = []
        for r in rows:
            d = dict(r)
            d["roles"] = parse_roles(d.get("roles"))
            out.append(d)
        return out

    @staticmethod
    async def list_panels(pool: asyncpg.Pool | None, guild_id: int) -> list[dict[str, Any]]:
        """All panels on one guild, oldest first (used by /reactionrole_list)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM reaction_role_panels WHERE guild_id=$1 ORDER BY created_at",
                guild_id,
            )
        out = []
        for r in rows:
            d = dict(r)
            d["roles"] = parse_roles(d.get("roles"))
            out.append(d)
        return out

    @staticmethod
    async def delete_panel(pool: asyncpg.Pool | None, message_id: int) -> bool:
        """Delete a panel. Returns True iff a row was actually removed."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM reaction_role_panels WHERE message_id=$1", message_id
            )
        # asyncpg returns e.g. "DELETE 1"
        return res.rsplit(" ", 1)[-1] != "0"
