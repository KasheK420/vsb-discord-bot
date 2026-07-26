# bot/database/queries/ip_ban_queries.py
#
# Persistence for the webserver IP banlist.
#
# Two enforcement layers share this table: the aiohttp middleware rejects a
# banned IP before any handler runs, and (best effort) a Cloudflare IP Access
# Rule stops the traffic at the edge. The Cloudflare rule id is stored so an
# unban can remove it again; a NULL id simply means the edge push failed or was
# never attempted, and local blocking still applies.
from __future__ import annotations

from datetime import datetime
from typing import Any

import asyncpg


class IPBanQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS webserver_ip_bans(
              ip           TEXT PRIMARY KEY,
              reason       TEXT NOT NULL DEFAULT '',
              added_by     TEXT NOT NULL DEFAULT 'auto',
              created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
              expires_at   TIMESTAMPTZ,
              hits_blocked BIGINT NOT NULL DEFAULT 0,
              cf_rule_id   TEXT
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS webserver_ip_bans_expires_idx "
                "ON webserver_ip_bans(expires_at);"
            )

    @staticmethod
    async def add(
        pool: asyncpg.Pool | None,
        *,
        ip: str,
        reason: str,
        added_by: str,
        expires_at: datetime | None = None,
        cf_rule_id: str | None = None,
    ) -> bool:
        """Insert or refresh a ban. True iff it was newly created."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO webserver_ip_bans(ip, reason, added_by, expires_at, cf_rule_id)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (ip) DO UPDATE
                  SET reason     = EXCLUDED.reason,
                      expires_at = EXCLUDED.expires_at,
                      cf_rule_id = COALESCE(EXCLUDED.cf_rule_id,
                                            webserver_ip_bans.cf_rule_id)
                RETURNING (xmax = 0) AS inserted
                """,
                ip,
                reason,
                added_by,
                expires_at,
                cf_rule_id,
            )
        return bool(row and row["inserted"])

    @staticmethod
    async def remove(pool: asyncpg.Pool | None, ip: str) -> dict[str, Any] | None:
        """Delete a ban, returning the removed row (for the Cloudflare cleanup)."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("DELETE FROM webserver_ip_bans WHERE ip=$1 RETURNING *", ip)
        return dict(row) if row else None

    @staticmethod
    async def get(pool: asyncpg.Pool | None, ip: str) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM webserver_ip_bans WHERE ip=$1", ip)
        return dict(row) if row else None

    @staticmethod
    async def active_ips(pool: asyncpg.Pool | None) -> list[str]:
        """Every currently-enforced IP — loaded into the middleware's cache."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT ip FROM webserver_ip_bans " "WHERE expires_at IS NULL OR expires_at > now()"
            )
        return [r["ip"] for r in rows]

    @staticmethod
    async def list_bans(
        pool: asyncpg.Pool | None, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM webserver_ip_bans ORDER BY created_at DESC " "LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def count(pool: asyncpg.Pool | None) -> int:
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT count(*) AS c FROM webserver_ip_bans")
        return int(row["c"]) if row else 0

    @staticmethod
    async def bump_blocked(pool: asyncpg.Pool | None, ip: str) -> None:
        """Count a request we turned away (cheap, fire-and-forget)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE webserver_ip_bans SET hits_blocked = hits_blocked + 1 WHERE ip=$1",
                ip,
            )

    @staticmethod
    async def purge_expired(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        """Drop lapsed bans, returning them so their Cloudflare rules can go too."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "DELETE FROM webserver_ip_bans "
                "WHERE expires_at IS NOT NULL AND expires_at <= now() RETURNING *"
            )
        return [dict(r) for r in rows]
