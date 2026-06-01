# bot/database/queries/events_queries.py
#
# Persistence layer for the events / deadlines cog (events_cog.py).
#
# Two tables:
#   * events       — one row per scheduled event/deadline, keyed by a serial id.
#                    Holds the announcement message coordinates so the cog can
#                    edit the live RSVP embed, the tz-aware start time, the JSON
#                    list of reminder offsets (hours) and which of them already
#                    fired, plus author/cancel/past bookkeeping.
#   * event_rsvps  — one row per (event_id, user_id) = a single RSVP each.
#
# All methods tolerate ``pool is None`` gracefully so the bot keeps running when
# the DB is unavailable (mirrors GiveawayQueries / LotteryQueries). Pure,
# testable helpers (date parsing, reminder maths, RSVP counting) live in
# ``bot/utils/events_logic.py`` — this module is DB-only.
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg


class EventQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS events(
              id           BIGSERIAL PRIMARY KEY,
              guild_id     BIGINT NOT NULL,
              channel_id   BIGINT NOT NULL,
              message_id   BIGINT,
              author_id    BIGINT NOT NULL,
              title        TEXT NOT NULL,
              description  TEXT,
              start_at     TIMESTAMPTZ NOT NULL,
              reminder_offsets   JSONB NOT NULL DEFAULT '[]'::jsonb,
              fired_offsets      JSONB NOT NULL DEFAULT '[]'::jsonb,
              cancelled    BOOLEAN NOT NULL DEFAULT FALSE,
              past         BOOLEAN NOT NULL DEFAULT FALSE,
              created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS event_rsvps(
              event_id   BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
              user_id    BIGINT NOT NULL,
              status     TEXT NOT NULL,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (event_id, user_id)
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_start "
                "ON events(start_at) WHERE cancelled = FALSE AND past = FALSE;"
            )

    @staticmethod
    async def create(
        pool: asyncpg.Pool | None,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        title: str,
        description: str | None,
        start_at: datetime,
        reminder_offsets: list[int],
    ) -> int | None:
        """Insert a new event (before the announcement message exists). Returns id."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
            INSERT INTO events(guild_id, channel_id, author_id, title, description,
                               start_at, reminder_offsets)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            RETURNING id
            """,
                guild_id,
                channel_id,
                author_id,
                title,
                description,
                start_at,
                json.dumps(list(reminder_offsets)),
            )

    @staticmethod
    async def set_message_id(
        pool: asyncpg.Pool | None, event_id: int, message_id: int
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE events SET message_id=$2 WHERE id=$1", event_id, message_id
            )

    @staticmethod
    def _row_to_dict(row: asyncpg.Record | None) -> dict[str, Any] | None:
        if not row:
            return None
        d = dict(row)
        for key in ("reminder_offsets", "fired_offsets"):
            val = d.get(key)
            d[key] = json.loads(val) if isinstance(val, str) else (val or [])
        return d

    @staticmethod
    async def get(pool: asyncpg.Pool | None, event_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM events WHERE id=$1", event_id)
        return EventQueries._row_to_dict(row)

    @staticmethod
    async def get_by_message(
        pool: asyncpg.Pool | None, message_id: int
    ) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM events WHERE message_id=$1", message_id
            )
        return EventQueries._row_to_dict(row)

    @staticmethod
    async def upcoming(
        pool: asyncpg.Pool | None, guild_id: int, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Active (not cancelled, not past) events, soonest first."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            SELECT * FROM events
             WHERE guild_id=$1 AND cancelled = FALSE AND past = FALSE
             ORDER BY start_at ASC
             LIMIT $2
            """,
                guild_id,
                limit,
            )
        return [EventQueries._row_to_dict(r) for r in rows]  # type: ignore[misc]

    @staticmethod
    async def all_active(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        """Every non-cancelled, non-past event across all guilds (for the loop)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM events WHERE cancelled = FALSE AND past = FALSE"
            )
        return [EventQueries._row_to_dict(r) for r in rows]  # type: ignore[misc]

    @staticmethod
    async def mark_fired(
        pool: asyncpg.Pool | None, event_id: int, offset_hours: int
    ) -> None:
        """Record that the reminder at ``offset_hours`` has been sent (idempotent)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT fired_offsets FROM events WHERE id=$1 FOR UPDATE", event_id
                )
                if not row:
                    return
                fired = row["fired_offsets"]
                fired = json.loads(fired) if isinstance(fired, str) else (fired or [])
                if offset_hours not in fired:
                    fired.append(offset_hours)
                await conn.execute(
                    "UPDATE events SET fired_offsets=$2 WHERE id=$1",
                    event_id,
                    json.dumps(fired),
                )

    @staticmethod
    async def mark_past(pool: asyncpg.Pool | None, event_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("UPDATE events SET past=TRUE WHERE id=$1", event_id)

    @staticmethod
    async def cancel(
        pool: asyncpg.Pool | None, event_id: int, *, requester_id: int, is_admin: bool
    ) -> str:
        """Cancel an event.

        Returns one of: 'cancelled', 'not_found', 'forbidden', 'already'.
        Only the author or an admin may cancel.
        """
        if pool is None:
            return "not_found"
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT author_id, cancelled FROM events WHERE id=$1 FOR UPDATE",
                    event_id,
                )
                if not row:
                    return "not_found"
                if row["cancelled"]:
                    return "already"
                if not is_admin and int(row["author_id"]) != requester_id:
                    return "forbidden"
                await conn.execute(
                    "UPDATE events SET cancelled=TRUE WHERE id=$1", event_id
                )
                return "cancelled"

    # ---- RSVPs ---------------------------------------------------------- #

    @staticmethod
    async def set_rsvp(
        pool: asyncpg.Pool | None, event_id: int, user_id: int, status: str
    ) -> str:
        """Upsert a user's RSVP. Returns 'set' (new/changed) or 'cleared'.

        Clicking the same status again clears the RSVP (toggle off).
        """
        if pool is None:
            return "set"
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchval(
                    "SELECT status FROM event_rsvps WHERE event_id=$1 AND user_id=$2",
                    event_id,
                    user_id,
                )
                if existing == status:
                    await conn.execute(
                        "DELETE FROM event_rsvps WHERE event_id=$1 AND user_id=$2",
                        event_id,
                        user_id,
                    )
                    return "cleared"
                await conn.execute(
                    """
                INSERT INTO event_rsvps(event_id, user_id, status)
                VALUES ($1,$2,$3)
                ON CONFLICT (event_id, user_id)
                DO UPDATE SET status = EXCLUDED.status, updated_at = now()
                """,
                    event_id,
                    user_id,
                    status,
                )
                return "set"

    @staticmethod
    async def rsvps(pool: asyncpg.Pool | None, event_id: int) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, status FROM event_rsvps WHERE event_id=$1", event_id
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def rsvp_user_ids(
        pool: asyncpg.Pool | None, event_id: int, statuses: tuple[str, ...]
    ) -> list[int]:
        """User ids whose RSVP is in ``statuses`` (e.g. for reminder pings)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id FROM event_rsvps WHERE event_id=$1 AND status = ANY($2::text[])",
                event_id,
                list(statuses),
            )
        return [int(r["user_id"]) for r in rows]
