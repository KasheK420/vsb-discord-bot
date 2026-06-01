# bot/database/queries/self_roles_queries.py
#
# Persistence for SELECT-MENU (dropdown) self-role panels. This is a *separate*
# feature from the button-based reaction-role panels (reaction_role_panels table)
# and intentionally uses its own table so the two never collide.
#
# A "menu" is a single bot message carrying one persistent ``discord.ui.Select``.
# The select offers a list of roles; picking/unpicking options toggles those
# roles on the member, respecting the configured min/max selection bounds.
#
# We store the candidate role ids as a JSONB array. The select's custom_id only
# needs the message_id (``srm:<message_id>``) — the role list is rebuilt from the
# DB on restart, which is why we persist role_ids + their labels.
#
# All methods tolerate ``pool is None`` gracefully so the bot keeps running when
# the DB is unavailable.
from __future__ import annotations

import json
from typing import Any

import asyncpg


def parse_role_ids(raw: Any) -> list[int]:
    """Normalise a stored ``role_ids`` payload (asyncpg may hand us a JSON str,
    an already-decoded list, or junk) into a de-duplicated list[int], order
    preserved. Pure & defensive — never raises, returns [] on bad data."""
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


def parse_labels(raw: Any) -> dict[str, str]:
    """Normalise a stored ``labels`` payload into ``{role_id(str): label(str)}``.
    Pure & defensive — never raises, returns {} on bad data."""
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


class SelfRolesQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS self_role_menus(
              message_id BIGINT PRIMARY KEY,
              guild_id   BIGINT NOT NULL,
              channel_id BIGINT NOT NULL,
              title      TEXT,
              role_ids   JSONB NOT NULL DEFAULT '[]'::jsonb,
              labels     JSONB NOT NULL DEFAULT '{}'::jsonb,
              min_values INTEGER NOT NULL DEFAULT 0,
              max_values INTEGER NOT NULL DEFAULT 1,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )

    @staticmethod
    async def create_menu(
        pool: asyncpg.Pool | None,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        title: str,
        role_ids: list[int],
        labels: dict[str, str],
        min_values: int,
        max_values: int,
    ) -> None:
        """Persist a menu. ``role_ids`` is the ordered candidate list, ``labels``
        maps role_id(str) -> human label shown in the dropdown."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO self_role_menus(
              message_id, guild_id, channel_id, title,
              role_ids, labels, min_values, max_values)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8)
            ON CONFLICT (message_id) DO UPDATE
              SET role_ids   = EXCLUDED.role_ids,
                  labels     = EXCLUDED.labels,
                  title      = EXCLUDED.title,
                  min_values = EXCLUDED.min_values,
                  max_values = EXCLUDED.max_values
            """,
                message_id,
                guild_id,
                channel_id,
                title,
                json.dumps([int(r) for r in role_ids]),
                json.dumps({str(k): str(v) for k, v in labels.items()}),
                int(min_values),
                int(max_values),
            )

    @staticmethod
    async def get_menu(pool: asyncpg.Pool | None, message_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM self_role_menus WHERE message_id=$1", message_id
            )
        if not row:
            return None
        return _row_to_dict(row)

    @staticmethod
    async def all_menus(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        """All menus (used on startup to re-register persistent views)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM self_role_menus")
        return [_row_to_dict(r) for r in rows]

    @staticmethod
    async def list_menus(pool: asyncpg.Pool | None, guild_id: int) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM self_role_menus WHERE guild_id=$1 ORDER BY created_at",
                guild_id,
            )
        return [_row_to_dict(r) for r in rows]

    @staticmethod
    async def delete_menu(pool: asyncpg.Pool | None, message_id: int) -> bool:
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM self_role_menus WHERE message_id=$1", message_id
            )
        # asyncpg returns e.g. "DELETE 1"
        return res.rsplit(" ", 1)[-1] != "0"


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["role_ids"] = parse_role_ids(d.get("role_ids"))
    d["labels"] = parse_labels(d.get("labels"))
    return d
