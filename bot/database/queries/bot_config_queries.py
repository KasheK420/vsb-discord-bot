# bot/database/queries/bot_config_queries.py
#
# Persistence for `bot_config` — the configuration surface shared with the web
# (docs/2026-07-28-db-kontrakt-web.md, section 3).
#
# Two kinds of rows live in this one table:
#   * overlay rows (key WITHOUT the ``effective.`` prefix) — written by the web,
#     read by the bot, layered on top of the moderation.json defaults;
#   * mirror rows (key WITH the ``effective.`` prefix) — written by the bot
#     only, so the web can always see what the bot is REALLY running even if an
#     overlay value was rejected.
#
# The bot polls ``max(updated_at)`` over the overlay rows only, which is what
# keeps writing the mirror from re-triggering a reload (feedback loop).
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg

EFFECTIVE_PREFIX = "effective."
EFFECTIVE_META_KEY = "effective._meta"


class BotConfigQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the bot_config table. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_config (
                key        text PRIMARY KEY,
                value      jsonb NOT NULL,
                updated_at timestamptz NOT NULL DEFAULT now(),
                updated_by text NOT NULL DEFAULT 'bot'
            );
            """)

    @staticmethod
    async def get_overlay(pool: asyncpg.Pool | None) -> dict[str, Any]:
        """
        Every non-``effective.`` row as ``{key: decoded_json_value}``.

        A row whose JSON cannot be decoded is skipped rather than raising — one
        corrupt value must not block the whole configuration reload.
        """
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM bot_config WHERE key NOT LIKE $1", EFFECTIVE_PREFIX + "%"
            )
        out: dict[str, Any] = {}
        for r in rows:
            raw = r["value"]
            try:
                out[str(r["key"])] = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    async def overlay_version(pool: asyncpg.Pool | None) -> datetime | None:
        """
        ``max(updated_at)`` over the overlay rows — the cheap change probe run
        every 60 s. Deliberately ignores ``effective.*`` (the bot's own mirror).
        """
        if pool is None:
            return None
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT max(updated_at) FROM bot_config WHERE key NOT LIKE $1",
                EFFECTIVE_PREFIX + "%",
            )

    @staticmethod
    async def upsert(
        pool: asyncpg.Pool | None,
        key: str,
        value: Any,
        *,
        updated_by: str = "bot",
    ) -> None:
        """Write a single key (used by bot-side admin commands and the mirror)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO bot_config (key, value, updated_at, updated_by)
                VALUES ($1, $2::jsonb, now(), $3)
                ON CONFLICT (key) DO UPDATE
                  SET value = EXCLUDED.value,
                      updated_at = now(),
                      updated_by = EXCLUDED.updated_by
                """,
                str(key),
                json.dumps(value, ensure_ascii=False, default=str),
                str(updated_by)[:100],
            )

    @staticmethod
    async def write_effective(
        pool: asyncpg.Pool | None,
        effective: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
    ) -> None:
        """
        Mirror the whole effective configuration back under ``effective.*`` in a
        single transaction, plus ``effective._meta``. Stale mirror keys (a key
        that disappeared from the defaults) are removed so the web never shows a
        setting the bot no longer has.
        """
        if pool is None:
            return
        keys = [EFFECTIVE_PREFIX + str(k) for k in effective]
        values = [json.dumps(v, ensure_ascii=False, default=str) for v in effective.values()]
        keys.append(EFFECTIVE_META_KEY)
        values.append(json.dumps(meta or {}, ensure_ascii=False, default=str))
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO bot_config (key, value, updated_at, updated_by)
                SELECT t.key, t.value::jsonb, now(), 'bot'
                FROM unnest($1::text[], $2::text[]) AS t(key, value)
                ON CONFLICT (key) DO UPDATE
                  SET value = EXCLUDED.value,
                      updated_at = now(),
                      updated_by = 'bot'
                """,
                keys,
                values,
            )
            await conn.execute(
                "DELETE FROM bot_config WHERE key LIKE $1 AND NOT (key = ANY($2::text[]))",
                EFFECTIVE_PREFIX + "%",
                keys,
            )

    @staticmethod
    async def delete(pool: asyncpg.Pool | None, key: str) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM bot_config WHERE key = $1", str(key))
